# -*- coding: utf-8 -*-
"""
AI 模型聚合网关 · 带用户体系的原型（SQLite 本地 / Postgres 云端双模式）
====================================================================
逻辑按《产品手册 v1.2》口径实现：注册登录、一个 Key 换 Base URL、按量计费、
限流、Key 只显尾号、数据按用户隔离。上游模型仍为【本地模拟】，不连真模型。

数据库模式（由环境变量 DATABASE_URL 决定）：
  - 有 DATABASE_URL  → PostgreSQL（Neon 等），真·持久，重启不丢
  - 无               → 本地 SQLite 文件 data/gateway.db，方便本地自测

两套凭证（互不混淆）：
  - 登录 token（sess- 开头）→ 进控制台 /api/*，存浏览器 localStorage
  - API Key（sk- 开头）     → 给 SDK 调 /v1/*，关联到某用户，扣该用户余额

启动：python server.py         本地  http://127.0.0.1:8765/
      RENDER=1 PORT=10000     云端  绑定 0.0.0.0
"""
import json
import os
import time
import uuid
import hashlib
import threading
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
try:
    import mailer
except Exception:
    mailer = None

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
WEB_DIR = os.path.join(BASE, "web")
if not os.path.isdir(WEB_DIR):          # GitHub 网页上传会把文件平铺到根目录
    WEB_DIR = BASE
DB_FILE = os.path.join(DATA_DIR, "gateway.db")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
LOCK = threading.RLock()
PBKDF2_ROUNDS = 100000
SIGNUP_BONUS = 88.00                     # 注册体验金（对应手册 D3）

# ---------------------------------------------------------------- Postgres 驱动（可选）
_psycopg = None
try:
    if DATABASE_URL:
        import psycopg as _psycopg_mod
        from psycopg.rows import dict_row as _dict_row
        _psycopg = _psycopg_mod
except Exception:
    _psycopg = None

# ---------------------------------------------------------------- 模拟模型目录
MODELS = [
    {"id": "deepseek-chat",  "name": "DeepSeek V3",   "vendor": "深度求索",
     "official_in": 2.0,  "official_out": 8.0,  "price_in": 1.0,  "price_out": 4.0},
    {"id": "glm-4-plus",     "name": "GLM-4-Plus",    "vendor": "智谱 AI",
     "official_in": 5.0,  "official_out": 5.0,  "price_in": 2.5,  "price_out": 2.5},
    {"id": "moonshot-v1-8k", "name": "Kimi 8K",       "vendor": "月之暗面",
     "official_in": 12.0, "official_out": 12.0, "price_in": 6.0,  "price_out": 6.0},
    {"id": "qwen-plus",      "name": "通义千问 Plus", "vendor": "阿里云",
     "official_in": 4.0,  "official_out": 12.0, "price_in": 1.6,  "price_out": 4.8},
]

# ---------------------------------------------------------------- 存储层（双模式）
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
         id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL,
         pw_hash TEXT NOT NULL, salt TEXT NOT NULL,
         balance REAL NOT NULL DEFAULT 0, created TEXT, status TEXT NOT NULL DEFAULT 'active')""",
    """CREATE TABLE IF NOT EXISTS sessions (
         token TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS api_keys (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT,
         hash TEXT NOT NULL, tail TEXT NOT NULL, created TEXT,
         revoked INTEGER NOT NULL DEFAULT 0, quota REAL)""",
    """CREATE TABLE IF NOT EXISTS usage (
         id TEXT PRIMARY KEY, ts REAL NOT NULL, user_id TEXT NOT NULL,
         key_tail TEXT, model TEXT, in_tok INTEGER, out_tok INTEGER,
         cost REAL, ok INTEGER)""",
    """CREATE TABLE IF NOT EXISTS tickets (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT,
         status TEXT, created TEXT)""",
    """CREATE TABLE IF NOT EXISTS reset_codes (
         email TEXT NOT NULL, code TEXT NOT NULL, expires REAL NOT NULL,
         used INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS sysmeta (k TEXT PRIMARY KEY, v TEXT)""",
]

class Store:
    def __init__(self):
        self.pg = bool(DATABASE_URL and _psycopg)
        if self.pg:
            self.conn = _psycopg.connect(DATABASE_URL, autocommit=True,
                                         row_factory=_dict_row)
            self.mode = "postgres"
        else:
            os.makedirs(DATA_DIR, exist_ok=True)
            self.conn = sqlite3.connect(DB_FILE, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.mode = "sqlite"
        with LOCK:
            for stmt in SCHEMA:
                self.execute(stmt)
            self.execute("INSERT OR IGNORE INTO sysmeta(k,v) VALUES('seq','0')")

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        if not self.pg:
            self.conn.commit()
        return cur

    def query(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return [dict(r) for r in cur.fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def next_seq(self):
        with LOCK:
            row = self.one("SELECT v FROM sysmeta WHERE k='seq'")
            n = int(row["v"]) + 1 if row else 1
            self.execute("UPDATE sysmeta SET v=? WHERE k='seq'", (str(n),))
            return n

DB = Store()

# ---------------------------------------------------------------- 密码 / 凭证
def hash_pw(pw, salt=None):
    salt = salt or uuid.uuid4().hex
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ROUNDS).hex()
    return salt, h

def verify_pw(pw, salt, h):
    calc = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ROUNDS).hex()
    return calc == h

def gen_api_key():
    raw = "sk-gw-" + uuid.uuid4().hex[:24]
    return raw, hashlib.sha256(raw.encode()).hexdigest()

def auth_user(h):
    """从 Authorization: Bearer sess-xxx 解析登录用户；失败返回 None。"""
    token = bearer(h)
    if not token.startswith("sess-"):
        return None
    with LOCK:
        row = DB.one("""SELECT u.id, u.email, u.balance, u.status
                        FROM sessions s JOIN users u ON u.id=s.user_id
                        WHERE s.token=?""", (token,))
    return row if row and row["status"] == "active" else None

def find_key(raw):
    """用 API Key 找所属用户（返回 key row 含 user_id）。"""
    if not raw.startswith("sk-"):
        return None
    h = hashlib.sha256(raw.encode()).hexdigest()
    with LOCK:
        row = DB.one("SELECT * FROM api_keys WHERE hash=? AND revoked=0", (h,))
    if not row:
        return None
    u = DB.one("SELECT status FROM users WHERE id=?", (row["user_id"],))
    return row if u and u["status"] == "active" else None

def cost_of(model_id, in_tok, out_tok):
    m = next((x for x in MODELS if x["id"] == model_id), None)
    if not m:
        return 0.0
    return (in_tok * m["price_in"] + out_tok * m["price_out"]) / 1_000_000

# ---------------------------------------------------------------- HTTP 工具
def send(h, code, body, ctype="application/json; charset=utf-8"):
    if isinstance(body, (dict, list)):
        body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    elif isinstance(body, str):
        body = body.encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    h.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    h.end_headers()
    h.wfile.write(body)

def read_json(h):
    try:
        n = int(h.headers.get("Content-Length", 0))
        if not n:
            return {}
        return json.loads(h.rfile.read(n).decode("utf-8"))
    except Exception:
        return {}

def serve_file(h, name):
    path = os.path.join(WEB_DIR, name)
    if not os.path.exists(path):
        return send(h, 404, {"error": "not found"})
    ext = os.path.splitext(name)[1].lower()
    ct = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".js": "application/javascript; charset=utf-8"}.get(ext, "text/plain; charset=utf-8")
    with open(path, "rb") as f:
        send(h, 200, f.read(), ct)

def bearer(h):
    a = h.headers.get("Authorization", "")
    return a[7:].strip() if a.lower().startswith("bearer ") else ""

def mock_completion(model, messages):
    user_txt = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            user_txt = str(m.get("content", ""))
            break
    reply = ("【本地模拟响应·未连接真实模型】\n你刚说：%s\n"
             "这是一条由网关原型生成的演示回复，用于验证「一个 Key 换 Base URL」的完整调用链路。"
             % (user_txt[:80] or "(空)"))
    return reply, max(1, len(user_txt) // 2), max(1, len(reply) // 2)

# ---------------------------------------------------------------- 路由
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        send(self, 204, b"")

    def do_GET(self):
        p = urlparse(self.path)
        path, q = p.path, parse_qs(p.query)

        # 静态页面（不鉴权；控制台前端自己检查 token 后跳登录）
        if path in ("/", "/index.html"):
            return serve_file(self, "index.html")
        if path in ("/console", "/console.html"):
            return serve_file(self, "console.html")
        if path in ("/login", "/login.html"):
            return serve_file(self, "login.html")
        if path == "/app.js":
            return serve_file(self, "app.js")
        if path == "/health":
            return send(self, 200, {"ok": True, "mode": DB.mode,
                                    "auth": True, "ts": time.time()})

        # ---- 备份导出（密钥保护，供 backup_db.py 每天从线上拉数据）
        # 密钥可用环境变量 BACKUP_TOKEN 覆盖；默认值为原型内置钥匙
        if path == "/api/backup/export":
            expect = os.environ.get("BACKUP_TOKEN", "gw-backup-2026-claw")
            got = q.get("token", [""])[0]
            if got != expect:
                return send(self, 401, {"error": {"message": "备份密钥错误", "code": "BAD_TOKEN"}})
            with LOCK:
                tables = {}
                for t in ["users", "sessions", "api_keys", "usage", "tickets", "sysmeta", "reset_codes"]:
                    try:
                        tables[t] = DB.query("SELECT * FROM %s" % t)
                    except Exception:
                        tables[t] = []
                return send(self, 200, {"ok": True,
                    "meta": {"mode": DB.mode, "ts": time.time(),
                             "backup_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "source": "线上站点（API导出）"},
                    "tables": tables})

        # ---- OpenAI 兼容：模型列表（API Key 鉴权）
        if path == "/v1/models":
            key = find_key(bearer(self))
            if not key:
                return send(self, 401, {"error": {"message": "Invalid API Key",
                                                  "type": "invalid_request_error"}})
            return send(self, 200, {"object": "list",
                "data": [{"id": m["id"], "object": "model", "owned_by": m["vendor"]} for m in MODELS]})

        # 以下 /api/* 除注册登录外均需登录 token
        user = auth_user(self)
        if not user:
            return send(self, 401, {"error": {"message": "未登录或登录已过期", "code": "UNAUTHORIZED"}})
        uid = user["id"]

        if path == "/api/auth/me":
            return send(self, 200, {"user": {"id": uid, "email": user["email"],
                                             "balance": round(user["balance"], 4)}})

        if path == "/api/overview":
            with LOCK:
                rows = DB.query("SELECT cost, ok FROM usage WHERE user_id=?", (uid,))
                total = sum((r["cost"] or 0) for r in rows if r["ok"])
                nkeys = DB.one("SELECT COUNT(*) c FROM api_keys WHERE user_id=? AND revoked=0", (uid,))["c"]
                u = DB.one("SELECT balance FROM users WHERE id=?", (uid,))
                return send(self, 200, {
                    "balance": round(u["balance"], 4),
                    "total_calls": len(rows),
                    "ok_calls": sum(1 for r in rows if r["ok"]),
                    "total_cost": round(total, 4),
                    "active_keys": nkeys,
                    "pass": None,
                    "models": MODELS,
                })

        if path == "/api/keys":
            with LOCK:
                rows = DB.query("""SELECT id, name, tail, created, revoked, quota
                                   FROM api_keys WHERE user_id=? ORDER BY created DESC""", (uid,))
                return send(self, 200, {"keys": [dict(r) for r in rows]})

        if path == "/api/usage":
            with LOCK:
                rows = DB.query("""SELECT ts, key_tail, model, in_tok, out_tok, cost, ok
                                   FROM usage WHERE user_id=? ORDER BY ts DESC LIMIT 100""", (uid,))
                return send(self, 200, {"usage": [dict(r) for r in rows]})

        if path == "/api/tickets":
            with LOCK:
                rows = DB.query("""SELECT id, title, status, created FROM tickets
                                   WHERE user_id=? ORDER BY created DESC""", (uid,))
                return send(self, 200, {"tickets": [dict(r) for r in rows]})

        return send(self, 404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        body = read_json(self)

        # ---------------- 注册（无需登录）
        if path == "/api/auth/register":
            email = str(body.get("email", "")).strip().lower()
            pw = str(body.get("password", ""))
            pw2 = str(body.get("password2", ""))
            if "@" not in email or len(email) > 120:
                return send(self, 400, {"error": {"message": "邮箱格式不正确", "code": "BAD_EMAIL"}})
            if len(pw) < 6:
                return send(self, 400, {"error": {"message": "密码至少 6 位", "code": "BAD_PASSWORD"}})
            if pw != pw2:
                return send(self, 400, {"error": {"message": "两次输入的密码不一致", "code": "PASSWORD_MISMATCH"}})
            with LOCK:
                if DB.one("SELECT id FROM users WHERE email=?", (email,)):
                    return send(self, 409, {"error": {"message": "该邮箱已注册", "code": "DUPLICATE"}})
                uid = "u_" + uuid.uuid4().hex[:12]
                salt, ph = hash_pw(pw)
                DB.execute("""INSERT INTO users(id,email,pw_hash,salt,balance,created,status)
                              VALUES(?,?,?,?,?,?,'active')""",
                           (uid, email, ph, salt, SIGNUP_BONUS, time.strftime("%Y-%m-%d %H:%M")))
                token = "sess-" + uuid.uuid4().hex
                DB.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)",
                           (token, uid, time.time()))
                return send(self, 200, {"ok": True, "token": token,
                    "user": {"id": uid, "email": email, "balance": SIGNUP_BONUS},
                    "notice": "已赠送体验金 %.2f 元" % SIGNUP_BONUS})

        # ---------------- 登录（无需登录）
        if path == "/api/auth/login":
            email = str(body.get("email", "")).strip().lower()
            pw = str(body.get("password", ""))
            with LOCK:
                u = DB.one("SELECT * FROM users WHERE email=?", (email,))
                if not u or not verify_pw(pw, u["salt"], u["pw_hash"]):
                    return send(self, 401, {"error": {"message": "邮箱或密码错误", "code": "BAD_CREDENTIALS"}})
                if u["status"] != "active":
                    return send(self, 403, {"error": {"message": "账号已被冻结", "code": "FROZEN"}})
                token = "sess-" + uuid.uuid4().hex
                DB.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)",
                           (token, u["id"], time.time()))
                return send(self, 200, {"ok": True, "token": token,
                    "user": {"id": u["id"], "email": u["email"], "balance": round(u["balance"], 4)}})

        # ---------------- 找回密码·第1步：申请重置码（无需登录）
        if path == "/api/auth/forgot":
            email = str(body.get("email", "")).strip().lower()
            with LOCK:
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                if not u:
                    # 安全起见：邮箱不存在也不明说（防枚举），仍返回 ok
                    return send(self, 200, {"ok": True, "email_sent": True,
                        "notice": "若该邮箱已注册，重置码已发送到邮箱，请查收（15分钟内有效）"})
                code = "%06d" % (uuid.uuid4().int % 1000000)
                DB.execute("DELETE FROM reset_codes WHERE email=?", (email,))
                DB.execute("INSERT INTO reset_codes(email,code,expires,used) VALUES(?,?,?,0)",
                           (email, code, time.time() + 900))  # 15分钟有效
                # 发邮件；失败/未配置则降级为演示模式（把码返回前端显示）
                sent, msg = False, "邮件模块未加载"
                if mailer:
                    sent, msg = mailer.send_code(email, code, "找回密码")
                if sent:
                    return send(self, 200, {"ok": True, "email_sent": True,
                        "notice": "重置验证码已发送到你的邮箱，请查收（15分钟内有效）"})
                # 降级：演示模式显示验证码
                return send(self, 200, {"ok": True, "email_sent": False,
                    "notice": "%s（演示模式直接显示）" % msg,
                    "demo_code": code})

        # ---------------- 找回密码·第2步：用重置码设新密码（无需登录）
        if path == "/api/auth/reset":
            email = str(body.get("email", "")).strip().lower()
            code = str(body.get("code", "")).strip()
            pw = str(body.get("password", ""))
            pw2 = str(body.get("password2", ""))
            if len(pw) < 6:
                return send(self, 400, {"error": {"message": "新密码至少 6 位", "code": "BAD_PASSWORD"}})
            if pw != pw2:
                return send(self, 400, {"error": {"message": "两次输入的密码不一致", "code": "PASSWORD_MISMATCH"}})
            with LOCK:
                row = DB.one("""SELECT code,expires,used FROM reset_codes
                                WHERE email=? ORDER BY expires DESC LIMIT 1""", (email,))
                if not row or row["used"] or row["expires"] < time.time() or row["code"] != code:
                    return send(self, 400, {"error": {"message": "重置码无效或已过期", "code": "BAD_CODE"}})
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                if not u:
                    return send(self, 400, {"error": {"message": "账号不存在", "code": "NO_USER"}})
                salt, ph = hash_pw(pw)
                DB.execute("UPDATE users SET pw_hash=?,salt=? WHERE id=?", (ph, salt, u["id"]))
                DB.execute("UPDATE reset_codes SET used=1 WHERE email=?", (email,))
                DB.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))  # 强制重新登录
                return send(self, 200, {"ok": True, "notice": "密码已重置，请用新密码登录"})

        # ---------------- 网关核心：聊天补全（API Key 鉴权）
        if path == "/v1/chat/completions":
            raw = bearer(self)
            with LOCK:
                key = find_key(raw)
                if not key:
                    return send(self, 401, {"error": {"message": "Invalid API Key",
                                                      "type": "invalid_request_error"}})
                model = body.get("model", MODELS[0]["id"])
                if not any(m["id"] == model for m in MODELS):
                    return send(self, 404, {"error": {"message": "Model not found: %s" % model,
                                                      "type": "invalid_request_error"}})
                now = time.time()
                recent = DB.query("""SELECT id FROM usage WHERE key_tail=? AND ts>?""",
                                  (key["tail"], now - 60))
                if len(recent) >= 20:
                    return send(self, 429, {"error": {"message": "Rate limit exceeded (20/min)",
                                                      "type": "rate_limit_error"}})
                u = DB.one("SELECT balance FROM users WHERE id=?", (key["user_id"],))
                reply, in_tok, out_tok = mock_completion(model, body.get("messages"))
                c = cost_of(model, in_tok, out_tok)
                if u["balance"] < c:
                    return send(self, 402, {"error": {"message": "Insufficient balance",
                                                      "type": "invalid_request_error"}})
                DB.execute("UPDATE users SET balance=? WHERE id=?",
                           (round(u["balance"] - c, 6), key["user_id"]))
                DB.execute("""INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok)
                              VALUES(?,?,?,?,?,?,?,?,1)""",
                           (uuid.uuid4().hex, now, key["user_id"], key["tail"],
                            model, in_tok, out_tok, round(c, 6)))
            return send(self, 200, {
                "id": "chatcmpl-" + uuid.uuid4().hex[:12], "object": "chat.completion",
                "created": int(now), "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                          "total_tokens": in_tok + out_tok},
                "_notice": "本地模拟响应·未连接真实模型 | 本次计费 %.6f 元" % c})

        # ---------------- 以下 /api/* 需登录 token
        user = auth_user(self)
        if not user:
            return send(self, 401, {"error": {"message": "未登录或登录已过期", "code": "UNAUTHORIZED"}})
        uid = user["id"]

        if path == "/api/auth/logout":
            token = bearer(self)
            with LOCK:
                DB.execute("DELETE FROM sessions WHERE token=?", (token,))
            return send(self, 200, {"ok": True})

        if path == "/api/key/create":
            with LOCK:
                raw, h = gen_api_key()
                name = (body.get("name") or "未命名 Key").strip()[:40]
                kid = "key_" + uuid.uuid4().hex[:8]
                DB.execute("""INSERT INTO api_keys(id,user_id,name,hash,tail,created,revoked)
                              VALUES(?,?,?,?,?,?,0)""",
                           (kid, uid, name, h, raw[-6:], time.strftime("%Y-%m-%d %H:%M")))
                return send(self, 200, {"key": raw, "tail": raw[-6:], "id": kid,
                    "notice": "完整 Key 仅显示这一次，请立即复制保存"})

        if path == "/api/key/revoke":
            with LOCK:
                DB.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND user_id=?",
                           (body.get("id"), uid))
            return send(self, 200, {"ok": True})

        if path == "/api/recharge":
            try:
                amt = float(body.get("amount", 0))
            except (TypeError, ValueError):
                return send(self, 400, {"error": "invalid amount"})
            if amt <= 0:
                return send(self, 400, {"error": "invalid amount"})
            with LOCK:
                u = DB.one("SELECT balance FROM users WHERE id=?", (uid,))
                nb = round(u["balance"] + amt, 2)
                DB.execute("UPDATE users SET balance=? WHERE id=?", (nb, uid))
                return send(self, 200, {"ok": True, "balance": nb})

        if path == "/api/ticket":
            with LOCK:
                tid = "T" + str(DB.next_seq())
                title = (body.get("title") or "无标题")[:60]
                DB.execute("""INSERT INTO tickets(id,user_id,title,status,created)
                              VALUES(?,?,?,'待受理',?)""",
                           (tid, uid, title, time.strftime("%Y-%m-%d %H:%M")))
                return send(self, 200, {"ok": True,
                    "ticket": {"id": tid, "title": title, "status": "待受理"}})

        if path == "/api/reset":   # 演示用：只重置当前用户
            with LOCK:
                DB.execute("UPDATE users SET balance=? WHERE id=?", (SIGNUP_BONUS, uid))
                DB.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM usage WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM tickets WHERE user_id=?", (uid,))
                return send(self, 200, {"ok": True})

        return send(self, 404, {"error": "not found"})


if __name__ == "__main__":
    ENV_PORT = os.environ.get("PORT")
    PORT = int(ENV_PORT or "8765")
    # 平台注入 PORT（WorkBuddy sites / Render）即视为云端 → 绑 0.0.0.0；本地默认绑回环
    ON_CLOUD = bool(ENV_PORT) or bool(os.environ.get("RENDER") or os.environ.get("IS_RENDER"))
    HOST = "0.0.0.0" if ON_CLOUD else "127.0.0.1"
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    show = HOST
    print("=" * 60)
    print(" AI 模型聚合网关 · 用户体系版  " + ("（云端）" if ON_CLOUD else "（本地）"))
    print(" 数据库   %s%s" % (DB.mode, "  [DATABASE_URL]" if DB.pg else "  [本地文件]"))
    print(" 监听     %s:%d" % (HOST, PORT))
    print(" 落地页   http://%s:%d/" % (show, PORT))
    print(" 登录页   http://%s:%d/login" % (show, PORT))
    print(" 控制台   http://%s:%d/console" % (show, PORT))
    print(" 网关API  http://%s:%d/v1/chat/completions" % (show, PORT))
    print("=" * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
