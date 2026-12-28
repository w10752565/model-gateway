# -*- coding: utf-8 -*-
"""回归：上游总闸真实转发（移动云 MoMA 模式）
 - 注册模型 → 真转发到上游，拿到上游真实内容 + 真实 usage 计费
 - 注册模型自动上架 /v1/models
 - 上游失败（Key 未配 / HTTP 错误）→ 502 且不扣费
 - 未注册模型 → 保持 mock 演示
"""
import json, os, sys, tempfile, threading, time, shutil, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from test_p0p1 import start_server, free_port, call_chat

PASS = 0
FAIL = 0

def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


class FakeUpstream(BaseHTTPRequestHandler):
    hits = []
    mode = "ok"
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        FakeUpstream.hits.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                  "model": body.get("model"), "stream": body.get("stream")})
        if FakeUpstream.mode == "500":
            self.send_response(500); self.end_headers()
            self.wfile.write(b'{"error":"upstream boom"}'); return
        reply = "UPSTREAM-REAL:" + str(body.get("model"))
        obj = {"id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()),
               "model": body.get("model"),
               "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                            "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}}
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)


def start_fake(port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), FakeUpstream)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    return srv


def main():
    tmp = tempfile.mkdtemp(prefix="gw_up_test_")
    up_port = free_port()
    fake = start_fake(up_port)
    proc = cl = log = None
    # 复制 server 并注入环境变量：注册表 + 总闸 Key（Key 只走 env）
    reg = {"deepseek-v4-flash": {
        "base_url": "http://127.0.0.1:%d/v1" % up_port,
        "key_env": "TEST_MOMA_KEY",
        "upstream_model": "deepseek-real-0731",
        "name": "DeepSeek V4 Flash", "vendor": "移动云 MoMA",
        "group_id": "standard", "list_in": 2.0, "list_out": 10.0}}
    old_reg = os.environ.get("UPSTREAM_REGISTRY")
    old_key = os.environ.get("TEST_MOMA_KEY")
    os.environ["UPSTREAM_REGISTRY"] = json.dumps(reg)
    os.environ["TEST_MOMA_KEY"] = "test-total-key-xxx"
    try:
        # 自定义 start：复用 start_server 但需要带 env，这里直接复制其逻辑
        import test_p0p1 as T
        shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
        if os.path.exists(os.path.join(ROOT, "mailer.py")):
            shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
        shutil.copytree(os.path.join(ROOT, "web"), os.path.join(tmp, "web"))
        port = free_port()
        env = dict(os.environ); env["PORT"] = str(port)
        env.pop("DATABASE_URL", None); env.pop("RENDER", None); env.pop("IS_RENDER", None)
        log = open(os.path.join(tmp, "server.log"), "w", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                                stdout=log, stderr=subprocess.STDOUT)
        cl = T.Client("http://127.0.0.1:%d" % port)
        for _ in range(80):
            try:
                st, js, _ = cl.get("/health")
                if st == 200 and js.get("ok"): break
            except Exception: pass
            time.sleep(0.15)
        else:
            raise RuntimeError("server not up")

        # 注册用户 + 建 standard 组 Key
        st, r, _ = cl.post("/api/auth/register", {"email": "up@t.com", "password": "pass123", "password2": "pass123"})
        ck("register", st == 200, st)
        tok = r["token"]
        st, r, _ = cl.post("/api/key/create", {"name": "up-test", "group_id": "standard", "quota": None,
                           "expires": None, "ip_allow": "", "allow_models": []}, token=tok)
        ck("create key", st == 200, st)
        key = r.get("key") or r.get("api_key") or r.get("secret")

        # 1) 注册模型自动上架
        st, r, _ = cl.get("/v1/models", key=key)
        ids = [m["id"] for m in (r.get("data") or [])] if st == 200 else []
        ck("model auto-listed", "deepseek-v4-flash" in ids, str(ids)[:200])

        # 2) 真转发拿上游内容
        FakeUpstream.hits.clear(); FakeUpstream.mode = "ok"
        st, r, _ = call_chat(cl, key, "deepseek-v4-flash", "hello upstream")
        content = ""
        try: content = r["choices"][0]["message"]["content"]
        except Exception: pass
        ck("upstream real content", st == 200 and content.startswith("UPSTREAM-REAL:"), "%s %s" % (st, str(r)[:200]))
        ck("upstream model mapped", len(FakeUpstream.hits) == 1 and FakeUpstream.hits[0]["model"] == "deepseek-real-0731",
           str(FakeUpstream.hits))
        ck("upstream key from env", FakeUpstream.hits and FakeUpstream.hits[0]["auth"] == "Bearer test-total-key-xxx",
           str(FakeUpstream.hits))

        # 3) usage 真实计费：prompt=100/completion=50 → charged>0
        st, r2, _ = cl.get("/api/usage/logs" if False else "/api/overview", token=tok)
        # 直接查库确认 usage 记录 token 为上游真实值
        import sqlite3
        con = sqlite3.connect(os.path.join(tmp, "data", "gateway.db"))
        row = con.execute("SELECT in_tok,out_tok,charged FROM usage ORDER BY rowid DESC LIMIT 1").fetchone()
        con.close()
        ck("usage from upstream", row and row[0] == 100 and row[1] == 50, str(row))
        ck("charged > 0", row and row[2] and row[2] > 0, str(row))

        # 4) 上游 500 → 502 且不新增扣费
        FakeUpstream.mode = "500"
        con = sqlite3.connect(os.path.join(tmp, "data", "gateway.db"))
        before = con.execute("SELECT COUNT(*) FROM usage WHERE ok=1").fetchone()[0]
        con.close()
        st, r, _ = call_chat(cl, key, "deepseek-v4-flash", "fail test")
        ck("upstream 500 -> 502", st == 502, "%s %s" % (st, str(r)[:150]))
        con = sqlite3.connect(os.path.join(tmp, "data", "gateway.db"))
        after = con.execute("SELECT COUNT(*) FROM usage WHERE ok=1").fetchone()[0]
        con.close()
        ck("failed call no charge", after == before, "%s -> %s" % (before, after))

        # 5) 未注册模型仍 mock
        st, r, _ = call_chat(cl, key, "deepseek-chat", "still mock")
        content = ""
        try: content = r["choices"][0]["message"]["content"]
        except Exception: pass
        ck("unregistered still mock", st == 200 and "本地模拟" in content, "%s %s" % (st, content[:60]))

    finally:
        if proc: proc.terminate()
        fake.shutdown()
        if log: log.close()
        if old_reg is None: os.environ.pop("UPSTREAM_REGISTRY", None)
        else: os.environ["UPSTREAM_REGISTRY"] = old_reg
        if old_key is None: os.environ.pop("TEST_MOMA_KEY", None)
        else: os.environ["TEST_MOMA_KEY"] = old_key
    print("\n结果：PASS %d / FAIL %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
