#!/usr/bin/env python3
"""缓存计费 + 上游成本 + 毛利核算专项测试（本地 mock 上游，不碰线上）。"""
import os, sys, json, tempfile, shutil, threading, subprocess, time, urllib.request, urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond:
        PASS += 1; print("  PASS", name)
    else:
        FAIL += 1; print("  FAIL", name, *extra)

def free_port():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def mock_upstream(port, usage):
    """本地假移动云：返回带指定 usage 的 OpenAI 兼容响应。"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    payload = {"choices": [{"message": {"role": "assistant", "content": "mock reply"}}], "usage": usage}
    body = json.dumps(payload).encode()
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", port), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start(); return srv

def start_server(tmp, port, registry, up_key="test-key"):
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    shutil.copytree(os.path.join(ROOT, "web"), os.path.join(tmp, "web"))
    env = dict(os.environ)
    env.update({"PORT": str(port), "UPSTREAM_REGISTRY": json.dumps(registry),
                "MOMA_API_KEY": up_key, "UPSTREAM_TIMEOUT": "10"})
    return subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def call(port, path, body=None, tok=None, key=None):
    h = {"Content-Type": "application/json"}
    if tok: h["Authorization"] = "Bearer " + tok
    if key: h["Authorization"] = "Bearer " + key
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
        data=json.dumps(body).encode() if body is not None else None,
        headers=h, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())

def main():
    print("== 缓存计费 + 成本 + 毛利专项 ==")
    # --- 单元级：缓存字段解析（多命名兼容）---
    import server as S
    check(S._cache_tokens_from_usage({"prompt_tokens_details": {"cached_tokens": 500}}) == (500, 0),
          "OpenAI cached_tokens 解析")
    check(S._cache_tokens_from_usage({"input_tokens_details": {"cached_tokens": 300}}) == (300, 0),
          "Anthropic input_tokens_details 解析")
    check(S._cache_tokens_from_usage({"cache_read_input_tokens": 200}) == (200, 0),
          "cache_read_input_tokens 解析")
    check(S._cache_tokens_from_usage({"prompt_tokens_details": {"cache_creation_tokens": 100}}) == (0, 100),
          "cache_creation_tokens 解析")
    check(S._cache_tokens_from_usage({}) == (0, 0), "空 usage 返回 0")
    # --- 成本计算：移动云官方价 ---
    spec = {"cost_in": 2.0, "cost_out": 8.0, "cost_cache_read": 0.04, "cost_cache_write": 2.0}
    c = S.upstream_cost(spec, 1_000_000, 0, 0, 0)
    check(abs(c - 2.0) < 1e-6, "100万输入 token 成本=¥2.0", c)
    c = S.upstream_cost(spec, 0, 1_000_000, 0, 0)
    check(abs(c - 8.0) < 1e-6, "100万输出 token 成本=¥8.0", c)
    c = S.upstream_cost(spec, 1_000_000, 0, 1_000_000, 0)
    check(abs(c - 0.04) < 1e-6, "100万全缓存命中成本=¥0.04（输入价1/50）", c)
    c = S.upstream_cost(spec, 1_000_000, 0, 500_000, 0)
    check(abs(c - 1.02) < 1e-6, "50万新鲜+50万缓存=¥1.02", c)
    # 默认兜底价
    c = S.upstream_cost({}, 1_000_000, 1_000_000, 0, 0)
    check(abs(c - 10.0) < 1e-6, "未配成本用官方兜底 2+8=¥10", c)

    # --- 端到端：mock 上游 + 真实缓存计费 ---
    import random, string
    tmp = tempfile.mkdtemp(prefix="cc_")
    up_port, port = free_port(), free_port()
    registry = {"deepseek-v4-flash-0731": {
        "base_url": "http://127.0.0.1:%d/v1" % up_port, "key_env": "MOMA_API_KEY",
        "upstream_model": "deepseek-v4-flash-0731", "name": "DeepSeek V4 Flash",
        "vendor": "移动云 MoMA", "group_id": "standard",
        "list_in": 2.0, "list_out": 8.0, "list_cache_read": 0.04, "list_cache_write": 2.0,
        "cost_in": 2.0, "cost_out": 8.0, "cost_cache_read": 0.04, "cost_cache_write": 2.0}}
    srv = mock_upstream(up_port, {"prompt_tokens": 1000, "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 600}})
    p = start_server(tmp, port, registry)
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=1); break
            except Exception: time.sleep(0.15)
        em = "cc_%s@t.com" % "".join(random.choices(string.ascii_lowercase, k=6))
        st, j = call(port, "/api/auth/register", {"email": em, "password": "pass123", "password2": "pass123"})
        check(st == 200, "注册", st)
        tok = j["token"]
        st, j = call(port, "/api/key/create", {"name": "cc", "group": "standard"}, tok)
        check(st == 200, "建 Key", st, j)
        k = j["key"]
        st, r = call(port, "/v1/chat/completions",
                     {"model": "deepseek-v4-flash-0731", "messages": [{"role": "user", "content": "hi"}]}, key=k)
        check(st == 200, "真实上游调用成功", st, r)
        b = r.get("_billing") or {}
        check(b.get("via_upstream") is True, "标记 via_upstream=True")
        check(b.get("cache_read") == 600, "缓存命中 token=600 写入 _billing", b.get("cache_read"))
        bd = b.get("breakdown") or []
        by = {x["item"]: x["tokens"] for x in bd}
        check(by.get("Input") == 400, "Input=总1000-缓存600=400", by)
        check(by.get("Cache read") == 600, "Cache read=600", by)
        # 用户扣费按模型表对外标价(deepseek-v4-flash-0731: in=2,out=8,cache_read=0.2)×分组0.5
        # = (400*2 + 600*0.2 + 200*8)/1e6 * 0.5 = (800+120+1600)/1e6*0.5 = 0.00126
        expect_charged = round((400*2 + 600*0.2 + 200*8)/1e6 * 0.5, 8)
        check(abs(b.get("charged", 0) - expect_charged) < 1e-9,
              "实扣=¥%.6f（按模型表对外标价+缓存命中）" % expect_charged, b.get("charged"))
        check("upstream_cost" not in b, "成本不暴露给用户响应（商业机密）")
        st, lg = call(port, "/api/logs", tok=tok)
        rec = (lg.get("logs") or [{}])[0]
        check(rec.get("cache_read") == 600, "usage 落库 cache_read=600", rec.get("cache_read"))
        check(abs((rec.get("upstream_cost") or 0) - 0.002424) < 1e-9, "usage 落库上游成本", rec.get("upstream_cost"))
        check(rec.get("via_upstream") == 1, "usage 落库 via_upstream=1", rec.get("via_upstream"))
        # 毛利 = charged - upstream_cost（对外标价折扣后 vs 付移动云），这里 overt 价被砍半后是亏的
        gross = expect_charged - 0.002424
        check(gross < 0, "毛利核对：折扣价 ¥%.6f - 成本 ¥0.002424 = 亏 ¥%.6f" % (expect_charged, -gross))
    finally:
        p.terminate(); srv.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n========== 结果：PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
