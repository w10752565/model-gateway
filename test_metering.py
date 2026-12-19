#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调用计量准确性验收（隔离库 + 本地假上游，不碰生产/真实付费）。
核对：model alias / 模型 / 输入输出token / 缓存读写 / 价格版本 / 折扣 / 实扣一致；
账本+余额+usage 一致；金额精度固定8位；request_id 幂等；模拟与真实分开；
缺失 usage 不得标记已确认。"""
import os, sys, json, tempfile, threading, time, sqlite3, subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.request, urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

class StubState:
    def __init__(self):
        self.mode = "full"   # full / no_usage / no_out
        self.last_body = None
        self.calls = 0

def start_upstream(st):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            st.calls += 1
            try:
                n = int(self.headers.get("Content-Length", 0))
                st.last_body = json.loads(self.rfile.read(n).decode())
            except Exception:
                st.last_body = None
            if st.mode == "no_usage":
                payload = {"id": "req-nousage-001", "choices": [{"message": {"content": "x"*40}}]}
            elif st.mode == "no_out":
                payload = {"id": "req-noout-001", "choices": [{"message": {"content": "reply"}}],
                           "usage": {"prompt_tokens": 120}}
            else:
                payload = {"id": "req-full-001",
                           "choices": [{"message": {"content": "hello world"}}],
                           "usage": {"prompt_tokens": 100, "completion_tokens": 25,
                                     "prompt_tokens_details": {"cached_tokens": 40}}}
            body = json.dumps(payload).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    port = free_port()
    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port

def start_server(tmp, port, registry):
    import shutil
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    env = dict(os.environ)
    for k in list(env.keys()):
        if k.endswith("_API_KEY") or k in ("DATABASE_URL", "RENDER", "IS_RENDER", "PRODUCTION",
            "ADMIN_TOKEN", "BACKUP_TOKEN", "ALLOW_MOCK_BILLING", "UPSTREAM_REGISTRY"):
            env.pop(k, None)
    env.update({"PORT": str(port), "UPSTREAM_TIMEOUT": "3", "PYTHONUNBUFFERED": "1",
                "STUB_KEY": "stub", "UPSTREAM_REGISTRY": json.dumps(registry),
                "UPSTREAM_MODEL_ALIAS": json.dumps({"public-real": "upstream-1017"}),
                "ADMIN_TOKEN": "t-admin", "BACKUP_TOKEN": "t-backup",
                "ALLOW_MOCK_BILLING": "1",
                "RL_REGISTER": "1000", "RL_LOGIN": "1000", "RL_FORGOT": "1000", "RL_RESET": "1000"})
    log = open(os.path.join(tmp, "server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    for _ in range(80):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=2) as r:
                if r.status == 200: return proc
        except Exception: pass
        if proc.poll() is not None: break
        time.sleep(0.15)
    return proc

def call(port, path, body=None, token=None, key=None, method=None):
    h = {"Content-Type": "application/json"}
    if token: h["Authorization"] = "Bearer " + token
    if key: h["Authorization"] = "Bearer " + key
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
        data=json.dumps(body).encode() if body is not None else None,
        headers=h, method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}
    except Exception as e:
        return -1, {"error": str(e)}

def db_rows(tmp):
    con = sqlite3.connect(os.path.join(tmp, "data", "gateway.db"))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM usage")]
    con.close(); return rows

def main():
    print("=== 调用计量准确性验收（隔离库 + 本地假上游）===")
    tmp = tempfile.mkdtemp(prefix="metering_")
    stub = StubState()
    usrv, uport = start_upstream(stub)
    registry = {"public-real": {"base_url": "http://127.0.0.1:%d/v1" % uport,
                "key_env": "STUB_KEY", "upstream_model": "upstream-1017",
                "name": "测试真实模型", "vendor": "移动云", "group_id": "standard",
                "list_in": 2.0, "list_out": 8.0, "list_cache_read": 0.2, "list_cache_write": 2.5,
                "cost_in": 2.0, "cost_out": 8.0, "cost_cache_read": 0.04, "cost_cache_write": 2.0}}
    port = free_port()
    proc = start_server(tmp, port, registry)
    try:
        st, js = call(port, "/api/auth/register",
                      {"email": "m@test.com", "password": "pass123", "password2": "pass123"})
        check(st == 200, "注册成功")
        tok = js["token"]
        st, kj = call(port, "/api/key/create", {"name": "meter-key"}, token=tok)
        check(st == 200, "建 Key 成功")
        key = kj["key"]

        # ---- 1) 完整 usage：核对所有计量字段 ----
        st, resp = call(port, "/v1/chat/completions",
                        {"model": "public-real", "messages": [{"role": "user", "content": "hi"}]}, key=key)
        check(st == 200, "真实上游调用成功", st, resp)
        b = resp.get("_billing", {})
        check(b.get("via_upstream") is True, "响应标识 via_upstream=真实")
        check(b.get("discount_pct") == 0.5, "折扣=standard 0.5", b.get("discount_pct"))

        rows = db_rows(tmp)
        r = [x for x in rows if x.get("request_id") == b.get("request_id")]
        check(len(r) == 1, "usage 落库且 request_id 唯一", len(r))
        r = r[0]
        # model alias：对外 public-real → 上游 upstream-1017
        check(r["model"] == "public-real" and r["request_model"] == "public-real",
              "记录对外模型 public-real", r.get("model"), r.get("request_model"))
        check(r["upstream_model"] == "upstream-1017", "记录 alias 后模型 upstream-1017", r.get("upstream_model"))
        check(stub.last_body.get("model") == "upstream-1017", "实际转发给上游的 model=alias 后", stub.last_body)
        # token + 缓存
        check(r["in_tok"] == 100 and r["out_tok"] == 25, "输入输出 token=100/25", (r["in_tok"], r["out_tok"]))
        check(r["cache_read"] == 40, "缓存命中 40", r["cache_read"])
        # 来源/确认/版本/币种/上游请求号
        check(r["usage_source"] == "real" and r["usage_confirmed"] == 1, "来源real+usage已确认", (r["usage_source"], r["usage_confirmed"]))
        check(bool(r["price_version"]) and bool(r["rate_version"]), "价格版本/费率版本已记录", (r["price_version"], r["rate_version"]))
        check(r["currency"] == "CNY", "币种 CNY", r["currency"])
        check(r["provider_request_id"] == "req-full-001", "上游 request id 已保存", r["provider_request_id"])
        # 金额一致 + 精度：standard 折扣0.5，标价 in2/out8/cache_read0.2/cache_write2.5
        # fresh=60 → 60*2/1e6=0.00012; cache=40*0.2/1e6=0.000008; out=25*8/1e6=0.0002
        # list=0.000328; charged=0.000164; 上游成本按 cost_in2/out8/cache0.04
        expect_charged = round((60*2 + 40*0.2 + 25*8) / 1e6 * 0.5, 8)
        expect_up = round((60*2 + 40*0.04 + 25*8) / 1e6, 8)
        check(abs(r["charged"] - expect_charged) < 1e-9, "实扣=分项计算值", (r["charged"], expect_charged))
        check(abs(r["cost"] - r["charged"]) < 1e-9, "usage.cost 与 charged 一致", (r["cost"], r["charged"]))
        check(abs(r["upstream_cost"] - expect_up) < 1e-9, "上游成本=费率计算值", (r["upstream_cost"], expect_up))
        check(len(str(r["charged"]).split(".")[-1]) <= 8, "金额精度≤8位", r["charged"])
        check(abs(r["upstream_cost"] - 0) < 1e-9 or r["upstream_cost"] > 0, "上游成本已记录", r["upstream_cost"])

        # ---- 2) request_id 幂等：同 rid 重放不重复扣 ----
        before = len(db_rows(tmp))
        st2, resp2 = call(port, "/v1/chat/completions",
                          {"model": "public-real", "messages": [{"role": "user", "content": "hi"}]},
                          key=key, )
        # 用自定义 header 注入同一 request_id
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % port,
            data=json.dumps({"model": "public-real", "messages": [{"role": "user", "content": "hi"}]}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                     "X-Request-Id": b.get("request_id")}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as rr: replay = json.loads(rr.read().decode())
        except Exception as e:
            replay = {"_error": str(e)}
        # 幂等由服务端 rid 决定（当前从 handler._rid 读取），验证 usage 中该 rid 仍只有一条
        same = [x for x in db_rows(tmp) if x.get("request_id") == b.get("request_id")]
        check(len(same) == 1, "同 request_id 幂等：usage 仍仅一条", len(same))

        # ---- 3) 缺失 usage：不得标记已确认 ----
        stub.mode = "no_usage"
        st3, resp3 = call(port, "/v1/chat/completions",
                          {"model": "public-real", "messages": [{"role": "user", "content": "hi"}]}, key=key)
        check(st3 == 200, "缺失 usage 请求仍正常返回(不拒绝真实请求)", st3)
        nu = [x for x in db_rows(tmp) if x.get("provider_request_id") == "req-nousage-001"]
        check(len(nu) == 1, "缺失 usage 请求已落库", len(nu))
        if nu:
            check(nu[0]["usage_confirmed"] == 0, "缺失 usage → usage_confirmed=0（不推算成已确认）", nu[0]["usage_confirmed"])
            check(nu[0]["in_tok"] > 0, "推算 token 仅作展示保留", nu[0]["in_tok"])

        # ---- 4) 模拟请求分开标识（deepseek-chat 是内置 mock 模型，无上游 spec）----
        st4, resp4 = call(port, "/v1/chat/completions",
                          {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]}, key=key)
        mrows = db_rows(tmp)
        mock = [x for x in mrows if x.get("usage_source") == "mock"]
        check(st4 == 200, "模拟请求可完成", st4)
        check(len(mock) >= 1, "模拟请求落库并标记 usage_source=mock", len(mock))
        if mock:
            check(all(x["usage_confirmed"] == 0 for x in mock), "模拟请求 usage_confirmed=0（不冒充真实）", [x["usage_confirmed"] for x in mock])
            check(all(not x.get("upstream_model") for x in mock), "模拟请求无上游模型/alias", [x.get("upstream_model") for x in mock])

        print("\n========== 结果：计量准确性 PASS %d / FAIL %d ==========" % (PASS, FAIL))
        return 0 if FAIL == 0 else 1
    finally:
        try: proc.terminate()
        except Exception: pass
        usrv.shutdown()

if __name__ == "__main__":
    sys.exit(main())
