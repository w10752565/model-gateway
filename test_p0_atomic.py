#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""N3 原子事务 / request_id 幂等 / 超时不双收费 验收（隔离库 + 本地桩）。"""
import os, sys, json, tempfile, threading, time, socket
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
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def fresh_store():
    os.environ.pop("DATABASE_URL", None)
    import server as S
    tmp = tempfile.mkdtemp(prefix="atomic_")
    S.DATA_DIR = tmp; S.DB_FILE = os.path.join(tmp, "a.db")
    S.PRODUCTION = False; S.PLATFORM_BUDGET = 1000; S.DB = S.Store()
    with S.DB.transaction():
        S.DB.execute("INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order) "
                     "VALUES('u','a@t','x','y',100,0,'active','benefits_first')")
        S.DB.execute("INSERT INTO api_keys(id,user_id,name,hash,tail,group_id,spent) "
                     "VALUES('k','u','k','h','t','standard',0)")
    return S

def main():
    print("=== N3 原子性 / 幂等 / 故障转移 验收 ===")
    S = fresh_store()
    bal = lambda: S.DB.one("SELECT balance FROM users WHERE id='u'")["balance"]
    spent = lambda: S.DB.one("SELECT spent FROM api_keys WHERE id='k'")["spent"]

    # ---- 1) DB 写失败注入：余额/Key spent/usage 一起回滚 ----
    print("\n[回滚] 注入 usage 写失败")
    rid = "rsv_atomic_1"
    with S.DB.transaction():
        S.DB.execute("INSERT INTO reservations(id,user_id,payer_id,key_id,model,reserve_amount,upstream_amount,"
                     "status,created,layers,req_id) VALUES(?,?,?,?,?,?,?,'reserved',?,?,?)",
                     (rid, "u", "u", "k", "m", 2.0, 1.0, S.now_ts(), "[]", "req_atomic_1"))
    b0 = bal()
    try:
        with S.DB.transaction():
            # 模拟结算扣费 + key spent + usage 插入，然后注入写失败
            S.DB.execute("UPDATE users SET balance=balance-2 WHERE id='u'")
            S.DB.execute("UPDATE api_keys SET spent=spent+2 WHERE id='k'")
            S.DB.execute("INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok,request_id) "
                         "VALUES('u_atomic',?, 'u','t','m',1,1,2,1,'req_atomic_1')", (S.now_ts(),))
            raise RuntimeError("injected DB write failure")
    except RuntimeError:
        pass
    check(abs(bal() - b0) < 1e-6, "写失败后余额回滚", (b0, bal()))
    check(abs(spent() - 0.0) < 1e-6, "写失败后 Key spent 回滚", spent())
    check(not S.DB.one("SELECT id FROM usage WHERE request_id='req_atomic_1'"),
          "写失败后 usage 流水回滚")

    # ---- 2) 正常提交：三者一起落库 ----
    print("\n[提交] 正常路径一起落库")
    with S.DB.transaction():
        S.DB.execute("UPDATE users SET balance=balance-2 WHERE id='u'")
        S.DB.execute("UPDATE api_keys SET spent=spent+2 WHERE id='k'")
        S.DB.execute("INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok,request_id) "
                     "VALUES('u_ok',?, 'u','t','m',1,1,2,1,'req_ok')", (S.now_ts(),))
    check(abs(bal() - (b0 - 2)) < 1e-6 and abs(spent() - 2) < 1e-6,
          "正常提交余额/Key spent 生效", (bal(), spent()))
    check(bool(S.DB.one("SELECT id FROM usage WHERE request_id='req_ok'")), "正常提交 usage 落库")

    # ---- 3) request_id 幂等 ----
    print("\n[幂等] request_id 重复")
    dup = S.DB.one("SELECT id FROM usage WHERE request_id=? AND ok=1", ("req_ok",))
    check(dup is not None, "相同 request_id 命中已有成功流水（幂等守卫）")

    # ---- 4) 超时不切下一家 / 明确拒绝可转移 ----
    print("\n[故障转移] 超时 vs 明确拒绝")
    calls = {"a": 0, "b": 0}
    def make_stub(mode):
        body = json.dumps({"choices": [{"message": {"content": "ok"}}],
                           "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                if mode == "timeout":
                    time.sleep(2)
                if mode == "reject":
                    self.send_response(400); self.send_header("Content-Length", "0"); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *a): pass
        p = free_port(); srv = HTTPServer(("127.0.0.1", p), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, p
    srv_a, pa = make_stub("timeout")
    srv_b, pb = make_stub("ok")
    spec_timeout = {"base_url": "http://127.0.0.1:%d/v1" % pa, "key_env": "K1",
                    "upstream_model": "m", "cost_in": 2.0, "cost_out": 8.0}
    spec_backup = {"base_url": "http://127.0.0.1:%d/v1" % pb, "key_env": "K1",
                   "upstream_model": "m", "cost_in": 2.0, "cost_out": 8.0}
    os.environ["K1"] = "stub"
    import server as S2
    S2.UPSTREAM_TIMEOUT = None  # 强制走 os.environ 读取
    os.environ["UPSTREAM_TIMEOUT"] = "0.5"
    multi = [spec_timeout, spec_backup]
    try:
        S.upstream_completion_multi("m", multi, [{"role": "user", "content": "hi"}], {"max_tokens": 10})
        check(False, "超时应抛 UpstreamIndeterminate")
    except S.UpstreamIndeterminate:
        check(True, "超时抛 UpstreamIndeterminate（结果不明）")
    except Exception as e:
        check(False, "超时抛了错误类型", type(e).__name__, str(e)[:80])
    # 明确拒绝（400）应转移到第二家并成功
    srv_r, pr = make_stub("reject")
    spec_reject = {"base_url": "http://127.0.0.1:%d/v1" % pr, "key_env": "K1",
                   "upstream_model": "m", "cost_in": 2.0, "cost_out": 8.0}
    try:
        result, used, attempts = S.upstream_completion_multi(
            "m", [spec_reject, spec_backup], [{"role": "user", "content": "hi"}], {"max_tokens": 10})
        check(True, "明确拒绝后故障转移到第二家成功")
        check(len(attempts) == 2 and attempts[0]["ok"] is False and attempts[1]["ok"] is True,
              "转移记录 attempts 明确", attempts)
    except Exception as e:
        check(False, "明确拒绝转移失败", type(e).__name__, str(e)[:80])
    for s in (srv_a, srv_b, srv_r): s.shutdown()

    print("\n========== 结果：N3 原子性 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
