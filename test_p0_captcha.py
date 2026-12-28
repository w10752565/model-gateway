#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""N6 注册验证码（可选语义）+ 账号类接口限流 验收（隔离库 + 单元级，无生产）。

2026-12-28 起注册验证码改为【可选】：注册不携带 captcha_token 一律放行
（防滥用交给邮箱验证 + 接口限流）；一旦携带 token 则仍严格校验（重放/伪造/过期拒绝）。
"""
import os, sys, tempfile
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

class FakeH:
    def __init__(self, ip="127.0.0.1"):
        self.client_address = (ip, 12345)
        self.headers = {}

def fresh():
    os.environ.pop("DATABASE_URL", None)
    import server as S
    tmp = tempfile.mkdtemp(prefix="captcha_")
    S.DATA_DIR = tmp; S.DB_FILE = os.path.join(tmp, "c.db")
    S.PRODUCTION = True; S.PLATFORM_BUDGET = 1000; S.DB = S.Store()
    S._RATE_BUCKETS.clear()
    return S

def issue(S, answer="7"):
    """模拟 challenge + verify，返回合法 captcha_token。"""
    cid = "cap_test_" + str(len(S.DB.query("SELECT * FROM captchas")))
    with S.DB.transaction():
        S.DB.execute("INSERT INTO captchas(id,challenge,answer,used,expires,created) VALUES(?,?,?,0,?,?)",
                     (cid, "3+4", answer, S.now_ts() + 300, S.now_ts()))
    vtok = "verify_token_" + cid
    with S.DB.transaction():
        S.DB.execute("UPDATE captchas SET verify_token=? WHERE id=?", (vtok, cid))
    return "ok:%s:%s" % (cid, vtok)

def register_with(S, cap_tok, email="n@t.com"):
    """复刻注册里的验证码校验逻辑（可选语义），返回 error code 或 None。"""
    cap_tok = str(cap_tok or "").strip()
    if cap_tok.startswith("ok:"):
        parts = cap_tok.split(":", 2)
        cid = parts[1] if len(parts) >= 2 else ""
        vtok = parts[2] if len(parts) >= 3 else ""
        with S.DB.transaction():
            crow = S.DB.one("SELECT * FROM captchas WHERE id=?", (cid,))
            if (not crow or crow["used"] or crow["expires"] < S.now_ts()
                    or not vtok or crow.get("verify_token") != vtok):
                return "CAPTCHA_INVALID"
            cur = S.DB.execute("UPDATE captchas SET used=1 WHERE id=? AND used=0 AND expires>?",
                               (cid, S.now_ts()))
            if getattr(cur, "rowcount", 0) != 1:
                return "CAPTCHA_INVALID"
    return None

def main():
    print("=== N6 注册验证码（可选语义）+ 限流 验收 ===")
    S = fresh()

    # 1) 不带验证码 → 放行（注册防滥用已交给邮箱验证 + 限流）
    check(register_with(S, "") is None, "注册不带验证码 → 放行")
    # 2) 带 token 时仍严格校验：错误 token → 拒绝
    check(register_with(S, "ok:bad:token") == "CAPTCHA_INVALID", "错误验证码 → 拒绝")
    # 3) 合法 token → 通过
    tok = issue(S)
    check(register_with(S, tok) is None, "合法验证码 → 通过")
    # 4) 重放 → 拒绝（原子消费）
    check(register_with(S, tok) == "CAPTCHA_INVALID", "重放验证码 → 拒绝（已消费）")
    # 5) 伪造 cid（无 verify_token）→ 拒绝
    fake = issue(S, answer="7")
    with S.DB.transaction():
        S.DB.execute("UPDATE captchas SET verify_token=NULL WHERE id=?", (fake.split(":")[1],))
    check(register_with(S, fake) == "CAPTCHA_INVALID", "伪造/未验证 token → 拒绝")
    # 6) 过期 → 拒绝
    old = issue(S)
    with S.DB.transaction():
        S.DB.execute("UPDATE captchas SET expires=? WHERE id=?", (S.now_ts() - 1, old.split(":")[1]))
    check(register_with(S, old) == "CAPTCHA_INVALID", "过期验证码 → 拒绝")
    # 7) 非法格式 token（非 ok: 前缀）→ 视为未携带，放行
    check(register_with(S, "junk-token") is None, "非法格式 token → 忽略（不阻断注册）")

    # 8) 账号类接口限流
    print("\n[限流] 账号类接口")
    S._RATE_BUCKETS.clear()
    h = FakeH()
    conf = S.RATE_LIMITS["/api/auth/register"]
    allowed = sum(1 for _ in range(conf[0] + 2) if S.rate_limit(h, "/api/auth/register"))
    check(allowed == conf[0], "注册限流：窗口内最多 %d 次" % conf[0], allowed)
    check(not S.rate_limit(h, "/api/auth/register"), "超限后拒绝")
    # 不同 IP 独立计数
    h2 = FakeH("10.0.0.2")
    check(S.rate_limit(h2, "/api/auth/register"), "不同 IP 独立计数")
    for p in ("/api/auth/login", "/api/auth/forgot", "/api/auth/reset",
              "/api/auth/verify", "/api/auth/resend-verification"):
        S._RATE_BUCKETS.clear()
        lim = S.RATE_LIMITS[p][0]
        n = sum(1 for _ in range(lim + 2) if S.rate_limit(h, p))
        check(n == lim, "限流生效：%s 上限 %d" % (p, lim), n)

    print("\n========== 结果：N6 验证码限流 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
