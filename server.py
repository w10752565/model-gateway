# -*- coding: utf-8 -*-
"""
AI 模型聚合网关 · 本地可运行原型（零依赖）
仅用 Python 标准库 http.server，无需 pip install。

启动：  python server.py
访问：  落地页 http://127.0.0.1:8765/
        控制台 http://127.0.0.1:8765/console
        API    http://127.0.0.1:8765/v1/chat/completions

⚠️ 原型说明：所有上游模型调用均为【本地模拟】，不连真实模型、不扣真实资金。
   业务逻辑（鉴权/计费/限流/Key管理/用量）按《产品手册 v1.2》口径实现。
"""
import json
import os
import time
import uuid
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
WEB_DIR = os.path.join(BASE, "web")
# 云端经 GitHub 网页上传时文件平铺在根目录（无 web/ 子目录）→ 回退到 BASE，
# 保证两种布局都能找到页面；本地仍是 web/ 目录，不受影响。
if not os.path.isdir(WEB_DIR):
    WEB_DIR = BASE
STATE_FILE = os.path.join(DATA_DIR, "state.json")
LOCK = threading.Lock()

# ---------------------------------------------------------------- 模拟模型目录
# 价格单位：元 / 百万 token（input / output）；折扣价 = 对外售价，官方价用于省钱对比
MODELS = [
    {"id": "deepseek-chat",   "name": "DeepSeek V3", "vendor": "深度求索",
     "official_in": 2.0,  "official_out": 8.0,  "price_in": 1.0,  "price_out": 4.0},
    {"id": "glm-4-plus",      "name": "GLM-4-Plus",  "vendor": "智谱 AI",
     "official_in": 5.0,  "official_out": 5.0,  "price_in": 2.5,  "price_out": 2.5},
    {"id": "moonshot-v1-8k",  "name": "Kimi 8K",     "vendor": "月之暗面",
     "official_in": 12.0, "official_out": 12.0, "price_in": 6.0,  "price_out": 6.0},
    {"id": "qwen-plus",       "name": "通义千问 Plus", "vendor": "阿里云",
     "official_in": 4.0,  "official_out": 12.0, "price_in": 1.6,  "price_out": 4.8},
]

# ---------------------------------------------------------------- 状态持久化
def _new_state():
    return {
        "keys": [],        # {id, name, hash, tail, created, revoked, quota}
        "usage": [],       # {ts, key_tail, model, in_tok, out_tok, cost, ok}
        "balance": 88.00,  # 注册体验金（原型默认）
        "tickets": [],     # {id, title, status, created}
        "pass": None,      # Pass 到期时间
        "seq": 1,
    }

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return _new_state()

def save_state(s):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)

STATE = load_state()

def gen_key():
    raw = "sk-gw-" + uuid.uuid4().hex[:24]
    h = hashlib.sha256(raw.encode()).hexdigest()
    return raw, h

def find_key(raw):
    h = hashlib.sha256((raw or "").encode()).hexdigest()
    for k in STATE["keys"]:
        if k["hash"] == h and not k.get("revoked"):
            return k
    return None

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
        send(h, 404, {"error": "not found"})
        return
    ext = os.path.splitext(name)[1].lower()
    ct = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".js": "application/javascript; charset=utf-8"}.get(ext, "text/plain; charset=utf-8")
    with open(path, "rb") as f:
        send(h, 200, f.read(), ct)

def bearer(h):
    a = h.headers.get("Authorization", "")
    return a[7:].strip() if a.lower().startswith("bearer ") else ""

# ---------------------------------------------------------------- 模拟聊天补全
def mock_completion(model, messages):
    """按 OpenAI 格式返回一段模拟回复；内容明确标注为本地模拟。"""
    user_txt = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            user_txt = str(m.get("content", ""))
            break
    reply = ("【本地模拟响应·未连接真实模型】\n"
             "你刚说：%s\n"
             "这是一条由网关原型生成的演示回复，用于验证「一个 Key 换 Base URL」的完整调用链路。"
             % (user_txt[:80] or "(空)"))
    in_tok = max(1, len(user_txt) // 2)
    out_tok = max(1, len(reply) // 2)
    return reply, in_tok, out_tok

# ---------------------------------------------------------------- 路由
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 静默，避免刷屏

    def do_OPTIONS(self):
        send(self, 204, b"")

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        q = parse_qs(p.query)

        if path in ("/", "/index.html"):
            return serve_file(self, "index.html")
        if path in ("/console", "/console.html"):
            return serve_file(self, "console.html")
        if path == "/app.js":
            return serve_file(self, "app.js")

        # ---- OpenAI 兼容：模型列表
        if path == "/v1/models":
            key = find_key(bearer(self))
            if not key:
                return send(self, 401, {"error": {"message": "Invalid API Key", "type": "invalid_request_error"}})
            return send(self, 200, {
                "object": "list",
                "data": [{"id": m["id"], "object": "model", "owned_by": m["vendor"]} for m in MODELS],
            })

        # ---- 控制台：总览
        if path == "/api/overview":
            with LOCK:
                total = sum(u["cost"] for u in STATE["usage"] if u["ok"])
                return send(self, 200, {
                    "balance": round(STATE["balance"], 4),
                    "total_calls": len(STATE["usage"]),
                    "ok_calls": sum(1 for u in STATE["usage"] if u["ok"]),
                    "total_cost": round(total, 4),
                    "active_keys": sum(1 for k in STATE["keys"] if not k.get("revoked")),
                    "pass": STATE.get("pass"),
                    "models": MODELS,
                })

        # ---- 控制台：Key 列表（只返回尾号，绝不返回 hash/明文）
        if path == "/api/keys":
            with LOCK:
                rows = [{"id": k["id"], "name": k["name"], "tail": k["tail"],
                         "created": k["created"], "revoked": k.get("revoked", False),
                         "quota": k.get("quota")} for k in STATE["keys"]]
                return send(self, 200, {"keys": rows})

        # ---- 控制台：用量明细
        if path == "/api/usage":
            with LOCK:
                rows = list(reversed(STATE["usage"][-100:]))
                return send(self, 200, {"usage": rows})

        # ---- 控制台：工单
        if path == "/api/tickets":
            with LOCK:
                return send(self, 200, {"tickets": list(reversed(STATE["tickets"]))})

        # ---- 健康检查
        if path == "/health":
            return send(self, 200, {"ok": True, "mode": "local-prototype", "ts": time.time()})

        return send(self, 404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        body = read_json(self)

        # ---- OpenAI 兼容：聊天补全（核心网关接口）
        if path == "/v1/chat/completions":
            raw = bearer(self)
            with LOCK:
                key = find_key(raw)
                if not key:
                    return send(self, 401, {"error": {"message": "Invalid API Key", "type": "invalid_request_error"}})
                model = body.get("model", MODELS[0]["id"])
                if not any(m["id"] == model for m in MODELS):
                    return send(self, 404, {"error": {"message": "Model not found: %s" % model, "type": "invalid_request_error"}})
                # 限流（原型：单 Key 每分钟 20 次，对应手册 D6 建议的简化版）
                now = time.time()
                recent = [u for u in STATE["usage"] if u.get("key_tail") == key["tail"] and now - u["ts"] < 60]
                if len(recent) >= 20:
                    return send(self, 429, {"error": {"message": "Rate limit exceeded (20/min)", "type": "rate_limit_error"}})
                # 余额检查
                reply, in_tok, out_tok = mock_completion(model, body.get("messages"))
                c = cost_of(model, in_tok, out_tok)
                if STATE["balance"] < c:
                    return send(self, 402, {"error": {"message": "Insufficient balance", "type": "invalid_request_error"}})
                STATE["balance"] = round(STATE["balance"] - c, 6)
                usage_row = {"ts": now, "key_tail": key["tail"], "model": model,
                             "in_tok": in_tok, "out_tok": out_tok, "cost": round(c, 6), "ok": True}
                STATE["usage"].append(usage_row)
                save_state(STATE)
            comp_id = "chatcmpl-" + uuid.uuid4().hex[:12]
            return send(self, 200, {
                "id": comp_id, "object": "chat.completion", "created": int(now),
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                          "total_tokens": in_tok + out_tok},
                "_notice": "本地模拟响应·未连接真实模型 | 本次计费 %.6f 元" % c,
            })

        # ---- 控制台：创建 Key（返回完整 Key 一次）
        if path == "/api/key/create":
            with LOCK:
                raw, h = gen_key()
                name = (body.get("name") or "未命名 Key").strip()[:40]
                k = {"id": "key_" + uuid.uuid4().hex[:8], "name": name,
                     "hash": h, "tail": raw[-6:], "created": time.strftime("%Y-%m-%d %H:%M"),
                     "revoked": False, "quota": None}
                STATE["keys"].append(k)
                save_state(STATE)
            return send(self, 200, {"key": raw, "tail": k["tail"], "id": k["id"],
                                    "notice": "完整 Key 仅显示这一次，请立即复制保存"})

        # ---- 控制台：吊销 Key
        if path == "/api/key/revoke":
            with LOCK:
                kid = body.get("id")
                for k in STATE["keys"]:
                    if k["id"] == kid:
                        k["revoked"] = True
                save_state(STATE)
            return send(self, 200, {"ok": True})

        # ---- 控制台：充值（模拟）
        if path == "/api/recharge":
            with LOCK:
                amt = float(body.get("amount", 0))
                if amt <= 0:
                    return send(self, 400, {"error": "invalid amount"})
                STATE["balance"] = round(STATE["balance"] + amt, 2)
                save_state(STATE)
                return send(self, 200, {"ok": True, "balance": STATE["balance"]})

        # ---- 控制台：提交工单
        if path == "/api/ticket":
            with LOCK:
                t = {"id": "T" + str(STATE["seq"]), "title": (body.get("title") or "无标题")[:60],
                     "status": "待受理", "created": time.strftime("%Y-%m-%d %H:%M")}
                STATE["seq"] += 1
                STATE["tickets"].append(t)
                save_state(STATE)
            return send(self, 200, {"ok": True, "ticket": t})

        # ---- 控制台：重置体验金（演示用）
        if path == "/api/reset":
            with LOCK:
                STATE.update(_new_state())
                save_state(STATE)
            return send(self, 200, {"ok": True})

        return send(self, 404, {"error": "not found"})


if __name__ == "__main__":
    # Render 注入 PORT（默认 10000）并要求绑 0.0.0.0；本地默认 8765 绑回环。
    # 用 IS_RENDER / RENDER 环境变量区分：云端绑 0.0.0.0，本地绑 127.0.0.1。
    PORT = int(os.environ.get("PORT", "8765"))
    ON_RENDER = bool(os.environ.get("RENDER") or os.environ.get("IS_RENDER"))
    HOST = "0.0.0.0" if ON_RENDER else "127.0.0.1"
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    show_host = "127.0.0.1" if not ON_RENDER else "0.0.0.0"
    print("=" * 56)
    print(" AI 模型聚合网关 · 原型已启动" + ("（Render 云端）" if ON_RENDER else "（本地）"))
    print(" 监听     %s:%d" % (HOST, PORT))
    print(" 落地页   http://%s:%d/" % (show_host, PORT))
    print(" 控制台   http://%s:%d/console" % (show_host, PORT))
    print(" 网关API  http://%s:%d/v1/chat/completions" % (show_host, PORT))
    print(" 模式     本地模拟（不连真实模型·不扣真实资金）")
    print("=" * 56)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
