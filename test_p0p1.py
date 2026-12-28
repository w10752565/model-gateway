# -*- coding: utf-8 -*-
"""
P0+P1 端到端自测：分组计费内核 + 控制台接口
====================================================================
不碰生产数据：把 server.py 拷到临时目录起独立实例（SQLite），跑完自动清理。
覆盖：注册送券、分组双价、Key 限制(分组/模型/IP/封顶/过期/停用)、
      分项计费(Cache read/write)、四层余额与扣费顺序(拆扣/每日额度/钱包优先)、
      充值订单/发票、日志(消费/错误/充值)、用量日图、改密码、旧库迁移、备份导出。

用法：python test_p0p1.py
"""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PASS = 0
FAIL = 0


def check(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL += 1
        print("  FAIL  %s  %s" % (name, extra))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Client:
    def __init__(self, base):
        self.base = base

    def req(self, method, path, body=None, token=None, key=None, headers=None):
        url = self.base + path
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        if key:
            h["Authorization"] = "Bearer " + key
        if headers:
            h.update(headers)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        r = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                try:
                    return resp.status, json.loads(raw), dict(resp.headers)
                except ValueError:
                    return resp.status, raw, dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                return e.code, json.loads(raw), dict(e.headers)
            except ValueError:
                return e.code, raw, dict(e.headers)

    def post(self, path, body=None, **kw):
        return self.req("POST", path, body if body is not None else {}, **kw)

    def get(self, path, **kw):
        return self.req("GET", path, **kw)


def db_rows(db, sql, params=()):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def db_exec(db, sql, params=()):
    con = sqlite3.connect(db)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def start_server(tmp, port):
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    shutil.copytree(os.path.join(ROOT, "web"), os.path.join(tmp, "web"))
    env = dict(os.environ)
    env["PORT"] = str(port)
    # P0-4：原型测试显式开启 mock 计费内核验证（本地金额，不碰真实上游/资金）
    env["ALLOW_MOCK_BILLING"] = "1"
    # P0-2：测试用独立凭据（生产无默认值；测试显式注入）
    env["ADMIN_TOKEN"] = "test-admin-token"
    env["BACKUP_TOKEN"] = "test-backup-token"
    # N6：测试进程内会注册多个账号，放宽账号类限流（限流本身由 test_p0_captcha.py 专项验证）
    env.update({"RL_REGISTER": "1000", "RL_LOGIN": "1000", "RL_FORGOT": "1000", "RL_RESET": "1000"})
    env.pop("DATABASE_URL", None)
    env.pop("RENDER", None)
    env.pop("IS_RENDER", None)
    log = open(os.path.join(tmp, "server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    cl = Client("http://127.0.0.1:%d" % port)
    for _ in range(80):
        try:
            st, js, _ = cl.get("/health")
            if st == 200 and js.get("ok"):
                return proc, cl, log
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.15)
    log.close()
    out = open(os.path.join(tmp, "server.log"), encoding="utf-8").read()
    raise RuntimeError("服务启动失败：\n" + out[-2000:])


def call_chat(cl, key, model, content="a" * 100, extra_headers=None, extra_body=None):
    body = {"model": model, "messages": [{"role": "user", "content": content}], "client": "test-cli"}
    if extra_body:
        body.update(extra_body)
    return cl.post("/v1/chat/completions", body, key=key, headers=extra_headers)


ADMIN_HEADERS = {"X-Admin-Token": "test-admin-token"}

def pay_order(cl, tok, product, amount=None, method="alipay"):
    """P0-1：充值→建待核订单→管理员核销到账（替代旧的即时到账演示）。"""
    body = {"product": product, "method": method}
    if amount is not None:
        body["amount"] = amount
    st, js, _ = cl.post("/api/topup", body, token=tok)
    if st != 200:
        return st, js
    return cl.post("/api/admin/order/verify", {"order_id": js["order"]["id"]}, headers=ADMIN_HEADERS)


def main():
    tmp = tempfile.mkdtemp(prefix="gw_test_")
    port = free_port()
    proc = None
    try:
        print("== 1. 旧库迁移（先造一个老 schema 的 SQLite） ==")
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        old_db = os.path.join(tmp, "data", "gateway.db")
        con = sqlite3.connect(old_db)
        con.executescript("""
            CREATE TABLE users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
                salt TEXT NOT NULL, balance REAL NOT NULL DEFAULT 0, created TEXT, status TEXT NOT NULL DEFAULT 'active');
            CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE api_keys (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, hash TEXT NOT NULL,
                tail TEXT NOT NULL, created TEXT, revoked INTEGER NOT NULL DEFAULT 0, quota REAL);
            CREATE TABLE usage (id TEXT PRIMARY KEY, ts REAL NOT NULL, user_id TEXT NOT NULL, key_tail TEXT,
                model TEXT, in_tok INTEGER, out_tok INTEGER, cost REAL, ok INTEGER);
            CREATE TABLE tickets (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT, status TEXT, created TEXT);
            CREATE TABLE reset_codes (email TEXT NOT NULL, code TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE sysmeta (k TEXT PRIMARY KEY, v TEXT);
            INSERT INTO sysmeta(k,v) VALUES('seq','3');
        """)
        con.commit()
        con.close()
        proc, cl, log = start_server(tmp, port)
        db = old_db
        cols = {r["name"] for r in db_rows(db, "PRAGMA table_info(api_keys)")}
        check({"group_id", "allow_models", "ip_allow", "spent", "expires", "enabled"} <= cols,
              "旧库 api_keys 自动补列")
        cols_u = {r["name"] for r in db_rows(db, "PRAGMA table_info(usage)")}
        check({"charged", "breakdown", "layers", "request_id"} <= cols_u, "旧库 usage 自动补列")
        groups = db_rows(db, "SELECT * FROM groups ORDER BY sort")
        models = db_rows(db, "SELECT * FROM models")
        check(len(groups) == 5 and len(models) == 16, "分组 5 个(含free) / 模型 16 个已种入(含1017/4.1/GLM-5.3-Flash)", (len(groups), len(models)))

        print("== 2. 注册 / 登录 / 目录 / 双价 ==")
        st, js, _ = cl.post("/api/auth/register", {"email": "a@test.com", "password": "pass123", "password2": "pass123"})
        check(st == 200 and js["user"]["balance"] == 88.0, "注册成功且钱包 ¥88")
        check("新人体验券" in js.get("notice", ""), "注册提示含体验券")
        tok_a = js["token"]
        uid_a = js["user"]["id"]
        st, js, _ = cl.get("/api/overview", token=tok_a)
        ov = js
        check(st == 200 and len(ov["models"]) == 16, "overview 返回 16 模型")
        check(next(g["pct"] for g in ov["groups"] if g["id"]=="standard") == 0.5, "标准分组 pct=0.5")
        ds = next(m for m in ov["models"] if m["id"] == "deepseek-chat")
        check(abs(ds["price_in"] - 1.0) < 1e-9 and abs(ds["price_out"] - 4.0) < 1e-9 and ds["list_in"] == 2.0,
              "deepseek-chat 标价 2/8 → 本站价 1/4")
        opus = next(m for m in ov["models"] if m["id"] == "claude-opus-4-5")
        check(abs(opus["price_in"] - 21.6) < 1e-9 and abs(opus["price_out"] - 108.0) < 1e-9,
              "claude-opus 标价 108/540 → 本站价 21.6/108")
        check(any(p["kind"] == "voucher" and abs(p["remaining"] - 8.0) < 1e-9 for p in ov["plans"]),
              "注册送 ¥8 体验券")
        # 公开 overview（落地页）
        st, js, _ = cl.get("/api/overview")
        check(st == 200 and len(js.get("models", [])) == 16, "未登录 overview 返回公开价目（落地页可用）")
        # 未登录受保护接口仍 401
        st, js, _ = cl.get("/api/keys")
        check(st == 401, "未登录 /api/keys → 401")

        print("== 3. 创建 Key（默认标准分组） ==")
        st, js, _ = cl.post("/api/key/create", {"name": "k-default"}, token=tok_a)
        k_a = js["key"]
        kid_a = js["id"]
        check(st == 200 and k_a.startswith("sk-gw-"), "创建 Key 成功，完整 key 只回一次")
        st, js, _ = cl.get("/api/keys", token=tok_a)
        krow = next(k for k in js["keys"] if k["id"] == kid_a)
        check(krow["group_id"] == "standard" and krow["status"] == "active", "Key 默认标准分组·生效")
        st, js, _ = cl.get("/v1/models", key=k_a)
        check(st == 200 and sorted(m["id"] for m in js["data"]) == sorted(
            ["deepseek-chat", "glm-4-plus", "qwen-plus", "moonshot-v1-8k",
             "deepseek-v4.1-flash-1017", "deepseek-v4.1-flash",
             "GLM-5.3-Flash", "glm-5.3-flash"]), "标准 Key 的 /v1/models 列标准分组 8 个(含1017/GLM-5.3-Flash)")

        print("== 4. 分项计费（单轮写缓存 × 分组折扣） ==")
        content = "a" * 100
        st, js, hdr = call_chat(cl, k_a, "deepseek-chat", content)
        check(st == 200 and "X-Request-Id" in hdr, "调用成功且带 X-Request-Id")
        bill = js["_billing"]
        # 期望：in_tok = 100//2+8 = 58; cache_write = 5; out_tok 由 mock 回复长度决定
        in_tok, out_tok = js["usage"]["prompt_tokens"], js["usage"]["completion_tokens"]
        cache_read = js["usage"]["prompt_tokens_details"]["cached_tokens"]
        check(in_tok == 58 and cache_read == 0, "单轮 in_tok=58, cache_read=0", (in_tok, cache_read))
        items = {b["item"]: b for b in bill["breakdown"]}
        exp_input = round((in_tok - 0) * 2.0 / 1e6, 8)
        exp_cw = round((in_tok // 10) * 2.5 / 1e6, 8)
        exp_out = round(out_tok * 8.0 / 1e6, 8)
        check(abs(items["Input"]["amount"] - exp_input) < 1e-9, "Input 分项 = fresh_tokens×2.0/1M")
        check(items["Cache write"]["tokens"] == in_tok // 10 and abs(items["Cache write"]["amount"] - exp_cw) < 1e-9,
              "Cache write 分项 = 10%×2.5/1M")
        check(abs(items["Output"]["amount"] - exp_out) < 1e-9, "Output 分项 = out_tok×8.0/1M")
        list_cost = round(sum(b["amount"] for b in bill["breakdown"]), 8)
        check(abs(bill["list_cost"] - list_cost) < 1e-8, "list_cost = 各分项之和")
        check(abs(bill["charged"] - round(list_cost * 0.5, 8)) < 1e-8, "charged = list_cost × 50%")
        check(bill["layers"][0]["layer"] == "voucher", "第一层扣款：体验券优先", bill["layers"])
        check(abs(sum(l["amount"] for l in bill["layers"]) - bill["charged"]) < 1e-8, "layers 合计 = charged")
        st, js2, _ = cl.get("/api/overview", token=tok_a)
        check(abs(js2["balance"] - 88.0) < 1e-9, "体验券足够时钱包不动（仍 88）")
        check(abs(js2["savings"] - (js2["list_cost"] - js2["total_cost"])) < 1e-8 and js2["savings"] > 0,
              "省钱卡 = 标价合计 − 实扣")

        print("== 5. 多轮命中缓存读 ==")
        msgs = [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "b" * 80}]
        st, js, _ = cl.post("/v1/chat/completions", {"model": "deepseek-chat", "messages": msgs}, key=k_a)
        check(st == 200, "多轮调用成功")
        cin = js["usage"]["prompt_tokens"]
        cr = js["usage"]["prompt_tokens_details"]["cached_tokens"]
        check(cr == cin // 2, "多轮 cache_read = 50% in_tok", (cin, cr))
        items = {b["item"]: b for b in js["_billing"]["breakdown"]}
        check(items["Input"]["tokens"] == cin - cr and items["Cache read"]["tokens"] == cr,
              "Input 只算未命中部分，Cache read 单列")
        check(abs(items["Cache read"]["amount"] - round(cr * 0.2 / 1e6, 8)) < 1e-9, "Cache read 单价 = 标价×10% (0.2)")

        print("== 6. Key 限制：分组 / 模型范围 / IP / 封顶 / 过期 / 停用 ==")
        # 分组
        st, js, _ = cl.post("/api/key/create", {"name": "k-claude", "group_id": "claude"}, token=tok_a)
        k_claude = js["key"]
        kid_claude = js["id"]
        st, js, _ = call_chat(cl, k_claude, "deepseek-chat")
        check(st == 404 and js["error"]["code"] == "model_not_found", "Claude 分组 Key 调标准模型 → 404 model_not_found")
        st, pl0, _ = cl.get("/api/plans", token=tok_a)
        v0 = next(p for p in pl0["plans"] if p["kind"] == "voucher")["remaining"]
        st, js, _ = call_chat(cl, k_claude, "claude-sonnet-4-5", "hello")
        check(st == 200 and js["_billing"]["discount_pct"] == 0.2, "Claude Key 调 claude-sonnet-4-5 按 20% 计费")
        # 体验券限标准分组：用 claude key 时不应先扣券（券 remaining 应保持不变）
        st, js, _ = cl.get("/api/plans", token=tok_a)
        v = next(p for p in js["plans"] if p["kind"] == "voucher")
        check(abs(v["remaining"] - v0) < 1e-9, "体验券限标准分组：Claude 调用不动券", (v0, v["remaining"]))
        # 模型范围
        st, js, _ = cl.post("/api/key/create", {"name": "k-only-ds", "allow_models": ["deepseek-chat"]}, token=tok_a)
        k_ds = js["key"]
        kid_ds = js["id"]
        st, js, _ = call_chat(cl, k_ds, "glm-4-plus", "x")
        check(st == 403 and js["error"]["code"] == "model_not_allowed_for_key", "模型范围外 → 403 model_not_allowed_for_key")
        st, js, _ = call_chat(cl, k_ds, "deepseek-chat", "x")
        check(st == 200, "范围内模型 → 200")
        st, js, _ = cl.get("/v1/models", key=k_ds)
        check([m["id"] for m in js["data"]] == ["deepseek-chat"], "/v1/models 已按 Key 模型范围过滤")
        # IP 白名单
        st, js, _ = cl.post("/api/key/create", {"name": "k-ip", "ip_allow": "10.0.0.0/8\n192.168.1.5"}, token=tok_a)
        k_ip = js["key"]
        st, js, _ = call_chat(cl, k_ip, "deepseek-chat", "x", extra_headers={"X-Forwarded-For": "8.8.8.8"})
        check(st == 403 and js["error"]["code"] == "ip_not_allowed", "非白名单 IP → 403 ip_not_allowed")
        st, js, _ = call_chat(cl, k_ip, "deepseek-chat", "x", extra_headers={"X-Forwarded-For": "10.9.8.7"})
        check(st == 200, "CIDR 命中 10.9.8.7 → 200")
        st, js, _ = call_chat(cl, k_ip, "deepseek-chat", "x", extra_headers={"X-Forwarded-For": "192.168.1.5"})
        check(st == 200, "精确 IP 命中 → 200")
        # 过期
        st, js, _ = cl.post("/api/key/create", {"name": "k-exp", "expires": "2020-01-01T00:00:00"}, token=tok_a)
        k_exp = js["key"]
        st, js, _ = call_chat(cl, k_exp, "deepseek-chat", "x")
        check(st == 403 and js["error"]["code"] == "api_key_expired", "过期 Key → 403 api_key_expired")
        # 停用 / 启用
        st, js, _ = call_chat(cl, k_ds, "deepseek-chat", "x")
        cl.post("/api/key/toggle", {"id": kid_ds, "enabled": 0}, token=tok_a)
        st, js, _ = call_chat(cl, k_ds, "deepseek-chat", "x")
        check(st == 403 and js["error"]["code"] == "api_key_disabled", "停用 Key → 403 api_key_disabled")
        cl.post("/api/key/toggle", {"id": kid_ds, "enabled": 1}, token=tok_a)
        st, js, _ = call_chat(cl, k_ds, "deepseek-chat", "x")
        check(st == 200, "重新启用 → 200")
        # 吊销
        st, js, _ = cl.post("/api/key/create", {"name": "k-rev"}, token=tok_a)
        k_rev = js["key"]; kid_rev = js["id"]
        cl.post("/api/key/revoke", {"id": kid_rev}, token=tok_a)
        st, js, _ = call_chat(cl, k_rev, "deepseek-chat", "x")
        check(st == 403 and js["error"]["code"] == "api_key_disabled", "吊销 Key → 403 api_key_disabled")
        # 无效 Key
        st, js, _ = call_chat(cl, "sk-gw-notexist", "deepseek-chat", "x")
        check(st == 401 and js["error"]["code"] == "invalid_api_key", "无效 Key → 401 invalid_api_key")
        # 封顶
        st, js, _ = cl.post("/api/key/create", {"name": "k-cap", "quota": 0.000001}, token=tok_a)
        k_cap = js["key"]
        st, js, _ = call_chat(cl, k_cap, "deepseek-chat", "x")
        check(st == 402 and js["error"]["code"] == "api_key_quota_exhausted",
              "P0-3 预留：封顶小于最大费用 → 首次即 402，零上游调用", (st, js.get("error")))
        # 额度充足的 Key 正常放行
        st, js, _ = cl.post("/api/key/create", {"name": "k-cap2", "quota": 1.0}, token=tok_a)
        k_cap2 = js["key"]
        st, js, _ = call_chat(cl, k_cap2, "deepseek-chat", "x")
        check(st == 200, "封顶充足 Key 放行")
        # 限流 20/min（用新建 key 快速打 21 次，成功调用会扣券余额——用小额 prompt）
        st, js, _ = cl.post("/api/key/create", {"name": "k-rl"}, token=tok_a)
        k_rl = js["key"]
        codes = []
        for _ in range(21):
            s2, _, _ = call_chat(cl, k_rl, "deepseek-chat", "x")
            codes.append(s2)
        check(codes[:20] == [200] * 20 and codes[20] == 429, "同 Key 60 秒 20 次后第 21 次 429",
              "codes=%s" % codes)

        print("== 7. 四层余额扣费顺序（月卡日额度 / 7天卡 / 钱包拆扣） ==")
        st, js, _ = cl.post("/api/auth/register", {"email": "b@test.com", "password": "pass123", "password2": "pass123"})
        tok_b = js["token"]; uid_b = js["user"]["id"]
        st, js, _ = cl.post("/api/key/create", {"name": "kb"}, token=tok_b)
        k_b = js["key"]
        st, js, _ = pay_order(cl, tok_b, "monthly_basic")
        check(st == 200 and js.get("already_verified") is not None, "买月卡·标准 ¥99 → 核销到账")
        st, js, _ = pay_order(cl, tok_b, "weekly", method="wechat")
        check(st == 200, "买7天卡 ¥39 → 核销到账")
        # 准备：体验券清零，月卡/7天卡各留 0.0001（月卡当日额度够），钱包 88
        db_exec(db, "UPDATE plans SET remaining=0 WHERE user_id=? AND kind='voucher'", (uid_b,))
        db_exec(db, "UPDATE plans SET remaining=0.0001, daily_used=0 WHERE user_id=? AND kind='monthly'", (uid_b,))
        db_exec(db, "UPDATE plans SET remaining=0.0001 WHERE user_id=? AND kind='weekly'", (uid_b,))
        # N2 硬边界：输入 token 上限 32000（按 2 字符/token 估算），60000 字符≈30000 token 合法
        st, js, _ = call_chat(cl, k_b, "deepseek-chat", "a" * 60000)
        check(st == 200, "大额调用跨多层扣款成功", (st, js.get("error")))
        bill = js["_billing"]; L = bill["layers"]
        check([x["layer"] for x in L] == ["monthly", "weekly", "wallet"], "拆扣顺序：月卡 → 7天卡 → 钱包", [x["layer"] for x in L])
        check(abs(L[0]["amount"] - 0.0001) < 1e-9 and abs(L[1]["amount"] - 0.0001) < 1e-9,
              "月卡/7天卡残余各扣 0.0001")
        check(abs(sum(x["amount"] for x in L) - bill["charged"]) < 1e-7, "拆扣合计 = charged")
        st, js, _ = cl.get("/api/overview", token=tok_b)
        check(abs(js["balance"] - (88.0 - L[2]["amount"])) < 1e-6, "钱包只扣剩余部分", (js["balance"], L[2]["amount"]))
        pl = {p["kind"]: p for p in js["plans"]}
        check(pl["monthly"]["remaining"] < 1e-8 and pl["weekly"]["remaining"] < 1e-8, "月卡/7天卡余额归零")
        # 月卡每日额度限制：日额度 5，已用 4.9999 → 只能再扣 0.0001
        st, js, _ = cl.post("/api/auth/register", {"email": "c@test.com", "password": "pass123", "password2": "pass123"})
        tok_c = js["token"]; uid_c = js["user"]["id"]
        st, js, _ = cl.post("/api/key/create", {"name": "kc"}, token=tok_c)
        k_c = js["key"]
        pay_order(cl, tok_c, "monthly_basic")
        db_exec(db, "UPDATE plans SET remaining=0 WHERE user_id=? AND kind='voucher'", (uid_c,))
        from datetime import datetime, timedelta, timezone
        today_cst = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        db_exec(db, "UPDATE plans SET daily_used=4.9999, daily_date=? WHERE user_id=? AND kind='monthly'",
                (today_cst, uid_c))
        st, js, _ = call_chat(cl, k_c, "deepseek-chat", "a" * 60000)
        bill = js["_billing"]; L = bill["layers"]
        check(st == 200 and L[0]["layer"] == "monthly" and abs(L[0]["amount"] - 0.0001) < 1e-9,
              "月卡只按当日剩余额度 0.0001 扣", L)
        check(len(L) >= 2 and L[1]["layer"] == "wallet", "超出日额度部分转扣钱包")
        mrow = db_rows(db, "SELECT * FROM plans WHERE user_id=? AND kind='monthly'", (uid_c,))[0]
        check(abs(mrow["daily_used"] - 5.0) < 1e-6, "月卡 daily_used 累加到日额度上限 5.0", mrow["daily_used"])
        # 钱包优先
        st, js, _ = cl.post("/api/auth/register", {"email": "d@test.com", "password": "pass123", "password2": "pass123"})
        tok_d = js["token"]; uid_d = js["user"]["id"]
        st, js, _ = cl.post("/api/key/create", {"name": "kd"}, token=tok_d)
        k_d = js["key"]
        pay_order(cl, tok_d, "weekly")
        db_exec(db, "UPDATE plans SET remaining=0 WHERE user_id=? AND kind='voucher'", (uid_d,))
        st, js, _ = cl.post("/api/settings", {"deduct_order": "wallet_first"}, token=tok_d)
        check(st == 200 and js["deduct_order"] == "wallet_first", "切换为钱包优先")
        st, js, _ = call_chat(cl, k_d, "deepseek-chat", "hello")
        L = js["_billing"]["layers"]
        check(L[0]["layer"] == "wallet", "钱包优先时先扣钱包", L)
        st, js, _ = cl.get("/api/overview", token=tok_d)
        check(js["deduct_order"] == "wallet_first" and js["plans"][0]["remaining"] == 60.0,
              "钱包优先：7天卡未动（仍 60）")
        # 余额不足 → 402
        db_exec(db, "UPDATE users SET balance=0 WHERE id=?", (uid_d,))
        db_exec(db, "DELETE FROM plans WHERE user_id=?", (uid_d,))
        st, js, _ = call_chat(cl, k_d, "deepseek-chat", "a" * 5000)
        check(st == 402 and js["error"]["code"] == "insufficient_user_quota", "余额不足 → 402 insufficient_user_quota")

        print("== 8. 充值 / 订单 / 发票 ==")
        _, me0, _ = cl.get("/api/auth/me", token=tok_a)
        bal0 = me0["user"]["balance"]
        st, js, _ = cl.post("/api/topup", {"product": "wallet", "amount": 100, "method": "alipay"}, token=tok_a)
        check(st == 200 and js["order"]["credit"] == 100.0 and js["status"] == "pending", "钱包充值 ¥100 → 待核订单（未入账）")
        oid = js["order"]["id"]
        st, me_mid, _ = cl.get("/api/auth/me", token=tok_a)
        check(abs(me_mid["user"]["balance"] - bal0) < 1e-6, "待核订单零余额变化", (bal0, me_mid["user"]["balance"]))
        st, inv_pending, _ = cl.post("/api/invoice", {"order_id": oid, "title": "待核测试"}, token=tok_a)
        check(st == 409 and inv_pending["error"]["code"] == "ORDER_NOT_PAID", "待核订单不能开票 → 409")
        # 管理员核销后才入账
        st, vr, _ = cl.post("/api/admin/order/verify", {"order_id": oid}, headers=ADMIN_HEADERS)
        check(st == 200 and vr.get("already_verified") is False, "管理员核销待核订单成功")
        st, js, _ = cl.get("/api/auth/me", token=tok_a)
        check(abs(js["user"]["balance"] - (bal0 + 100.0)) < 1e-6, "核销后钱包 = 原余额 + 100", (bal0, js["user"]["balance"]))
        # 幂等：重复核销不重复入账
        cl.post("/api/admin/order/verify", {"order_id": oid}, headers=ADMIN_HEADERS)
        st, js, _ = cl.get("/api/auth/me", token=tok_a)
        check(abs(js["user"]["balance"] - (bal0 + 100.0)) < 1e-6, "重复核销不重复入账（幂等）")
        st, js, _ = cl.post("/api/topup", {"product": "wallet", "amount": 0}, token=tok_a)
        check(st == 400, "充值金额 0 → 400")
        st, js, _ = cl.post("/api/topup", {"product": "nope"}, token=tok_a)
        check(st == 400, "未知商品 → 400")
        st, js, _ = cl.get("/api/orders", token=tok_a)
        check(st == 200 and any(o["id"] == oid for o in js["orders"]), "订单列表含新订单")
        st, js, _ = cl.post("/api/invoice", {"order_id": oid, "title": "测试公司", "tax_no": "91110000TEST", "email": "a@test.com"}, token=tok_a)
        check(st == 200 and js["invoice"]["doc_no"].startswith("FP") and js["invoice"]["amount"] == 100.0,
              "开票成功并生成票据号")
        st, js, _ = cl.post("/api/invoice", {"order_id": oid, "title": "再来一次"}, token=tok_a)
        check(st == 400 and js["error"]["code"] == "ALREADY_INVOICED", "同一订单重复开票 → 400")
        st, js, _ = cl.post("/api/invoice", {"order_id": "ORD9999", "title": "x"}, token=tok_a)
        check(st == 404, "不存在的订单开票 → 404")
        st, js, _ = cl.get("/api/invoices", token=tok_a)
        check(len(js["invoices"]) == 1 and js["invoices"][0]["order_ids"] == [oid], "发票列表正确")
        # 旧接口兼容
        st, js, _ = cl.post("/api/recharge", {"amount": 10}, token=tok_a)
        check(st == 200 and "balance" in js, "旧 /api/recharge 兼容可用")

        print("== 9. 日志 / 用量日图 ==")
        st, js, _ = cl.get("/api/logs?type=consume", token=tok_a)
        check(st == 200 and len(js["logs"]) > 0 and all(x["type"] == "consume" for x in js["logs"]),
              "日志·消费 只含成功调用")
        one = js["logs"][0]
        check(one["breakdown"] and one["layers"] and one["request_id"], "日志条目带分项明细/扣款来源/RequestID")
        check(abs(sum(b["amount"] for b in one["breakdown"]) - one["list_cost"]) < 1e-8, "日志内明细合计 = list_cost")
        st, js, _ = cl.get("/api/logs?type=error", token=tok_a)
        codes = [x["err"] for x in js["logs"]]
        check(st == 200 and any("model_not_found" in c for c in codes) and any("ip_not_allowed" in c for c in codes),
              "日志·错误 记录各类 Key 限制错误")
        st, js, _ = cl.get("/api/logs?type=topup", token=tok_a)
        check(st == 200 and len(js["logs"]) >= 2 and all(x["type"] == "topup" for x in js["logs"]), "日志·充值 只含充值")
        st, js, _ = cl.get("/api/usage/daily?days=7", token=tok_a)
        check(st == 200 and len(js["days"]) == 7 and js["days"][-1]["total"] > 0, "日用量图 7 天且今日有消费")
        check(len(js["keys"]) >= 1 and js["days"][-1]["by_key"], "日用量图按 Key 分段")
        check(js["rpm"] >= 1, "RPM 统计到最近 1 分钟调用")
        st, js, _ = cl.get("/api/usage?days=30", token=tok_a)
        check(st == 200 and len(js["usage"]) > 0 and isinstance(js["usage"][0]["breakdown"], list), "usage 列表带解析后的明细")

        print("== 10. 账户设置：改密码 ==")
        st, js, _ = cl.post("/api/password", {"old": "wrong", "new": "newpass1", "new2": "newpass1"}, token=tok_a)
        check(st == 400 and js["error"]["code"] == "BAD_OLD_PASSWORD", "原密码错误 → 400")
        st, js, _ = cl.post("/api/password", {"old": "pass123", "new": "newpass1", "new2": "newpass1"}, token=tok_a)
        check(st == 200, "改密码成功")
        st, js, _ = cl.post("/api/auth/login", {"email": "a@test.com", "password": "pass123"})
        check(st == 401, "旧密码登录失败")
        st, js, _ = cl.post("/api/auth/login", {"email": "a@test.com", "password": "newpass1"})
        check(st == 200 and js["ok"], "新密码登录成功")

        print("== 11. 备份导出覆盖新表 / 页面可访问 ==")
        st, js, _ = cl.get("/api/backup/export", headers={"X-Backup-Token": "test-backup-token"})
        tabs = js.get("tables", {})
        check(st == 200 and all(t in tabs for t in ["groups", "models", "plans", "orders", "invoices", "api_keys"]),
              "备份导出含全部新表")
        check(len(tabs["models"]) == 16 and len(tabs["orders"]) >= 3, "备份内模型/订单行数正常")
        st, body, _ = cl.get("/console")
        check(st == 200 and "用量日志" in body and "充值 / 账单" in body, "控制台页面可访问且含新模块")
        st, body, _ = cl.get("/")
        check(st == 200 and "API" in body, "落地页可访问")

        print("== 12. 重置我的数据 ==")
        cl.post("/api/reset", {}, token=tok_b)
        st, js, _ = cl.get("/api/overview", token=tok_b)
        check(len(js["plans"]) == 1 and js["plans"][0]["kind"] == "voucher" and abs(js["balance"] - 88.0) < 1e-6,
              "重置后恢复 ¥88 + 体验券，卡/订单清空")
    finally:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        if "log" in dir() or True:
            try:
                log.close()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n================ 结果：PASS %d / FAIL %d ================" % (PASS, FAIL))
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
