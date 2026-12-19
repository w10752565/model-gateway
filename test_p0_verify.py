#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""N1 并发核销验收：原子 CAS / 恰好一次入账 / 账本分流 / 审计（隔离库，无生产）。"""
import os, sys, tempfile, threading, time
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def fresh_store():
    os.environ.pop("DATABASE_URL", None)
    import server as S
    tmp = tempfile.mkdtemp(prefix="verify_")
    S.DATA_DIR = tmp; S.DB_FILE = os.path.join(tmp, "v.db")
    S.PRODUCTION = False; S.PLATFORM_BUDGET = 1000
    S.DB = S.Store()
    return S

def seed_user(S, uid="u1", balance=0.0, referred_by=None):
    with S.DB.transaction():
        S.DB.execute("""INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order,referred_by)
                        VALUES(?,?,?,?,?,0,'active','benefits_first',?)""",
                     (uid, uid + "@t.com", "x", "y", balance, referred_by))
    return uid

def make_order(S, uid, oid, kind="wallet", credit=50.0, pay=50.0, ledger="users"):
    with S.DB.transaction():
        S.DB.execute("""INSERT INTO orders(id,user_id,kind,name,pay,credit,method,status,created,paid_at,invoiced,
                        plan_days,plan_daily,ledger)
                        VALUES(?,?,?,?,?,?,'alipay','pending',?,NULL,0,7,NULL,?)""",
                     (oid, uid, kind, "测试订单", pay, credit, S.now_ts(), ledger))

def main():
    print("=== N1 并发核销 / 账本分流 验收 ===")
    S = fresh_store()

    # ---- 测试1：两个并发核销同一订单，恰好一次入账/佣金/套餐 ----
    print("\n[并发] 同一订单两个核销请求")
    seed_user(S, "u_conc", 0.0)
    # 推广人链路：u_ref 是推广人(partner=1)，u_conc 被推荐(referred_by=u_ref)
    seed_user(S, "u_ref", 0.0)
    with S.DB.transaction():
        S.DB.execute("UPDATE users SET partner=1 WHERE id=?", ("u_ref",))
        S.DB.execute("UPDATE users SET referred_by=? WHERE id=?", ("u_ref", "u_conc"))
    make_order(S, "u_conc", "ORDCONC", "wallet", 50.0, 50.0)

    results = []
    def worker(i):
        r = S.verify_order("ORDCONC", operator="op%d" % i, expected_pay=50.0,
                           payment_ref="REF-%d" % i)
        results.append(r)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads: t.start()
    for t in threads: t.join()

    ok_count = sum(1 for r in results if r[1] is None and r[0] and not r[0].get("already_verified"))
    check(ok_count == 1, "并发：恰好 1 个请求真正核销成功", results)
    bal = S.DB.one("SELECT balance FROM users WHERE id='u_conc'")["balance"]
    check(abs(bal - 50.0) < 1e-6, "并发：余额恰好 +50 一次", bal)
    audits = S.DB.query("SELECT * FROM verify_audits WHERE order_id='ORDCONC'")
    check(len(audits) == 1, "并发：审计记录恰好 1 条", len(audits))
    if audits:
        a = audits[0]
        check(bool(a.get("operator")) and bool(a.get("payment_ref")) and bool(a.get("created")),
              "审计含操作人/凭据引用/时间", a)
    comm = S.DB.query("SELECT * FROM commissions WHERE order_id='ORDCONC'")
    check(len(comm) == 1, "并发：佣金恰好 1 笔", len(comm))
    st = S.DB.one("SELECT status FROM orders WHERE id='ORDCONC'")["status"]
    check(st == "paid", "订单状态 paid")

    # ---- 测试2：套餐订单并发核销，恰好一个套餐 ----
    print("\n[并发] 套餐订单核销只发一个套餐")
    seed_user(S, "u_plan", 0.0)
    make_order(S, "u_plan", "ORDPLAN", "weekly", 60.0, 39.0)
    results2 = []
    def worker2(i):
        results2.append(S.verify_order("ORDPLAN", operator="op%d" % i))
    ts = [threading.Thread(target=worker2, args=(i,)) for i in range(3)]
    for t in ts: t.start()
    for t in ts: t.join()
    plans = S.DB.query("SELECT * FROM plans WHERE user_id='u_plan' AND kind='weekly'")
    check(len(plans) == 1, "并发：套餐恰好 1 个", len(plans))

    # ---- 测试3：人民币钱包账本分流 ----
    print("\n[账本] rmb 待核单核销进 rmb_wallet，不进 users.balance")
    seed_user(S, "u_rmb", 0.0)
    make_order(S, "u_rmb", "ORDRMB", "wallet", 100.0, 100.0, ledger="rmb")
    S.verify_order("ORDRMB", operator="admin", payment_ref="WECHAT-REF-001")
    ubal = S.DB.one("SELECT balance FROM users WHERE id='u_rmb'")["balance"]
    rbal_row = S.DB.one("SELECT balance FROM rmb_wallet WHERE user_id='u_rmb'")
    check(abs(ubal - 0.0) < 1e-6, "人民币充值核销后 users.balance 不变", ubal)
    check(rbal_row and abs(rbal_row["balance"] - 100.0) < 1e-6,
          "人民币充值核销后进 rmb_wallet 账本", rbal_row)
    ra = S.DB.query("SELECT * FROM verify_audits WHERE order_id='ORDRMB'")
    check(len(ra) == 1 and ra[0]["payment_ref"] == "WECHAT-REF-001",
          "人民币核销审计含凭据引用", ra)

    # ---- 测试4：金额不符 / 重复核销不重复入账 ----
    print("\n[拒绝] 金额不符与重复核销")
    seed_user(S, "u_dup", 0.0)
    make_order(S, "u_dup", "ORDDUP", "wallet", 20.0, 20.0)
    r, code = S.verify_order("ORDDUP", operator="admin", expected_pay=19.0)
    check(code == "pay_mismatch", "金额不符拒绝核销", code)
    check(abs(S.DB.one("SELECT balance FROM users WHERE id='u_dup'")["balance"]) < 1e-6,
          "拒绝后余额不变")
    r, code = S.verify_order("ORDDUP", operator="admin", expected_pay=20.0)
    check(code is None, "首次正确核销成功")
    r2, code2 = S.verify_order("ORDDUP", operator="admin", expected_pay=20.0)
    check(code2 == "already_verified", "重复核销返回 already_verified", code2)
    check(abs(S.DB.one("SELECT balance FROM users WHERE id='u_dup'")["balance"] - 20.0) < 1e-6,
          "重复核销不重复入账")

    print("\n========== 结果：N1 核销 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
