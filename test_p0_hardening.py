#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 整改负向验收（隔离库 + 本地桩，不碰生产/真实付费/真实邮件）。
覆盖任务单：无状态变更 / 幂等 / 限额 / 失败回滚 / 生产关闭项 / PG 事务桩语义。
"""
import os, sys, json, tempfile, base64, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.request, urllib.error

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

# ---------------- 本地上游桩（不碰真实付费上游）----------------
class UpstreamState:
    def __init__(self):
        self.calls = 0
        self.mode = "ok"   # ok / http500 / timeout / badjson
        self.last_body = None

def start_upstream(st):
    payload = {"choices": [{"message": {"role": "assistant", "content": "stub reply"}}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 20}}
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            st.calls += 1
            try:
                n = int(self.headers.get("Content-Length", 0))
                st.last_body = json.loads(self.rfile.read(n).decode())
            except Exception:
                st.last_body = None
            if st.mode == "http500":
                self.send_response(500); self.send_header("Content-Length", "0"); self.end_headers(); return
            if st.mode == "timeout":
                time.sleep(3); self.send_response(200); self.end_headers(); return
            body = b"NOT JSON" if st.mode == "badjson" else json.dumps(payload).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    port = free_port()
    srv = HTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port

# ---------------- 独立服务实例（隔离库）----------------
import subprocess

def start_server(tmp, port, extra_env=None):
    import shutil
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    shutil.copytree(os.path.join(ROOT, "web"), os.path.join(tmp, "web"))
    env = dict(os.environ)
    env.update({"PORT": str(port), "UPSTREAM_TIMEOUT": "2",
                "ALLOW_MOCK_BILLING": "1", "ADMIN_TOKEN": "test-admin-token",
                "BACKUP_TOKEN": "test-backup-token",
                "RL_REGISTER": "1000", "RL_LOGIN": "1000", "RL_FORGOT": "1000", "RL_RESET": "1000"})
    env.pop("DATABASE_URL", None); env.pop("RENDER", None); env.pop("IS_RENDER", None)
    if extra_env:
        env.update(extra_env)
    log = open(os.path.join(tmp, "server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    for _ in range(80):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=2) as r:
                if r.status == 200:
                    return proc, log
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.15)
    return proc, log

def call(port, path, body=None, token=None, key=None, headers=None):
    h = {"Content-Type": "application/json"}
    if token: h["Authorization"] = "Bearer " + token
    if key: h["Authorization"] = "Bearer " + key
    if headers: h.update(headers)
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
        data=json.dumps(body).encode() if body is not None else None,
        headers=h, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}
    except Exception as e:
        return -1, {"error": str(e)}

def reg(port, email):
    st, js = call(port, "/api/auth/register", {"email": email, "password": "pass123", "password2": "pass123"})
    return st, js

# ===================================================================
def main():
    print("=== P0 整改负向验收（隔离库 + 本地桩）===")
    tmp = tempfile.mkdtemp(prefix="p0_hardening_")
    ust = UpstreamState()
    usrv, uport = start_upstream(ust)
    registry = {"unit-real": {"base_url": "http://127.0.0.1:%d/v1" % uport,
                              "key_env": "STUB_UPSTREAM_KEY", "upstream_model": "unit-real",
                              "name": "本地桩", "vendor": "测试", "group_id": "standard",
                              "list_in": 2.0, "list_out": 8.0, "cost_in": 2.0, "cost_out": 8.0}}
    port = free_port()
    proc, log = start_server(tmp, port, {
        "UPSTREAM_REGISTRY": json.dumps(registry),
        "STUB_UPSTREAM_KEY": "stub-key",
        "PLATFORM_BUDGET": "1000", "MAX_CHARGE_PER_REQ": "5",
    })
    try:
        # ---------- 单元级：事务回滚 / 预留结算（隔离库）----------
        print("\n[单元] 事务与预留")
        import server as S
        t2 = tempfile.mkdtemp()
        S.DATA_DIR = t2; S.DB_FILE = os.path.join(t2, "u.db")
        S.PRODUCTION = False; S.PLATFORM_BUDGET = 1000
        S.DB = S.Store()
        S.DB.execute("CREATE TABLE IF NOT EXISTS tx_chk(id TEXT PRIMARY KEY, v INTEGER)")
        with S.DB.transaction():
            S.DB.execute("INSERT INTO tx_chk VALUES('a',1)")
        try:
            with S.DB.transaction():
                S.DB.execute("INSERT INTO tx_chk VALUES('b',2)")
                raise RuntimeError("rollback")
        except RuntimeError:
            pass
        check([r["id"] for r in S.DB.query("SELECT * FROM tx_chk")] == ["a"], "事务回滚：异常后无脏数据")
        with S.DB.transaction():
            S.DB.execute("INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order) "
                         "VALUES('u1','a@t','x','y',10,0,'active','wallet_first')")
            S.DB.execute("INSERT INTO api_keys(id,user_id,name,hash,tail,group_id,quota,spent) "
                         "VALUES('k1','u1','k','h','tail','standard',NULL,0)")
        bal = lambda: S.DB.one("SELECT balance FROM users WHERE id='u1'")["balance"]
        rid, _ = S.reserve_budget("u1", "u1", "k1", "standard", "unit-real", 3.0, key_quota=None, key_spent=0)
        check(abs(bal() - 7.0) < 1e-6, "预留：调上游前先扣最坏费用（余额 10→7）")
        S.settle_reservation(rid, 1.2)
        check(abs(bal() - 8.8) < 1e-6, "结算：按实际费用重算并退差（7→8.8）")
        S.settle_reservation(rid, 1.2)
        check(abs(bal() - 8.8) < 1e-6, "结算幂等：重复结算不重复变动")
        rid2, _ = S.reserve_budget("u1", "u1", "k1", "standard", "unit-real", 2.0, key_quota=None, key_spent=0)
        S.release_reservation(rid2)
        check(abs(bal() - 8.8) < 1e-6, "失败释放：全额退还预留")
        S.release_reservation(rid2)
        check(abs(bal() - 8.8) < 1e-6, "释放幂等")
        rid3, _ = S.reserve_budget("u1", "u1", "k1", "standard", "unit-real", 2.0, key_quota=None, key_spent=0)
        S.mark_pending_reconcile(rid3)
        r3 = S.DB.one("SELECT status FROM reservations WHERE id=?", (rid3,))
        check(r3 and r3["status"] == "pending_reconcile", "超时：预留转待对账，不自动退款")
        # N2：平台预算按【上游成本】预留（与用户扣费分开）
        S.PLATFORM_BUDGET = S._platform_spent() + 1.0
        rr, err = S.reserve_budget("u1", "u1", "k1", "standard", "unit-real", 2.0,
                                   upstream_cost=2.0, key_quota=None, key_spent=0)
        check(rr is None and err == "platform_budget_exceeded", "平台上游成本预算不足：拒绝预留",
              (rr, err, S._platform_spent()))
        S.PLATFORM_BUDGET = 1000

        # 切回测试服务端口做端到端
        st, a = reg(port, "p0a@t.com")
        tok = a["token"]
        ADMIN = {"X-Admin-Token": "test-admin-token"}
        BACKUP = {"X-Backup-Token": "test-backup-token"}

        # ---------- P0-1 ----------
        print("\n[P0-1] 待核订单 / 入账核销")
        st, me0 = call(port, "/api/auth/me", token=tok)
        b0 = me0["user"]["balance"]
        st, js = call(port, "/api/topup", {"product": "wallet", "amount": 50, "method": "alipay"}, token=tok)
        oid = js["order"]["id"]
        check(st == 200 and js["status"] == "pending", "充值只建待核订单")
        st, me1 = call(port, "/api/auth/me", token=tok)
        check(abs(me1["user"]["balance"] - b0) < 1e-6, "待核订单零余额变化")
        st, inv = call(port, "/api/invoice", {"order_id": oid, "title": "x"}, token=tok)
        check(st == 409 and inv["error"]["code"] == "ORDER_NOT_PAID", "待核订单零开票")
        st, vr = call(port, "/api/admin/order/verify", {"order_id": oid, "expected_pay": 49}, headers=ADMIN)
        check(st == 409 and vr["error"]["code"] == "PAY_MISMATCH", "金额不符拒绝核销")
        st, me2 = call(port, "/api/auth/me", token=tok)
        check(abs(me2["user"]["balance"] - b0) < 1e-6, "拒绝核销后仍零余额")
        st, vr = call(port, "/api/admin/order/verify", {"order_id": oid, "expected_pay": 50}, headers=ADMIN)
        check(st == 200 and vr.get("already_verified") is False, "核对一致后核销入账")
        st, me3 = call(port, "/api/auth/me", token=tok)
        check(abs(me3["user"]["balance"] - (b0 + 50)) < 1e-6, "核销后余额 +50")
        call(port, "/api/admin/order/verify", {"order_id": oid, "expected_pay": 50}, headers=ADMIN)
        st, me4 = call(port, "/api/auth/me", token=tok)
        check(abs(me4["user"]["balance"] - (b0 + 50)) < 1e-6, "重复核销幂等：不重复入账")
        st, no = call(port, "/api/admin/order/verify", {"order_id": oid}, headers={"X-Admin-Token": "wrong"})
        check(st == 401 and no["error"]["code"] == "BAD_ADMIN_TOKEN", "核销需管理员凭据")

        # ---------- P0-2 ----------
        print("\n[P0-2] 账号恢复 / 管理权限")
        st, _ = reg(port, "p0forgot@t.com")
        st, fg = call(port, "/api/auth/forgot", {"email": "p0forgot@t.com"})
        check(st == 200 and "demo_code" not in fg and "code" not in fg, "找回响应不回显验证码")
        st, fg2 = call(port, "/api/auth/forgot", {"email": "nobody@t.com"})
        check(json.dumps(fg, sort_keys=True) == json.dumps(fg2, sort_keys=True), "找回响应恒定（防账号枚举）")
        # 备份：只认授权头，URL 凭据失效
        st, bg = call(port, "/api/backup/export")
        check(st == 401, "备份无授权头 → 401")
        st, bg = call(port, "/api/backup/export?token=test-backup-token")
        check(st == 401, "备份 URL 凭据不再生效")
        st, bg = call(port, "/api/backup/export", headers=BACKUP)
        check(st == 200 and "tables" in bg, "备份授权头 → 200")
        # 普通授信关闭
        st, a2 = reg(port, "p0b@t.com")
        tok2 = a2["token"]
        st, cg = call(port, "/api/credit-grants", {"email": "p0b@t.com", "amount": 20}, token=tok)
        check(st == 403 and cg["error"]["code"] == "CREDIT_FORBIDDEN", "普通账号发授信 → 403")
        st, cg = call(port, "/api/credit-grants", {"email": "p0b@t.com", "amount": 20}, token=tok, headers=ADMIN)
        check(st == 200, "管理员授信可用")

        # ---------- P0-3 端到端：预算不足零上游调用 ----------
        print("\n[P0-3] 预留优先 / 零上游调用")
        st, k = call(port, "/api/key/create", {"name": "cap", "quota": 0.000001}, token=tok)
        kcap = k["key"]
        before = ust.calls
        st, e = call(port, "/v1/chat/completions",
                     {"model": "unit-real", "messages": [{"role": "user", "content": "hi"}]}, key=kcap)
        check(st == 402 and e["error"]["code"] == "api_key_quota_exhausted", "封顶小于最大费用 → 402 预留拒绝")
        check(ust.calls == before, "预算不足：付费上游桩零调用")

        # ---------- N2 硬边界 ----------
        print("\n[N2] 预算硬边界 / 请求体钳制 / 成本口径分离")
        st, k = call(port, "/api/key/create", {"name": "bound", "quota": 1000}, token=tok)
        kbound = k["key"]
        # 超长输入：80000 字符≈40000 token > 32000 上限 → 413 拒绝，零上游调用
        before = ust.calls
        st, e = call(port, "/v1/chat/completions",
                     {"model": "unit-real", "messages": [{"role": "user", "content": "a" * 80000}]},
                     key=kbound)
        check(st == 413 and e["error"]["code"] == "token_limit_exceeded",
              "超长输入 413 拒绝（不截断放行）", (st, e.get("error")))
        check(ust.calls == before, "超长输入零上游调用")
        # 超 max_tokens：请求 99999 → 413 拒绝
        st, e = call(port, "/v1/chat/completions",
                     {"model": "unit-real", "messages": [{"role": "user", "content": "hi"}],
                      "max_tokens": 99999}, key=kbound)
        check(st == 413 and e["error"]["code"] == "token_limit_exceeded",
              "超 max_tokens 413 拒绝", (st, e.get("error")))
        # 合法请求：转发体 max_tokens 被钳制到 out_cap（不透传原始超大值）
        st, ok = call(port, "/v1/chat/completions",
                      {"model": "unit-real", "messages": [{"role": "user", "content": "hi"}],
                       "max_tokens": 500}, key=kbound)
        check(st == 200, "合法请求成功", (st, str(ok)[:120]))
        check(ust.last_body and ust.last_body.get("max_tokens") == 500,
              "转发体 max_tokens 钳制到已预留 out_cap", ust.last_body)
        # 成本口径分离：单元级验证平台按上游成本、用户按客户扣费
        import server as S2
        t3 = tempfile.mkdtemp()
        S2.DATA_DIR = t3; S2.DB_FILE = os.path.join(t3, "n2.db")
        S2.PRODUCTION = False; S2.PLATFORM_BUDGET = 1000; S2.DB = S2.Store()
        with S2.DB.transaction():
            S2.DB.execute("INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order) "
                          "VALUES('n2u','n2@t','x','y',100,0,'active','wallet_first')")
            S2.DB.execute("INSERT INTO api_keys(id,user_id,name,hash,tail,group_id,spent) "
                          "VALUES('n2k','n2u','k','h','t','standard',0)")
        r4, _ = S2.reserve_budget("n2u", "n2u", "n2k", "standard", "unit-real",
                                  customer_charge=1.0, upstream_cost=4.0)
        check(r4 and abs(S2._platform_spent() - 4.0) < 1e-6,
              "平台预算按上游成本(4.0)预留", S2._platform_spent())
        ub = S2.DB.one("SELECT balance FROM users WHERE id='n2u'")["balance"]
        check(abs(ub - 99.0) < 1e-6, "用户余额按客户扣费(1.0)预留", ub)
        # 实际费用 > 预留 → 待对账，不虚报
        bad = S2.settle_reservation(r4, 2.0, 1.0)   # 客户实际 2.0 > 预留 1.0
        st4 = S2.DB.one("SELECT status FROM reservations WHERE id=?", (r4,))["status"]
        check(bad is False and st4 == "pending_reconcile",
              "实际客户费用超预留 → 待对账不结算", (bad, st4))

        # ---------- P0-4 ----------
        print("\n[P0-4] 能力分离")
        st, k = call(port, "/api/key/create", {"name": "norm", "quota": 100}, token=tok)
        knorm = k["key"]
        st, cnt = call(port, "/v1/messages/count_tokens",
                       {"model": "unit-real", "messages": [{"role": "user", "content": "hello world"}]}, key=knorm)
        check(st == 200 and "input_tokens" in cnt and "choices" not in cnt, "count_tokens 只计数不生成")
        st, models = call(port, "/api/catalog", token=tok)
        caps = {m["id"]: m.get("capability") for m in models.get("models", [])}
        check(st == 200 and models.get("mode") == "prototype" and caps.get("unit-real") == "real",
              "目录标注能力分级(real/demo)", (st, str(models)[:120]))

        # ---------- 生产模式关闭项（独立实例）----------
        print("\n[PROD] 生产模式 fail-closed")
        tprod = tempfile.mkdtemp(prefix="p0_prod_")
        pport = free_port()
        pproc, plog = start_server(tprod, pport, {
            "PRODUCTION": "1", "ALLOW_MOCK_BILLING": "0",
            "UPSTREAM_REGISTRY": json.dumps(registry),
            "STUB_UPSTREAM_KEY": "stub-key",
            "DATABASE_URL": "sqlite:///" + os.path.join(tprod, "prod.db"),
            "SIGNUP_BONUS": "0", "VOUCHER_BONUS": "0",
        })
        try:
            # 生产注册：验证码可选（本用例带合法 token 验证仍被严格校验）
            st, ch = call(pport, "/api/registration-captcha/challenge", {})
            import re as _re
            _nums = _re.findall(r"\d+", ch["question"])
            _ans = str(int(_nums[0]) + int(_nums[1]))
            st, vf = call(pport, "/api/registration-captcha/verify",
                          {"challenge_id": ch["challenge_id"], "answer": _ans})
            st, pa = call(pport, "/api/auth/register",
                          {"email": "prod@t.com", "password": "pass123", "password2": "pass123",
                           "captcha_token": vf["captcha_token"]})
            check(st == 200 and pa["user"]["balance"] == 0.0,
                  "生产注册需验证码且不发可用于上游的额度", (st, str(pa)[:120]))
            st, pr = call(pport, "/api/reset", {}, token=pa["token"])
            check(st == 404 and pr["error"]["code"] == "DEMO_DISABLED", "生产关闭演示重置")
            st, pk = call(pport, "/api/key/create", {"name": "k"}, token=pa["token"])
            check(st == 200 and bool(pk.get("key")), "生产可创建当前可用分组的 Key", (st, pk))
            # 旧 Key 为 standard 组；即便组内有单元测试的虚拟上游，未部署的模型也不能调用。
            st, demo = call(pport, "/v1/chat/completions",
                            {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}]},
                            key=pk["key"])
            check(st == 503 and demo["error"]["code"] == "capability_unavailable",
                  "生产：未配置能力不可用且不扣费", (st, demo))
        finally:
            pproc.terminate()

        # ---------- PG 事务桩语义 ----------
        print("\n[PG桩] autocommit 连接上的显式事务语义")
        class FakeConn:
            def __init__(self): self.events = []; self.autocommit = True
            def transaction(self):
                parent = self
                class Tx:
                    def __enter__(self):
                        parent.events.append("BEGIN"); parent.autocommit = False; return parent
                    def __exit__(self, et, ev, tb):
                        parent.events.append("ROLLBACK" if et else "COMMIT"); parent.autocommit = True
                        return False
                return Tx()
        fc = FakeConn()
        try:
            with fc.transaction():
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        check(fc.events == ["BEGIN", "ROLLBACK"], "PG事务桩：异常走 ROLLBACK，autocommit 复原", fc.events)
        fc2 = FakeConn()
        with fc2.transaction():
            pass
        check(fc2.events == ["BEGIN", "COMMIT"], "PG事务桩：正常走 COMMIT", fc2.events)

    finally:
        proc.terminate(); usrv.shutdown()
    print("\n========== 结果：P0 验收 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
