#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邮箱验证全流程验收（隔离库 + 子进程服务，不碰生产/真实邮件）。

2026-12-28 注册改版：注册只需 邮箱 + 密码（验证码可选/已弃用），
注册后向邮箱发送验证邮件（验证码 + 一键链接）；生产模式签到/兑换需先验证邮箱。
"""
import os, sys, json, tempfile, time, sqlite3, urllib.request, urllib.parse, subprocess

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
                "RL_REGISTER": "1000", "RL_LOGIN": "1000", "RL_FORGOT": "1000",
                "RL_RESET": "1000", "RL_VERIFY": "1000", "RL_RESEND": "1000"})
    env.pop("DATABASE_URL", None); env.pop("RENDER", None); env.pop("IS_RENDER", None)
    env.pop("SMTP_PASS", None)
    if extra_env:
        env.update(extra_env)
    log = open(os.path.join(tmp, "server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    for _ in range(80):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=2) as r:
                if r.status == 200:
                    return proc, log, os.path.join(tmp, "prod.db")
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.15)
    return proc, log, None

def db_path_of(tmp):
    return os.path.join(tmp, "prod.db")

def insert_verify_code(db, email, code, expires_in=86400, attempts=0):
    con = sqlite3.connect(db, timeout=15)
    try:
        con.execute("DELETE FROM email_verifications WHERE email=?", (email,))
        con.execute("INSERT INTO email_verifications(email,code,expires,used,attempts,created) VALUES(?,?,?,0,?,?)",
                    (email, code, time.time() + expires_in, attempts, time.time()))
        con.commit()
    finally:
        con.close()

def V(code):
    return "/api/auth/verify?" + urllib.parse.urlencode({"email": "v@t.com", "code": code})

def prod_suite():
    print("\n[PROD] 生产模式：注册即发验证邮件（未配置 SMTP → 发送失败降级）")
    tmp = tempfile.mkdtemp(prefix="ev_prod_")
    port = free_port()
    proc, log, db = start_server(tmp, port, {
        "PRODUCTION": "1", "ALLOW_MOCK_BILLING": "0",
        "UPSTREAM_REGISTRY": json.dumps({"unit-real": {
            "base_url": "http://127.0.0.1:9/v1", "key_env": "STUB_UPSTREAM_KEY",
            "upstream_model": "unit-real", "name": "本地桩", "vendor": "测试",
            "group_id": "standard", "list_in": 2.0, "list_out": 8.0}}),
        "STUB_UPSTREAM_KEY": "stub-key",
        "DATABASE_URL": "sqlite:///" + db_path_of(tmp),
        "SIGNUP_BONUS": "0", "VOUCHER_BONUS": "0",
    })
    try:
        st, r = call(port, "/api/auth/register", {"email": "v@t.com", "password": "pass123"})
        check(st == 200 and r.get("token"), "生产注册：仅邮箱+密码即可注册（无验证码）", (st, str(r)[:160]))
        check(r.get("verify", {}) and r["verify"].get("sent") is False,
              "未配置 SMTP → 邮件发送失败并如实告知（fail-closed，不留可用凭据）")
        check(r.get("user", {}).get("balance") == 0.0, "生产注册余额为 0")
        token = r["token"]

        st, me = call(port, "/api/auth/me", token=token)
        check(me["user"]["email_verified"] == 0, "注册后 email_verified=0")

        st, ci = call(port, "/api/checkin", {}, token=token)
        check(st == 403 and ci["error"]["code"] == "EMAIL_NOT_VERIFIED",
              "生产未验证 → 签到被拒（关闭免费余额口子）", (st, ci))

        # 邮件失败 → 无可用验证码；重发同样 503（如实降级）
        st, rs = call(port, "/api/auth/resend-verification", {}, token=token)
        check(st == 503 and rs["error"]["code"] == "MAIL_FAILED",
              "未配置 SMTP → 重发验证邮件 503 MAIL_FAILED", (st, rs))

        # 直接向隔离库写入验证码（模拟"邮件已送达"），逐项验证 verify 语义
        insert_verify_code(db, "v@t.com", "123456")
        st, j = call(port, V("000000"))
        check(st == 400 and j["error"]["code"] == "BAD_VERIFY", "错误验证码 → 400")
        st, j = call(port, V("123456"))
        check(st == 200 and j.get("ok"), "正确验证码 → 验证成功", (st, j))
        st, j = call(port, V("123456"))
        check(st == 200 and j.get("already") is True,
              "重复验证（邮件链接被再点一次）→ 幂等返回 already", (st, j))
        st, me = call(port, "/api/auth/me", token=token)
        check(me["user"]["email_verified"] == 1, "验证后 email_verified=1")

        st, ci = call(port, "/api/checkin", {}, token=token)
        check(st == 200 and abs(ci["amount"] - 0.10) < 1e-9,
              "验证后签到放行（+0.10 元）", (st, ci))
        st, ci2 = call(port, "/api/checkin", {}, token=token)
        check(st == 400 and ci2["error"]["code"] == "CHECKED_IN", "同日重复签到 → 拒绝")

        # 未知邮箱 / 过期 / 超次数
        st, j = call(port, "/api/auth/verify?" + urllib.parse.urlencode({"email": "nobody@t.com", "code": "123456"}))
        check(st == 400, "未知邮箱 → 400")
        st, r2 = call(port, "/api/auth/register", {"email": "v2@t.com", "password": "pass123"})
        check(st == 200 and r2.get("token"), "第二个账号注册（用于过期/超次用例）")
        insert_verify_code(db, "v2@t.com", "654321", expires_in=-10)
        st, j = call(port, "/api/auth/verify?" + urllib.parse.urlencode({"email": "v2@t.com", "code": "654321"}))
        check(st == 400 and j["error"]["code"] == "BAD_VERIFY", "过期验证码 → 400")
        insert_verify_code(db, "v2@t.com", "111111", attempts=5)
        st, j = call(port, "/api/auth/verify?" + urllib.parse.urlencode({"email": "v2@t.com", "code": "111111"}))
        check(st == 400 and j["error"]["code"] == "TOO_MANY_ATTEMPTS", "超过尝试上限 → 作废")

        # 已验证用户再重发 → already
        st, rs = call(port, "/api/auth/resend-verification", {}, token=token)
        check(st == 200 and rs.get("already"), "已验证用户重发 → already（不再发码）")
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except Exception: proc.kill()
        log.close()

def demo_suite():
    print("\n[DEMO] 原型模式：注册不强制邮箱验证，签到不受影响")
    tmp = tempfile.mkdtemp(prefix="ev_demo_")
    port = free_port()
    proc, log, _db = start_server(tmp, port, {})
    try:
        st, r = call(port, "/api/auth/register", {"email": "demo@t.com", "password": "pass123"})
        check(st == 200 and r.get("token"), "原型注册放行")
        st, ci = call(port, "/api/checkin", {}, token=r["token"])
        check(st == 200 and ci["amount"] >= 0, "原型模式签到不受邮箱验证影响", (st, ci))
        st, j = call(port, "/api/auth/verify?" + urllib.parse.urlencode({"email": "ghost@t.com", "code": "000000"}))
        check(st == 400, "原型模式 verify 对未知邮箱同样拒绝")
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except Exception: proc.kill()
        log.close()

def main():
    print("=== 邮箱验证全流程验收 ===")
    prod_suite()
    demo_suite()
    print("\n========== 结果：邮箱验证 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
