# -*- coding: utf-8 -*-
"""
P2 端到端自测：子账户 / 推广分佣 / 兑换码 / 签到 / 工单升级
====================================================================
复用 test_p0p1.py 的临时实例夹具（拷到临时目录、SQLite、跑完清理），不碰正式数据。
用法：python test_p2.py
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import test_p0p1 as T
from test_p0p1 import check, db_rows, db_exec, call_chat

CST = timezone(timedelta(hours=8))
ADMIN = {"X-Admin-Token": "test-admin-token"}

def pay_order(cl, tok, product, amount=None, method="alipay"):
    """P0-1：充值→建待核订单→管理员核销到账（替代旧的即时到账演示）。"""
    body = {"product": product, "method": method}
    if amount is not None:
        body["amount"] = amount
    st, js, _ = cl.post("/api/topup", body, token=tok)
    if st != 200:
        return st, js
    oid = js["order"]["id"]
    return cl.post("/api/admin/order/verify", {"order_id": oid}, headers=ADMIN)


def reg(cl, email, **kw):
    body = {"email": email, "password": "pass123", "password2": "pass123"}
    body.update(kw)
    st, js, _ = cl.post("/api/auth/register", body)
    return st, js


def main():
    tmp = tempfile.mkdtemp(prefix="gw_p2_")
    port = T.free_port()
    proc = None
    try:
        proc, cl, log = T.start_server(tmp, port)
        db = os.path.join(tmp, "data", "gateway.db")

        # ============================================================
        print("== 1. 子账户：开关 / 邀请 / 成员管理 / 付费归属 ==")
        st, js = reg(cl, "owner@t.com")
        tok_o, uid_o = js["token"], js["user"]["id"]
        st, js, _ = cl.post("/api/sub/invite/create", {"name": "x"}, token=tok_o)
        check(st == 403 and js["error"]["code"] == "SUB_DISABLED", "未开启子账户 → 创建邀请 403 SUB_DISABLED")
        st, js, _ = cl.get("/api/sub", token=tok_o)
        check(st == 200 and js["sub_enabled"] is False and js["members"] == [] and js["invites"] == [],
              "GET /api/sub 初始：未开启、空列表")
        st, js, _ = cl.post("/api/sub/toggle", {"enabled": True}, token=tok_o)
        check(st == 200 and js["sub_enabled"] is True, "开启子账户功能")
        st, js, _ = cl.post("/api/sub/invite/create", {"name": "设计组", "max_uses": 2, "expires_days": 7}, token=tok_o)
        check(st == 200 and js["invite"]["token"].startswith("inv_"), "创建邀请链接（限 2 人 · 7 天）")
        inv_tok, inv_id = js["invite"]["token"], js["invite"]["id"]
        st, js, _ = cl.get("/api/sub", token=tok_o)
        iv = js["invites"][0]
        check("/login?invite=" + inv_tok in (iv["link"] or "") and iv["status"] == "有效",
              "邀请列表带注册链接且状态=有效", iv.get("link"))

        st, js = reg(cl, "m1@t.com", invite=inv_tok)
        check(st == 200 and js["user"]["balance"] == 0.0 and js["user"]["is_sub"] is True,
              "用邀请注册 → 子账户，无赠金")
        tok_m, uid_m = js["token"], js["user"]["id"]
        st, js, _ = cl.get("/api/overview", token=tok_m)
        check(st == 200 and js["is_sub"] and js["sub"]["parent_email"] == "owner@t.com"
              and len(js["plans"]) == 1 and js["plans"][0]["kind"] == "voucher"
              and abs(js["balance"] - 88.0) < 1e-9 and js["sub"]["spent"] == 0,
              "子账户总览：显示主账号余额与卡券")
        st, js = reg(cl, "m2@t.com", invite=inv_tok)
        check(st == 200 and js["user"]["is_sub"], "第 2 个子账户加入成功")
        tok_m2, uid_m2 = js["token"], js["user"]["id"]
        st, js = reg(cl, "m3@t.com", invite=inv_tok)
        check(st == 400 and js["error"]["code"] == "INVITE_INVALID", "邀请超次数 → 400 INVITE_INVALID")
        # 撤销邀请
        st, js, _ = cl.post("/api/sub/invite/create", {"name": "临时邀请", "max_uses": 5}, token=tok_o)
        iv2, iv2_id = js["invite"]["token"], js["invite"]["id"]
        cl.post("/api/sub/invite/revoke", {"id": iv2_id}, token=tok_o)
        st, js = reg(cl, "m4@t.com", invite=iv2)
        check(st == 400 and js["error"]["code"] == "INVITE_INVALID", "已撤销邀请 → 400 INVITE_INVALID")
        st, js, _ = cl.get("/api/sub", token=tok_o)
        stat = {x["id"]: x["status"] for x in js["invites"]}
        check(stat.get(inv_id) == "已用完" and stat.get(iv2_id) == "已撤销", "邀请状态：已用完 / 已撤销", stat)

        # 子账户权限
        st, js, _ = cl.post("/api/topup", {"product": "wallet", "amount": 10}, token=tok_m)
        check(st == 403 and js["error"]["code"] == "SUB_ACCOUNT_FORBIDDEN", "子账户充值 → 403 SUB_ACCOUNT_FORBIDDEN")
        st, js, _ = cl.post("/api/topup", {"product": "weekly"}, token=tok_m)
        check(st == 403, "子账户买套餐 → 403")
        st, js, _ = cl.post("/api/redeem", {"code": "GW-AAAA-BBBB"}, token=tok_m)
        check(st == 403 and js["error"]["code"] == "SUB_ACCOUNT_FORBIDDEN", "子账户兑换 → 403")
        st, js, _ = cl.post("/api/checkin", {}, token=tok_m)
        check(st == 403, "子账户签到 → 403")
        st, js, _ = cl.post("/api/referral/join", {}, token=tok_m)
        check(st == 403, "子账户参与推广 → 403")
        st, js, _ = cl.post("/api/sub/toggle", {"enabled": False}, token=tok_m)
        check(st == 403 and js["error"]["code"] == "SUB_ACCOUNT_FORBIDDEN", "子账户管团队 → 403")
        st, js, _ = cl.post("/api/sub/member/create", {"email": "x@t.com", "password": "pass123"}, token=tok_o)
        check(st == 200 and js["member"]["email"] == "x@t.com", "主账号直接新建成员")
        st, js, _ = cl.post("/api/sub/member/create", {"email": "x@t.com", "password": "pass123"}, token=tok_o)
        check(st == 409 and js["error"]["code"] == "DUPLICATE", "新建重复邮箱成员 → 409")

        # 子账户调用 → 扣主账号
        st, js, _ = cl.post("/api/key/create", {"name": "m1-key"}, token=tok_m)
        k_m = js["key"]
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 200 and len(js["_billing"]["layers"]) >= 1 and js["_billing"]["layers"][0]["layer"] == "voucher",
              "子账户调用成功，扣主账号体验券", js.get("_billing"))
        charged1 = js["_billing"]["charged"]
        st, ov_o, _ = cl.get("/api/overview", token=tok_o)
        st, ov_m, _ = cl.get("/api/overview", token=tok_m)
        check(ov_o["ok_calls"] == 1 and abs(ov_o["total_cost"] - charged1) < 1e-9,
              "主账号总览计入子账户消费", (ov_o["ok_calls"], ov_o["total_cost"], charged1))
        check(ov_m["ok_calls"] == 1 and abs(ov_m["total_cost"] - charged1) < 1e-9,
              "子账户总览只统计自己")
        st, js, _ = cl.get("/api/logs?type=consume", token=tok_o)
        check(len(js["logs"]) == 1 and js["logs"][0].get("member_email") == "m1@t.com",
              "主账号消费日志能看到子账户归属", js["logs"][:1])
        st, js, _ = cl.get("/api/usage/daily?days=7", token=tok_o)
        check(js["days"][-1]["total"] > 0 and any("m1" in k["key_name"] for k in js["keys"]),
              "主账号日用量图含子账户 Key（带成员前缀）", js["keys"])
        st, js, _ = cl.get("/api/usage/daily?days=7", token=tok_m)
        check(js["days"][-1]["total"] > 0 and all("m1" in k["key_name"] for k in js["keys"]),
              "子账户日用量只含自己")

        # 成员消费封顶
        st, js, _ = cl.post("/api/sub/member/update", {"id": uid_m, "spend_cap": 0}, token=tok_o)
        check(st == 200 and js["spend_cap"] == 0.0, "设置成员消费封顶 = 0")
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 402 and js["error"]["code"] == "member_quota_exhausted", "成员超封顶 → 402 member_quota_exhausted")
        cl.post("/api/sub/member/update", {"id": uid_m, "spend_cap": 100}, token=tok_o)
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 200, "提高封顶后恢复调用")
        st, js, _ = cl.get("/api/sub", token=tok_o)
        mem = next(m for m in js["members"] if m["id"] == uid_m)
        check(mem["spent"] > 0 and mem["spend_cap"] == 100.0 and mem["keys"] == 1, "成员列表带已用/封顶/Key 数", mem)

        # 主账号关闭子账户 → 成员调用被拒
        cl.post("/api/sub/toggle", {"enabled": False}, token=tok_o)
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 403 and js["error"]["code"] == "sub_accounts_disabled", "主账号关闭子账户 → 403 sub_accounts_disabled")
        cl.post("/api/sub/toggle", {"enabled": True}, token=tok_o)
        # 停用/启用成员
        st, js, _ = cl.post("/api/sub/member/status", {"id": uid_m, "status": "disabled"}, token=tok_o)
        check(st == 200 and js["status"] == "disabled", "停用成员")
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 403 and js["error"]["code"] == "account_disabled", "停用成员的 Key → 403 account_disabled")
        cl.post("/api/sub/member/status", {"id": uid_m, "status": "active"}, token=tok_o)
        st, js, _ = cl.post("/api/auth/login", {"email": "m1@t.com", "password": "pass123"})
        check(st == 200, "重新启用后可登录")
        tok_m = js["token"]
        st, js, _ = call_chat(cl, k_m, "deepseek-chat", "a" * 100)
        check(st == 200, "重新启用后 Key 可用")

        # ============================================================
        print("== 2. 推广分佣：成为伙伴 / 归因锁定 / 有效付费用户 / 等级 / 转余额 / 提现 ==")
        st, js = reg(cl, "partner@t.com")
        tok_p, uid_p = js["token"], js["user"]["id"]
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(st == 200 and js["partner"] is False and js["code"] is None, "未加入前不是伙伴")
        st, js, _ = cl.post("/api/referral/transfer", {"amount": 1}, token=tok_p)
        check(st == 403 and js["error"]["code"] == "NOT_PARTNER", "非伙伴转余额 → 403 NOT_PARTNER")
        st, js, _ = cl.post("/api/referral/join", {}, token=tok_p)
        check(st == 200 and js["partner"] is True and js["code"].startswith("R"), "自助成为渠道伙伴并生成推广码", js.get("code"))
        code = js["code"]
        st, js, _ = cl.post("/api/referral/join", {}, token=tok_p)
        check(js["code"] == code, "重复加入返回原推广码")

        # 归因锁定：小写也可以；之后无法更改
        st, js = reg(cl, "b1@t.com", ref=code.lower())
        tok_b1 = js["token"]
        check(db_rows(db, "SELECT referred_by FROM users WHERE email='b1@t.com'")[0]["referred_by"] == uid_p,
              "注册带 ref → 归因到推广人（大小写不敏感）")
        st, js = reg(cl, "b2@t.com", ref=code)
        tok_b2 = js["token"]
        st, js, _ = pay_order(cl, tok_b1, "wallet", 100)
        check(st == 200, "被推荐人 b1 钱包充值 100（待核订单→管理员核销）")
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["total_commission"] - 10.0) < 1e-6 and js["stats"]["valid_paid_users"] == 1
              and js["stats"]["level"]["code"] == "L1" and abs(js["stats"]["level"]["rate"] - 0.10) < 1e-9,
              "第 1 个有效付费用户：10% → 佣金 10.0（L1）", js["stats"]["total_commission"])
        st, js, _ = pay_order(cl, tok_b2, "monthly_basic")
        check(st == 200, "b2 买月卡 99（核销后到账）")
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["total_commission"] - 19.9) < 1e-6 and js["stats"]["valid_paid_users"] == 2,
              "第 2 个有效付费用户：99×10%=9.9 → 累计 19.9", js["stats"]["total_commission"])
        st, js = reg(cl, "b3@t.com", ref=code)
        tok_b3 = js["token"]
        st, js, _ = pay_order(cl, tok_b3, "weekly", method="wechat")
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["total_commission"] - 25.75) < 1e-6 and js["stats"]["level"]["code"] == "L2"
              and js["stats"]["valid_paid_users"] == 3,
              "第 3 个有效付费用户：升 L2(15%) 当月按 39×15%=5.85 → 25.75", js["stats"])
        st, js = reg(cl, "b4@t.com", ref=code)
        tok_b4 = js["token"]
        st, js, _ = pay_order(cl, tok_b4, "wallet", 100)
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["total_commission"] - 40.75) < 1e-6, "b4 充值 100 → 按 15% 佣金 15 → 累计 40.75",
              js["stats"]["total_commission"])
        st, js = reg(cl, "b5@t.com", ref=code)
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(js["stats"]["referred_total"] == 5 and js["stats"]["valid_paid_users"] == 4,
              "未付费被推荐人：计入邀请数但不计有效付费用户", (js["stats"]["referred_total"], js["stats"]["valid_paid_users"]))
        check(all("***@" in r["email"] for r in js["stats"]["referred"]), "被推荐人邮箱脱敏展示")
        check(js["link"] and ("/login?ref=" + code) in js["link"], "推广链接指向 /login?ref=CODE", js.get("link"))

        st, js, _ = cl.get("/api/auth/me", token=tok_p)
        bal_before = js["user"]["balance"]
        st, js, _ = cl.post("/api/referral/transfer", {"amount": 10}, token=tok_p)
        check(st == 200 and abs(js["commission_balance"] - 30.75) < 1e-6, "佣金转余额 10 → 佣金余额 30.75")
        st, js, _ = cl.get("/api/auth/me", token=tok_p)
        check(abs(js["user"]["balance"] - (bal_before + 10)) < 1e-6, "钱包余额 +10", (bal_before, js["user"]["balance"]))
        st, js, _ = cl.post("/api/referral/withdraw", {"amount": 5}, token=tok_p)
        check(st == 400 and js["error"]["code"] == "ACCOUNT_REQUIRED", "提现缺收款账户 → 400")
        st, js, _ = cl.post("/api/referral/withdraw", {"amount": 0.5, "account": "支付宝 a@b.com"}, token=tok_p)
        check(st == 400 and js["error"]["code"] == "BAD_AMOUNT", "低于最低提现额 → 400")
        st, js, _ = cl.post("/api/referral/withdraw", {"amount": 5, "account": "支付宝 a@b.com"}, token=tok_p)
        check(st == 200 and js["payout"]["status"] == "pending" and abs(js["commission_balance"] - 25.75) < 1e-6,
              "提现 5 → 生成待处理提现单，佣金余额 25.75")
        st, js, _ = cl.post("/api/referral/withdraw", {"amount": 999, "account": "x"}, token=tok_p)
        check(st == 400 and js["error"]["code"] == "INSUFFICIENT_COMMISSION", "超额提现 → 400 INSUFFICIENT_COMMISSION")
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(len(js["payouts"]) == 2 and {p["kind"] for p in js["payouts"]} == {"transfer", "withdraw"}, "流水含转余额 + 提现")
        # 未付款的被推荐人不产生佣金
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["commission_balance"] - 25.75) < 1e-6, "佣金余额与流水一致")

        # ============================================================
        print("== 3. 兑换码：管理员生成 / 兑换 / 重复 / 过期 / 次数 ==")
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "wallet", "value": 50, "count": 2})
        check(st == 401 and js["error"]["code"] == "BAD_ADMIN_TOKEN", "无管理员口令 → 401")
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "xx", "value": 10}, headers=ADMIN)
        check(st == 400, "非法 kind → 400")
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "wallet", "value": 50, "count": 2}, headers=ADMIN)
        check(st == 200 and len(js["codes"]) == 2 and js["codes"][0].startswith("GW-"), "生成 2 个钱包兑换码", js.get("codes"))
        c1, c2 = js["codes"]
        st, js = reg(cl, "r1@t.com")
        tok_r1, uid_r1 = js["token"], js["user"]["id"]
        st, js = reg(cl, "r2@t.com")
        tok_r2 = js["token"]
        st, js, _ = cl.post("/api/redeem", {"code": c1.lower()}, token=tok_r1)
        check(st == 200 and js["kind"] == "wallet" and abs(js["value"] - 50) < 1e-9, "r1 兑换 ¥50 钱包（小写也认）")
        st, js, _ = cl.get("/api/auth/me", token=tok_r1)
        check(abs(js["user"]["balance"] - 138.0) < 1e-6, "兑换后余额 88+50=138", js["user"]["balance"])
        st, js, _ = cl.post("/api/redeem", {"code": c1}, token=tok_r1)
        check(st == 400 and js["error"]["code"] in ("REDEEM_USED", "REDEEM_DUPLICATE"), "同码再兑 → 400", js)
        st, js, _ = cl.post("/api/redeem", {"code": c1}, token=tok_r2)
        check(st == 400 and js["error"]["code"] == "REDEEM_USED", "一次性码被 r1 用掉后 r2 → REDEEM_USED")
        st, js, _ = cl.post("/api/redeem", {"code": c2}, token=tok_r2)
        check(st == 200, "r2 兑换第 2 个码成功")
        st, js, _ = cl.post("/api/redeem", {"code": "GW-NOPE-NOPE"}, token=tok_r1)
        check(st == 400 and js["error"]["code"] == "REDEEM_INVALID", "不存在的码 → REDEEM_INVALID")
        # 多次码 + 已兑换拦截
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "wallet", "value": 10, "count": 1, "max_uses": 2, "expires_days": 1}, headers=ADMIN)
        cm = js["codes"][0]
        st, js, _ = cl.post("/api/redeem", {"code": cm}, token=tok_r1)
        st, js, _ = cl.post("/api/redeem", {"code": cm}, token=tok_r1)
        check(st == 400 and js["error"]["code"] == "REDEEM_DUPLICATE", "同一用户重复兑多次码 → REDEEM_DUPLICATE")
        st, js, _ = cl.post("/api/redeem", {"code": cm}, token=tok_r2)
        check(st == 200, "多次码第 2 个用户可兑")
        st, js, _ = cl.post("/api/redeem", {"code": cm}, token=tok_b1)
        check(st == 400 and js["error"]["code"] == "REDEEM_USED", "多次码用尽后第 3 人 → REDEEM_USED")
        # 过期
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "wallet", "value": 5, "count": 1, "expires_days": 1}, headers=ADMIN)
        cexp = js["codes"][0]
        db_exec(db, "UPDATE redeem_codes SET expires=? WHERE code=?", (T.time.time() - 10, cexp))
        st, js, _ = cl.post("/api/redeem", {"code": cexp}, token=tok_r1)
        check(st == 400 and js["error"]["code"] == "REDEEM_EXPIRED", "过期码 → REDEEM_EXPIRED")
        # 权益类码
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "voucher", "value": 8, "days": 30, "count": 1}, headers=ADMIN)
        cv = js["codes"][0]
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "weekly", "value": 60, "days": 7, "count": 1}, headers=ADMIN)
        cw = js["codes"][0]
        st, js, _ = cl.post("/api/admin/redeem/gen", {"kind": "monthly", "value": 150, "daily": 5, "days": 30, "count": 1}, headers=ADMIN)
        cmon = js["codes"][0]
        for c in (cv, cw, cmon):
            st, js, _ = cl.post("/api/redeem", {"code": c}, token=tok_r1)
        st, js, _ = cl.get("/api/plans", token=tok_r1)
        kinds = {p["kind"]: p for p in js["plans"]}
        check(set(["voucher", "weekly", "monthly"]) <= set(kinds), "兑换体验券 / 7天卡 / 月卡成功入账", list(kinds))
        check(abs(kinds["voucher"]["remaining"] - 8) < 1e-9 and kinds["voucher"]["scope_group"] == "standard",
              "兑换体验券 ¥8 限标准分组")
        check(abs(kinds["weekly"]["remaining"] - 60) < 1e-9 and abs(kinds["monthly"]["daily_allowance"] - 5) < 1e-9,
              "兑换 7天卡 ¥60 / 月卡 ¥150 日 ¥5")
        st, js, _ = cl.get("/api/logs?type=redeem", token=tok_r1)
        check(st == 200 and len(js["logs"]) >= 3 and all(x["type"] == "redeem" for x in js["logs"]), "日志·兑换 记录兑换流水")
        st, js, _ = cl.get("/api/logs?type=all", token=tok_r1)
        check(any(x["type"] == "redeem" for x in js["logs"]), "日志·全部 混合含兑换记录")

        # ============================================================
        print("== 4. 每日签到：首签 / 重复 / 连续 7 天加奖 ==")
        st, js = reg(cl, "ck@t.com")
        tok_ck, uid_ck = js["token"], js["user"]["id"]
        st, js, _ = cl.get("/api/checkin", token=tok_ck)
        check(st == 200 and js["checked_today"] is False and js["streak"] == 0, "初始未签到")
        st, js, _ = cl.post("/api/checkin", {}, token=tok_ck)
        check(st == 200 and abs(js["amount"] - 0.10) < 1e-9 and js["streak"] == 1, "首签得 ¥0.10 · 连续 1 天")
        check(abs(js["balance"] - 88.10) < 1e-6, "签到后钱包 88.10", js["balance"])
        st, js, _ = cl.post("/api/checkin", {}, token=tok_ck)
        check(st == 400 and js["error"]["code"] == "CHECKED_IN", "同日重复签到 → 400 CHECKED_IN")
        # 模拟连续 6 天 → 今天第 7 天
        today = datetime.now(CST).strftime("%Y-%m-%d")
        yday = (datetime.now(CST) - timedelta(days=1)).strftime("%Y-%m-%d")
        db_exec(db, "DELETE FROM checkins WHERE user_id=?", (uid_ck,))
        db_exec(db, "INSERT INTO checkins(id,user_id,date,amount,streak,ts) VALUES(?,?,?,0.1,6,?)",
                ("ck_sim", uid_ck, yday, T.time.time() - 86400))
        st, js, _ = cl.post("/api/checkin", {}, token=tok_ck)
        check(st == 200 and js["streak"] == 7 and abs(js["amount"] - 0.60) < 1e-9,
              "连续第 7 天 → ¥0.10 + 加奖 ¥0.50 = ¥0.60", js)
        # 断签重置
        db_exec(db, "DELETE FROM checkins WHERE user_id=?", (uid_ck,))
        db_exec(db, "INSERT INTO checkins(id,user_id,date,amount,streak,ts) VALUES(?,?,?,0.1,9,?)",
                ("ck_old", uid_ck, (datetime.now(CST) - timedelta(days=3)).strftime("%Y-%m-%d"), T.time.time() - 3 * 86400))
        st, js, _ = cl.post("/api/checkin", {}, token=tok_ck)
        check(st == 200 and js["streak"] == 1 and abs(js["amount"] - 0.10) < 1e-9, "断签后重新从 1 开始")
        st, js, _ = cl.get("/api/checkin", token=tok_ck)
        check(js["checked_today"] is True and js["streak"] == 1 and len(js["history"]) >= 1, "签到状态查询正确")

        # ============================================================
        print("== 5. 工单：分类 / 线程 / 邮件通知(演示) / 一键结案 / 越权 ==")
        st, js = reg(cl, "tk@t.com")
        tok_tk = js["token"]
        st, js, _ = cl.get("/api/tickets", token=tok_tk)
        check(st == 200 and "配额、计费与退款" in js["categories"] and js["tickets"] == [], "工单页返回分类清单")
        st, js, _ = cl.post("/api/ticket", {"title": "多扣费了", "category": "配额、计费与退款",
                                            "priority": "高", "content": "请核对这笔流水的扣费"}, token=tok_tk)
        check(st == 200 and js["ticket"]["status"] == "待受理" and js["ticket"]["category"] == "配额、计费与退款"
              and js["email_sent"] is False and "演示" in js["email_note"], "提交工单：待受理 · 邮箱未配置走演示提示",
              js.get("email_note"))
        tid = js["ticket"]["id"]
        st, js, _ = cl.get("/api/ticket?id=" + tid, token=tok_tk)
        check(st == 200 and len(js["messages"]) == 1 and js["messages"][0]["sender"] == "user"
              and "请核对" in js["messages"][0]["body"], "工单详情含首条正文")
        st, js, _ = cl.post("/api/ticket/reply", {"id": tid, "content": "补充：订单号 ORD0002"}, token=tok_tk)
        check(st == 200 and js["status"] == "处理中" and js["email_sent"] is False, "回复工单 → 处理中 + 邮件通知(演示)")
        st, js, _ = cl.get("/api/ticket?id=" + tid, token=tok_tk)
        check(len(js["messages"]) == 2 and js["messages"][1]["body"].startswith("补充"), "线程累计 2 条")
        st, js, _ = cl.get("/api/tickets", token=tok_tk)
        t0 = js["tickets"][0]
        check(t0["status"] == "处理中" and t0["msg_count"] == 2 and t0["category"] == "配额、计费与退款"
              and t0["snippet"].startswith("请核对"), "工单列表带分类/条数/摘要/状态", t0)
        st, js, _ = cl.post("/api/ticket/reply", {"id": tid, "content": "  "}, token=tok_tk)
        check(st == 400 and js["error"]["code"] == "EMPTY_REPLY", "空回复 → 400")
        # 越权
        st, js, _ = cl.get("/api/ticket?id=" + tid, token=tok_r1)
        check(st == 404, "他人看工单详情 → 404")
        st, js, _ = cl.post("/api/ticket/reply", {"id": tid, "content": "x"}, token=tok_r1)
        check(st == 404, "他人回复工单 → 404")
        st, js, _ = cl.post("/api/ticket/close", {"id": tid}, token=tok_r1)
        check(st == 404, "他人结案 → 404")
        st, js, _ = cl.post("/api/ticket/close", {"id": tid}, token=tok_tk)
        check(st == 200 and js["status"] == "已结案", "一键结案")
        st, js, _ = cl.post("/api/ticket/reply", {"id": tid, "content": "还没解决"}, token=tok_tk)
        check(st == 400 and js["error"]["code"] == "TICKET_CLOSED", "结案后回复 → 400 TICKET_CLOSED")
        st, js, _ = cl.post("/api/ticket/close", {"id": tid}, token=tok_tk)
        check(st == 400 and js["error"]["code"] == "TICKET_CLOSED", "重复结案 → 400 TICKET_CLOSED")
        st, js, _ = cl.get("/api/ticket?id=" + tid, token=tok_tk)
        check(js["ticket"]["status"] == "已结案" and js["ticket"]["closed_at"] and js["messages"][-1]["sender"] == "system",
              "结案留痕：closed_at + 系统消息")
        # 旧接口兼容：只传 title
        st, js, _ = cl.post("/api/ticket", {"title": "老接口工单"}, token=tok_tk)
        check(st == 200 and js["ticket"]["category"] == "其他" and js["ticket"]["status"] == "待受理", "旧调用（仅 title）兼容")
        st, js, _ = cl.get("/api/ticket?id=" + js["ticket"]["id"], token=tok_tk)
        check(len(js["messages"]) == 1 and js["messages"][0]["body"] == "老接口工单", "仅 title 时正文回落为标题")

        # ============================================================
        print("== 6. 备份覆盖新表 / 重置联动 ==")
        st, js, _ = cl.get("/api/backup/export", headers={"X-Backup-Token": "test-backup-token"})
        tabs = js.get("tables", {})
        need = ["sub_invites", "ticket_messages", "commissions", "payouts", "redeem_codes", "redeem_logs", "checkins"]
        check(st == 200 and all(t in tabs for t in need), "备份导出含全部 P2 新表", [t for t in need if t not in tabs])
        check(len(tabs.get("commissions", [])) == 4 and len(tabs.get("checkins", [])) >= 1 and len(tabs.get("redeem_logs", [])) >= 4,
              "备份内佣金/签到/兑换流水行数正常",
              (len(tabs.get("commissions", [])), len(tabs.get("checkins", [])), len(tabs.get("redeem_logs", []))))

        st, js, _ = cl.post("/api/reset", {}, token=tok_m)
        st, js, _ = cl.get("/api/overview", token=tok_m)
        check(st == 200 and js["total_calls"] == 0 and js["active_keys"] == 0 and js["is_sub"],
              "子账户重置只清自己 Key/用量")
        st, js, _ = cl.get("/api/sub", token=tok_o)
        check(len(js["members"]) == 3 and len(js["invites"]) >= 2, "重置前主账号有 3 个成员")
        st, js, _ = cl.post("/api/reset", {}, token=tok_o)
        check(st == 200, "主账号重置我的数据")
        st, js, _ = cl.get("/api/sub", token=tok_o)
        check(js["members"] == [] and js["invites"] == [], "重置后名下成员与邀请清空")
        st, js, _ = cl.get("/api/overview", token=tok_o)
        check(abs(js["balance"] - 88.0) < 1e-6 and len(js["plans"]) == 1 and js["plans"][0]["kind"] == "voucher",
              "重置后主账号恢复 ¥88 + 体验券")
        # 被推荐人的主账号重置不影响推广人佣金
        st, js, _ = cl.get("/api/referral", token=tok_p)
        check(abs(js["stats"]["commission_balance"] - 25.75) < 1e-6, "重置买家不影响推广人佣金")
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        try:
            log.close()
        except Exception:
            pass
        T.shutil.rmtree(tmp, ignore_errors=True)

    print("\n================ 结果：P2 PASS %d / FAIL %d ================" % (T.PASS, T.FAIL))
    sys.exit(0 if T.FAIL == 0 else 1)


if __name__ == "__main__":
    main()
