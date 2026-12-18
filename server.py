# -*- coding: utf-8 -*-
"""
AI 模型聚合网关 · 分组计费内核 + 控制台（P0+P1）
====================================================================
按 HeyRoute 的功能结构仿制（自有品牌、中文界面），在原有用户体系原型上升级：

  P0 计费内核
    - 分组(groups)：决定 Key 能调哪些模型 + 计费折扣（list 价 × 分组百分比）
    - 模型双价：官方标价 list_in/out/cache_read/cache_write + 本站价 = list × 分组折扣
    - Key 限制：分组、允许模型范围、IP 白名单(CIDR)、消费封顶、过期时间、启停
    - 分项计费：Input / Cache read / Cache write / Output 四项 × 单价 × 分组折扣
    - 四层余额：体验券 → 月卡(每日额度 CST 0 点重置) → 7天卡(池) → 钱包，可切「钱包优先」
    - 订单 / 发票（原型均为模拟：不接真支付）
  P1 控制台
    总览 / API Key / API 用量 / 用量日志(成本明细展开) / 充值·账单·发票 / 工单 / 账户设置

上游模型仍为【本地模拟】，不连真模型、不扣真钱。
数据库双模式同前：有 DATABASE_URL → PostgreSQL；否则 data/gateway.db（SQLite）。

启动：python server.py         本地  http://127.0.0.1:8765/
      RENDER=1 PORT=10000     云端  绑定 0.0.0.0
"""
import base64
import ipaddress
import json
import os
import re
import time
import uuid
import hashlib
import threading
import sqlite3
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.request
import urllib.error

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
CST = timezone(timedelta(hours=8))

SIGNUP_BONUS = 88.00                     # 注册体验金（钱包）
VOUCHER_BONUS = 8.00                     # 新人体验券（仅标准分组可用，30 天有效）
VOUCHER_DAYS = 30
SIGNUP_NOTICE = "已赠送体验金 %.2f 元 + ¥%.0f 新人体验券（标准分组专用）" % (SIGNUP_BONUS, VOUCHER_BONUS)

ALL_TABLES = ["users", "sessions", "api_keys", "usage", "tickets", "reset_codes",
              "sysmeta", "groups", "models", "plans", "orders", "invoices",
              "sub_invites", "ticket_messages", "commissions", "payouts",
              "redeem_codes", "redeem_logs", "checkins",
              "inbox", "captchas", "notify_prefs",
              "channel_routes", "upstreams", "key_pools",
              "receivables", "credit_grants", "rmb_wallet", "ops_records"]

# ---------------------------------------------------------------- P2 商业化参数
TICKET_CATEGORIES = ["配额、计费与退款", "API 与模型调用", "Key 与账户",
                     "子账户与团队", "推广与佣金", "其他"]
TICKET_PRIORITIES = ["普通", "高", "紧急"]
# 推广等级：按「有效付费用户数」(被推荐人至少有一笔已支付订单) 决定佣金比例
REFERRAL_LEVELS = [
    ("L1", "推广员",   0.10, 0),
    ("L2", "金牌推广", 0.15, 3),
    ("L3", "城市合伙人", 0.20, 10),
]
REFERRAL_MIN_WITHDRAW = 1.0
# 每日签到：基础 ¥0.10，连续第 7 天（及每满 7 天）额外 ¥0.50
CHECKIN_BASE = 0.10
CHECKIN_WEEK_BONUS = 0.50
REDEEM_KINDS = ("wallet", "voucher", "weekly", "monthly")
NOTIFY_CATEGORIES = ("计费与余额", "API 异常", "工单进度", "推广佣金", "系统公告")
ADMIN_TOKEN = os.environ.get("BACKUP_TOKEN", "gw-backup-2026-claw")

# ================= 上游总闸注册表（真实转发）============================================
# 设计：移动云 MoMA = 唯一总出口。注册表把「对外模型 id」映射到「上游总闸」。
#  - 总 Key 只从环境变量读（Render Secret），绝不写进源码/仓库。
#  - 每个口子一条记录：out 模型 id -> spec 或 [spec, spec, ...]（数组=多候选，按序故障转移）
#  - spec 字段：base_url / key_env / upstream_model / name / vendor / group_id / list_in / list_out
#  - 成本字段（我方付上游的结算价，元/百万 token）：cost_in / cost_out / cost_cache_read / cost_cache_write
#    免费 Provider 填 0；移动云不配则用官方目录价兜底：in=2, out=8, 缓存命中=0.04, 缓存写=2
#  - 多候选时：429/5xx/超时自动切下一家；全挂则回落移动云 → 再回落本地模拟
#  - 未出现在注册表里的模型，继续走 mock_completion（原型演示），互不影响。
#  - free-model-router skill 生成的注册表就是数组格式（一个对外模型 → 多个免费 Provider）。
# 格式（JSON，环境变量 UPSTREAM_REGISTRY）：
# {"deepseek-v4-flash": {"base_url":"https://moma.cmecloud.cn/v1","key_env":"MOMA_API_KEY",
#                        "upstream_model":"deepseek-v4-flash-0731","name":"DeepSeek V4 Flash",
#                        "vendor":"移动云 MoMA","group_id":"standard","list_in":2.0,"list_out":10.0,
#                        "cost_in":2.0,"cost_out":8.0,"cost_cache_read":0.04,"cost_cache_write":2.0}}
def _load_upstream_registry():
    raw = os.environ.get("UPSTREAM_REGISTRY", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def upstream_key(spec):
    """总闸 Key：只从 spec.key_env 指定的环境变量读，绝不落库/落源码。"""
    env_name = spec.get("key_env") or ""
    return (os.environ.get(env_name) or "").strip() if env_name else ""


UPSTREAM_REGISTRY = _load_upstream_registry()

# 内置补充上游：让新模型 id 直接出现在 Harness 的可选列表里并能真实调用。
# 只在没有同名注册项时补充，不覆盖环境变量里的配置；Key 仍只从 MOMA_API_KEY 读。
def _builtin_upstreams():
    return {
        "deepseek-v4.1-flash-1017": {
            "base_url": "https://moma.cmecloud.cn/v1", "key_env": "MOMA_API_KEY",
            "upstream_model": "deepseek-v4.1-flash-1017", "name": "DeepSeek V4.1 Flash 1017",
            "vendor": "移动云 MoMA", "group_id": "standard",
            "list_in": 2.0, "list_out": 8.0,
            "cost_in": 2.0, "cost_out": 8.0, "cost_cache_read": 0.04, "cost_cache_write": 2.0,
            "provider": "移动云 MoMA",
        },
        "deepseek-v4.1-flash": {
            "base_url": "https://moma.cmecloud.cn/v1", "key_env": "MOMA_API_KEY",
            "upstream_model": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash",
            "vendor": "移动云 MoMA", "group_id": "standard",
            "list_in": 2.0, "list_out": 8.0,
            "cost_in": 2.0, "cost_out": 8.0, "cost_cache_read": 0.04, "cost_cache_write": 2.0,
            "provider": "移动云 MoMA",
        },
    }

for _mid, _spec in _builtin_upstreams().items():
    UPSTREAM_REGISTRY.setdefault(_mid, _spec)

# 上游模型别名：对外 id/注册表 id -> 实际发给上游的 model 参数。
# 用途：换上游模型版本时只改这里（或环境变量 UPSTREAM_MODEL_ALIAS，JSON），不动注册表/密钥。
# 默认把旧的 0731 换成 DeepSeek-V4.1-Flash-1017（企业版，2026-12-18 辉哥确认已订购）。
def _load_model_alias():
    base = {"deepseek-v4-flash-0731": "deepseek-v4.1-flash-1017"}
    raw = os.environ.get("UPSTREAM_MODEL_ALIAS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                base.update(extra)
        except Exception:
            pass
    return base

UPSTREAM_MODEL_ALIAS = _load_model_alias()


def upstream_model_id(spec, model_id):
    """实际发给上游的 model 名：先查 alias（注册表声明的 upstream_model），再查对外 id。"""
    declared = str(spec.get("upstream_model") or model_id or "")
    return UPSTREAM_MODEL_ALIAS.get(declared, UPSTREAM_MODEL_ALIAS.get(model_id, declared))


# ================= P4 定价页配置（REA 从 heyroute.ai 逆向抓取，2026-12-17）==================
PRICING_GROUPS = [
    {"id": 'codex', "name": 'Codex-Pro20x', "pct": 0.045, "desc": '快速响应、不限流 GPT 系列', "endpoints": '/v1/chat/completions · /v1/responses', "models": [
      {"id": 'gpt-6.3-astra', "list_in": 8.0, "price_in": 0.36, "list_cache": 0.4, "price_cache": 0.018, "list_out": 40.0, "price_out": 1.8},
      {"id": 'gpt-6.2-astra', "list_in": 8.0, "price_in": 0.36, "list_cache": 0.4, "price_cache": 0.018, "list_out": 40.0, "price_out": 1.8},
      {"id": 'gpt-6.2-sol', "list_in": 2.0, "price_in": 0.09, "list_cache": 0.1, "price_cache": 0.0045, "list_out": 10.0, "price_out": 0.45},
      {"id": 'gpt-6.1-terra', "list_in": 1.0, "price_in": 0.045, "list_cache": 0.05, "price_cache": 0.0022, "list_out": 5.0, "price_out": 0.22},
      {"id": 'gpt-5.6-sol', "list_in": 2.0, "price_in": 0.09, "list_cache": 0.2, "price_cache": 0.009, "list_out": 10.0, "price_out": 0.45},
      {"id": 'gpt-5.6-terra', "list_in": 2.0, "price_in": 0.09, "list_cache": 0.2, "price_cache": 0.009, "list_out": 10.0, "price_out": 0.45},
      {"id": 'gpt-6-astra', "list_in": 2.0, "price_in": 0.09, "list_cache": 0.2, "price_cache": 0.009, "list_out": 10.0, "price_out": 0.45},
      {"id": 'gpt-6.1-sol', "list_in": 2.0, "price_in": 0.09, "list_cache": 0.2, "price_cache": 0.009, "list_out": 10.0, "price_out": 0.45},
    ]},
    {"id": 'claude_kiro', "name": 'Claude-Kiro', "pct": 0.055, "desc": '高性价比 Claude 模型', "endpoints": '/v1/messages', "models": [
      {"id": 'claude-opus-5-5', "list_in": 4.0, "price_in": 0.22, "list_cache": 0.2, "price_cache": 0.011, "list_out": 20.0, "price_out": 1.1},
      {"id": 'claude-sonnet-5-5', "list_in": 2.0, "price_in": 0.11, "list_cache": 0.1, "price_cache": 0.0055, "list_out": 10.0, "price_out": 0.55},
      {"id": 'claude-sonnet-4-5', "list_in": 3.0, "price_in": 0.17, "list_cache": 0.3, "price_cache": 0.017, "list_out": 15.0, "price_out": 0.82},
      {"id": 'claude-haiku-4-5-20251001', "list_in": 2.0, "price_in": 0.11, "list_cache": 0.2, "price_cache": 0.011, "list_out": 10.0, "price_out": 0.55},
      {"id": 'claude-opus-5', "list_in": 2.0, "price_in": 0.11, "list_cache": 0.2, "price_cache": 0.011, "list_out": 10.0, "price_out": 0.55},
    ]},
    {"id": 'standard', "name": 'Standard', "pct": 0.3, "desc": '国产模型 GLM / DeepSeek / Qwen / Kimi 等', "endpoints": '/v1/chat/completions', "models": [
      {"id": 'glm-5.3', "list_in": 1.19, "price_in": 0.36, "list_cache": 0.3, "price_cache": 0.089, "list_out": 4.17, "price_out": 1.25},
      {"id": 'glm-5.3-flashx', "list_in": 0.3, "price_in": 0.089, "list_cache": 0.085, "price_cache": 0.025, "list_out": 1.04, "price_out": 0.31},
      {"id": 'deepseek-v4-pro', "list_in": 1.34, "price_in": 0.4, "list_cache": 0.045, "price_cache": 0.013, "list_out": 4.02, "price_out": 1.21},
      {"id": 'kimi-k3.1-pro', "list_in": 1.94, "price_in": 0.58, "list_cache": 0.19, "price_cache": 0.058, "list_out": 10.13, "price_out": 3.04},
      {"id": 'kimi-k2.7-code', "list_in": 0.97, "price_in": 0.29, "list_cache": 0.19, "price_cache": 0.058, "list_out": 4.02, "price_out": 1.21},
      {"id": 'qwen3.7-plus', "list_in": 0.3, "price_in": 0.089, "list_cache": 0.06, "price_cache": 0.018, "list_out": 1.19, "price_out": 0.36},
      {"id": 'step-5', "list_in": 1.04, "price_in": 0.31, "list_cache": 0.1, "price_cache": 0.031, "list_out": 2.98, "price_out": 0.89},
      {"id": 'hy3', "list_in": 0.15, "price_in": 0.045, "list_cache": 0.037, "price_cache": 0.011, "list_out": 0.6, "price_out": 0.18},
      {"id": 'hy4-flash', "list_in": 0.069, "price_in": 0.021, "list_cache": 0.003, "price_cache": 0.0009, "list_out": 0.28, "price_out": 0.084},
      {"id": 'deepseek-v4.1-flash', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'deepseek-v4.1-flash-1214', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'glm-5.3-flash', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'hy4', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'kimi-k3', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'minimax-m3', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'qwen3.8-max', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
    ]},
    {"id": 'gemini', "name": 'Gemini', "pct": 0.3, "desc": 'Gemini 4 全系 + Gemini 3 Flash', "endpoints": '/v1beta · /v1/chat/completions', "models": [
      {"id": 'gemini-3-flash', "list_in": 0.5, "price_in": 0.15, "list_cache": 0.05, "price_cache": 0.015, "list_out": 3.0, "price_out": 0.9},
      {"id": 'gemini-3.1-flash-lite', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'gemini-3.8-flash', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'gemini-4-carbon', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'gemini-4-hydrogen', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
      {"id": 'gemini-4-neon', "list_in": 2.0, "price_in": 0.6, "list_cache": 0.2, "price_cache": 0.06, "list_out": 10.0, "price_out": 3.0},
    ]},
    {"id": 'gemini_official', "name": 'Gemini Official Key', "pct": 0.9, "desc": '直连 Google AI Studio 官方 Key', "endpoints": '/v1beta · /v1/chat/completions', "models": [
      {"id": 'gemini-3.8-flash', "list_in": 0.75, "price_in": 0.68, "list_cache": 0.075, "price_cache": 0.068, "list_out": 3.75, "price_out": 3.38},
      {"id": 'gemini-3.1-flash-lite', "list_in": 0.25, "price_in": 0.23, "list_cache": 0.025, "price_cache": 0.023, "list_out": 1.5, "price_out": 1.35},
    ]},
    {"id": 'openai_official', "name": 'OpenAI Official Key', "pct": 0.6, "desc": '直连 OpenAI 官方 Key，请求原样透传', "endpoints": '/v1/chat/completions', "models": [
      {"id": 'gpt-6.2-sol', "list_in": 2.0, "price_in": 1.2, "list_cache": 0.1, "price_cache": 0.06, "list_out": 10.0, "price_out": 6.0},
      {"id": 'gpt-5.6-sol', "list_in": 5.0, "price_in": 3.0, "list_cache": 0.5, "price_cache": 0.3, "list_out": 30.0, "price_out": 18.0},
    ]},
    {"id": 'grok', "name": 'Grok', "pct": 0.035, "desc": 'xAI Grok 全系', "endpoints": '/v1/responses · /v1/chat/completions', "models": [
      {"id": 'grok-4.5', "list_in": 2.0, "price_in": 0.07, "list_cache": 0.2, "price_cache": 0.007, "list_out": 10.0, "price_out": 0.35},
      {"id": 'grok-4.6', "list_in": 2.0, "price_in": 0.07, "list_cache": 0.2, "price_cache": 0.007, "list_out": 10.0, "price_out": 0.35},
      {"id": 'grok-4.7', "list_in": 2.0, "price_in": 0.07, "list_cache": 0.2, "price_cache": 0.007, "list_out": 10.0, "price_out": 0.35},
    ]},
]

PORT_GUESS = int(os.environ.get("PORT") or "8765")

# ---------------------------------------------------------------- 分组 / 模型种子
# pct = 本站价 ÷ 官方标价（0.5 即「标价 5 折」）
def resolve_candidates(spec):
    """把注册表的 spec（dict 或 list）统一成候选列表。空/无效返回 []。"""
    if not spec:
        return []
    if isinstance(spec, dict):
        return [spec]
    if isinstance(spec, list):
        return [s for s in spec if isinstance(s, dict) and s.get("base_url")]
    return []


GROUP_SEED = [
    ("standard", "标准分组", 0.50, "国产通用大模型 · 标价 5 折", 1),
    ("fast",     "高速分组", 0.35, "编程 / Agent 低延迟线 · 标价 3.5 折", 2),
    ("claude",   "Claude 分组", 0.20, "Claude 系列 · 标价 2 折", 3),
    ("gpt",      "GPT 分组", 0.25, "GPT / o 系列推理 · 标价 2.5 折", 4),
    ("free",     "免费模型分组", 0.10, "全网免费模型 · 标价 1 折（成本 0）", 0),
]

# (id, 显示名, 厂商, 分组, 标价入 ¥/1M, 标价出 ¥/1M, 备注)
# 缓存价按通例推导：cache_read = 标价入 × 10%，cache_write = 标价入 × 125%
MODEL_SEED = [
    ("deepseek-chat",   "DeepSeek V3",       "深度求索",   "standard", 2.0,   8.0,   "通用高性价比"),
    ("glm-4-plus",      "GLM-4-Plus",        "智谱 AI",    "standard", 5.0,   5.0,   "均衡旗舰"),
    ("qwen-plus",       "通义千问 Plus",      "阿里云",     "standard", 4.0,   12.0,  "长文本均衡"),
    ("moonshot-v1-8k",  "Kimi 8K",           "月之暗面",   "standard", 12.0,  12.0,  "长上下文"),
    ("deepseek-v3-fast", "DeepSeek V3 高速",   "深度求索",   "fast",     2.4,   9.6,   "低延迟编码"),
    ("qwen-coder-plus", "Qwen Coder Plus",   "阿里云",     "fast",     6.0,   24.0,  "代码专精"),
    ("glm-4-flash",     "GLM-4-Flash 高速",   "智谱 AI",    "fast",     1.0,   4.0,   "极速轻量"),
    ("claude-sonnet-4-5", "Claude Sonnet 4.5", "Anthropic", "claude",   21.6,  108.0, "均衡编码"),
    ("claude-opus-4-5", "Claude Opus 4.5",   "Anthropic",  "claude",   108.0, 540.0, "旗舰推理"),
    ("gpt-5",           "GPT-5",             "OpenAI",     "gpt",      18.0,  72.0,  "旗舰推理"),
    ("gpt-5-mini",      "GPT-5 mini",        "OpenAI",     "gpt",      3.6,   14.4,  "轻量推理"),
    ("o4-mini",         "o4-mini",           "OpenAI",     "gpt",      8.0,   32.0,  "推理专精"),
]

# ---------------------------------------------------------------- 商品目录（模拟支付）
PRODUCTS = {
    "weekly":        {"kind": "weekly",  "name": "7天卡",     "price": 39.0,  "credit": 60.0,  "days": 7,  "daily": None},
    "monthly_basic": {"kind": "monthly", "name": "月卡·标准", "price": 99.0,  "credit": 150.0, "days": 30, "daily": 5.0},
    "monthly_pro":   {"kind": "monthly", "name": "月卡·进阶", "price": 199.0, "credit": 320.0, "days": 30, "daily": 12.0},
}
TOPUP_METHODS = ["alipay", "wechat", "stripe", "crypto"]
METHOD_NAMES = {"alipay": "支付宝", "wechat": "微信支付", "stripe": "银行卡(Stripe)", "crypto": "加密货币 USDT"}
DEDUCT_ORDERS = ("benefits_first", "wallet_first")

# ---------------------------------------------------------------- Postgres 驱动（可选）
_psycopg = None
try:
    if DATABASE_URL:
        import psycopg as _psycopg_mod
        from psycopg.rows import dict_row as _dict_row
        _psycopg = _psycopg_mod
except Exception:
    _psycopg = None

# ---------------------------------------------------------------- 存储层（双模式）
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
         id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL,
         pw_hash TEXT NOT NULL, salt TEXT NOT NULL,
         balance REAL NOT NULL DEFAULT 0, created TEXT, status TEXT NOT NULL DEFAULT 'active',
         deduct_order TEXT NOT NULL DEFAULT 'benefits_first',
         parent_id TEXT, is_sub INTEGER NOT NULL DEFAULT 0, spend_cap REAL,
         sub_enabled INTEGER NOT NULL DEFAULT 0,
         referral_code TEXT, referred_by TEXT, partner INTEGER NOT NULL DEFAULT 0,
         commission_balance REAL NOT NULL DEFAULT 0, total_commission REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS sessions (
         token TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS api_keys (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT,
         hash TEXT NOT NULL, tail TEXT NOT NULL, created TEXT,
         revoked INTEGER NOT NULL DEFAULT 0, quota REAL,
         group_id TEXT NOT NULL DEFAULT 'standard', allow_models TEXT, ip_allow TEXT,
         spent REAL NOT NULL DEFAULT 0, expires REAL, enabled INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS usage (
         id TEXT PRIMARY KEY, ts REAL NOT NULL, user_id TEXT NOT NULL,
         key_tail TEXT, model TEXT, in_tok INTEGER, out_tok INTEGER,
         cost REAL, ok INTEGER,
         key_id TEXT, group_id TEXT, cache_read INTEGER DEFAULT 0, cache_write INTEGER DEFAULT 0,
         list_cost REAL, discount REAL, charged REAL, layers TEXT, breakdown TEXT,
         client TEXT, dur_ms INTEGER, stream INTEGER DEFAULT 0, request_id TEXT, err TEXT,
         payer_id TEXT, member_email TEXT,
         upstream_cost REAL DEFAULT 0, via_upstream INTEGER DEFAULT 0, upstream_usage TEXT)""",
    """CREATE TABLE IF NOT EXISTS tickets (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT,
         status TEXT, created TEXT, category TEXT, priority TEXT,
         updated REAL, closed_at REAL)""",
    """CREATE TABLE IF NOT EXISTS ticket_messages (
         id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, sender TEXT NOT NULL,
         body TEXT, created REAL, email_sent INTEGER NOT NULL DEFAULT 0, email_note TEXT)""",
    """CREATE TABLE IF NOT EXISTS sub_invites (
         id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, token TEXT UNIQUE NOT NULL, name TEXT,
         max_uses INTEGER NOT NULL DEFAULT 1, used INTEGER NOT NULL DEFAULT 0,
         expires REAL, active INTEGER NOT NULL DEFAULT 1, created REAL)""",
    """CREATE TABLE IF NOT EXISTS commissions (
         id TEXT PRIMARY KEY, partner_id TEXT NOT NULL, buyer_id TEXT, order_id TEXT,
         order_pay REAL, rate REAL, amount REAL, created REAL)""",
    """CREATE TABLE IF NOT EXISTS payouts (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL, amount REAL NOT NULL,
         account TEXT, status TEXT NOT NULL DEFAULT 'pending', created REAL, done_at REAL)""",
    """CREATE TABLE IF NOT EXISTS redeem_codes (
         code TEXT PRIMARY KEY, kind TEXT NOT NULL, value REAL NOT NULL DEFAULT 0, days INTEGER,
         daily REAL, scope_group TEXT, max_uses INTEGER NOT NULL DEFAULT 1,
         used INTEGER NOT NULL DEFAULT 0, expires REAL, batch TEXT, created REAL)""",
    """CREATE TABLE IF NOT EXISTS redeem_logs (
         id TEXT PRIMARY KEY, code TEXT NOT NULL, user_id TEXT NOT NULL, kind TEXT,
         value REAL, created REAL)""",
    """CREATE TABLE IF NOT EXISTS checkins (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, date TEXT NOT NULL,
         amount REAL NOT NULL DEFAULT 0, streak INTEGER NOT NULL DEFAULT 1, ts REAL)""",
    """CREATE TABLE IF NOT EXISTS reset_codes (
         email TEXT NOT NULL, code TEXT NOT NULL, expires REAL NOT NULL,
         used INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS sysmeta (k TEXT PRIMARY KEY, v TEXT)""",
    """CREATE TABLE IF NOT EXISTS groups (
         id TEXT PRIMARY KEY, name TEXT NOT NULL, pct REAL NOT NULL,
         tagline TEXT, sort INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS models (
         id TEXT PRIMARY KEY, name TEXT NOT NULL, vendor TEXT,
         group_id TEXT NOT NULL, list_in REAL NOT NULL, list_out REAL NOT NULL,
         list_cache_read REAL NOT NULL DEFAULT 0, list_cache_write REAL NOT NULL DEFAULT 0,
         note TEXT)""",
    """CREATE TABLE IF NOT EXISTS plans (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT,
         total_credit REAL NOT NULL DEFAULT 0, remaining REAL NOT NULL DEFAULT 0,
         daily_allowance REAL, daily_used REAL NOT NULL DEFAULT 0, daily_date TEXT,
         scope_group TEXT, valid_from REAL, valid_until REAL, active INTEGER NOT NULL DEFAULT 1,
         created TEXT)""",
    """CREATE TABLE IF NOT EXISTS orders (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT, name TEXT,
         pay REAL NOT NULL DEFAULT 0, credit REAL NOT NULL DEFAULT 0, method TEXT,
         status TEXT NOT NULL DEFAULT 'paid', created REAL, paid_at REAL,
         invoiced INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS invoices (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, order_ids TEXT, title TEXT,
         tax_no TEXT, email TEXT, amount REAL NOT NULL DEFAULT 0, doc_no TEXT,
         status TEXT NOT NULL DEFAULT 'issued', created REAL)""",
    # ---- P5 站内消息 / 注册验证码 / 通知偏好
    """CREATE TABLE IF NOT EXISTS inbox (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL,
         title TEXT NOT NULL, body TEXT, read INTEGER NOT NULL DEFAULT 0,
         ref TEXT, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS captchas (
         id TEXT PRIMARY KEY, challenge TEXT NOT NULL, answer TEXT NOT NULL,
         used INTEGER NOT NULL DEFAULT 0, expires REAL NOT NULL, created REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS notify_prefs (
         user_id TEXT NOT NULL, category TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
         PRIMARY KEY (user_id, category))""",
    # ---- P6 渠道深度 / 钱包 / 授信
    """CREATE TABLE IF NOT EXISTS channel_routes (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, match_model TEXT,
         upstream_id TEXT, enabled INTEGER NOT NULL DEFAULT 1, priority INTEGER NOT NULL DEFAULT 0,
         created REAL)""",
    """CREATE TABLE IF NOT EXISTS upstreams (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, base_url TEXT,
         api_key_hash TEXT, group_id TEXT, status TEXT NOT NULL DEFAULT 'active',
         latency_ms INTEGER, created REAL)""",
    """CREATE TABLE IF NOT EXISTS key_pools (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT, group_id TEXT,
         total INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0,
         enabled INTEGER NOT NULL DEFAULT 1, created REAL)""",
    """CREATE TABLE IF NOT EXISTS receivables (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, customer TEXT, amount REAL NOT NULL,
         status TEXT NOT NULL DEFAULT 'pending', due REAL, created REAL)""",
    """CREATE TABLE IF NOT EXISTS credit_grants (
         id TEXT PRIMARY KEY, from_user TEXT NOT NULL, to_user TEXT NOT NULL,
         amount REAL NOT NULL, note TEXT, created REAL)""",
    """CREATE TABLE IF NOT EXISTS rmb_wallet (
         user_id TEXT PRIMARY KEY, balance REAL NOT NULL DEFAULT 0,
         frozen REAL NOT NULL DEFAULT 0, updated REAL)""",
    # ---- P7 企业版 / 运营层通用记录（type 区分：customer/enterprise_credit/quote/analytics/...）
    """CREATE TABLE IF NOT EXISTS ops_records (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, type TEXT NOT NULL,
         title TEXT, payload TEXT, status TEXT, created REAL NOT NULL)""",
]

# 老库升级：缺哪列补哪列（SQLite / Postgres 通用）
MIGRATIONS = {
    "users": [
        ("deduct_order", "TEXT DEFAULT 'benefits_first'"),
        ("parent_id", "TEXT"),
        ("is_sub", "INTEGER DEFAULT 0"),
        ("spend_cap", "REAL"),
        ("sub_enabled", "INTEGER DEFAULT 0"),
        ("referral_code", "TEXT"),
        ("referred_by", "TEXT"),
        ("partner", "INTEGER DEFAULT 0"),
        ("commission_balance", "REAL DEFAULT 0"),
        ("total_commission", "REAL DEFAULT 0"),
        ("username", "TEXT"),
    ],
    "tickets": [
        ("category", "TEXT"),
        ("priority", "TEXT"),
        ("updated", "REAL"),
        ("closed_at", "REAL"),
    ],
    "api_keys": [
        ("group_id", "TEXT DEFAULT 'standard'"),
        ("allow_models", "TEXT"),
        ("ip_allow", "TEXT"),
        ("quota", "REAL"),
        ("spent", "REAL DEFAULT 0"),
        ("expires", "REAL"),
        ("enabled", "INTEGER DEFAULT 1"),
    ],
    "usage": [
        ("key_id", "TEXT"),
        ("group_id", "TEXT"),
        ("cache_read", "INTEGER DEFAULT 0"),
        ("cache_write", "INTEGER DEFAULT 0"),
        ("list_cost", "REAL"),
        ("discount", "REAL"),
        ("charged", "REAL"),
        ("layers", "TEXT"),
        ("breakdown", "TEXT"),
        ("client", "TEXT"),
        ("dur_ms", "INTEGER"),
        ("stream", "INTEGER DEFAULT 0"),
        ("request_id", "TEXT"),
        ("err", "TEXT"),
        ("payer_id", "TEXT"),
        ("member_email", "TEXT"),
        ("upstream_cost", "REAL DEFAULT 0"),
        ("via_upstream", "INTEGER DEFAULT 0"),
        ("upstream_usage", "TEXT"),
    ],
}


class Store:
    def __init__(self):
        self.pg = bool(DATABASE_URL and _psycopg)
        self.conn = self._new_conn()
        self.mode = "postgres" if self.pg else "sqlite"
        with LOCK:
            for stmt in SCHEMA:
                self.execute(stmt)
            self.migrate()
            self.seed()
            if not self.one("SELECT v FROM sysmeta WHERE k='seq'"):
                self.execute("INSERT INTO sysmeta(k,v) VALUES('seq','0')")

    def _new_conn(self):
        if self.pg:
            return _psycopg.connect(DATABASE_URL, autocommit=True,
                                    row_factory=_dict_row)
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_FILE, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _conn_usable(self):
        """连接是否仍可用。psycopg 提供 closed 标志；sqlite 恒为可用。"""
        if not self.pg:
            return True
        try:
            return not self.conn.closed
        except Exception:
            return False

    def _reconnect(self):
        """服务端（Render/Neon 空闲回收）关闭连接后重建。用 LOCK 防止并发重复建连。"""
        with LOCK:
            if self._conn_usable():
                return
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = self._new_conn()

    def _cursor(self, sql, params):
        """拿游标；连接被服务端关闭时自动重连并重试一次。"""
        if not self._conn_usable():
            self._reconnect()
        try:
            cur = self.conn.cursor()
            cur.execute(self._sql(sql), tuple(params))
            return cur
        except Exception as ex:
            # psycopg.OperationalError: the connection is closed / server closed connection
            if self.pg and ("connection is closed" in str(ex).lower()
                            or "closed" in str(type(ex)).lower()
                            or "operationalerror" in type(ex).__name__.lower()):
                self._reconnect()
                cur = self.conn.cursor()
                cur.execute(self._sql(sql), tuple(params))
                return cur
            raise

    def _sql(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def execute(self, sql, params=()):
        cur = self._cursor(sql, params)
        if not self.pg:
            self.conn.commit()
        return cur

    def query(self, sql, params=()):
        cur = self._cursor(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def columns(self, table):
        if self.pg:
            rows = self.query("SELECT column_name AS name FROM information_schema.columns WHERE table_name=?", (table,))
            return {r["name"] for r in rows}
        rows = self.query("PRAGMA table_info(%s)" % table)
        return {r["name"] for r in rows}

    def migrate(self):
        for table, cols in MIGRATIONS.items():
            have = self.columns(table)
            for col, ddl in cols:
                if col not in have:
                    self.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ddl))

    def seed(self):
        for gid, name, pct, tagline, sort in GROUP_SEED:
            if not self.one("SELECT id FROM groups WHERE id=?", (gid,)):
                self.execute("INSERT INTO groups(id,name,pct,tagline,sort) VALUES(?,?,?,?,?)",
                             (gid, name, pct, tagline, sort))
        for mid, name, vendor, gid, lin, lout, note in MODEL_SEED:
            if not self.one("SELECT id FROM models WHERE id=?", (mid,)):
                self.execute("""INSERT INTO models(id,name,vendor,group_id,list_in,list_out,
                                  list_cache_read,list_cache_write,note) VALUES(?,?,?,?,?,?,?,?,?)""",
                             (mid, name, vendor, gid, lin, lout,
                              round(lin * 0.1, 4), round(lin * 1.25, 4), note))
        # 上游注册模型自动上架（幂等）：spec 可为 dict 或 [dict,...]（多候选），取第一个做展示
        for mid, spec in UPSTREAM_REGISTRY.items():
            cands = resolve_candidates(spec)
            if not cands or self.one("SELECT id FROM models WHERE id=?", (mid,)):
                continue
            first = cands[0]
            lin = float(first.get("list_in") or 2.0)
            lout = float(first.get("list_out") or 10.0)
            self.execute("""INSERT INTO models(id,name,vendor,group_id,list_in,list_out,
                              list_cache_read,list_cache_write,note) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (mid, first.get("name") or mid, first.get("vendor") or "上游总闸",
                          first.get("group_id") or "standard", lin, lout,
                          round(lin * 0.1, 4), round(lin * 1.25, 4),
                          "上游真实转发（%d 候选）：%s" % (len(cands),
                                                    str(first.get("upstream_model") or mid))))

    def next_seq(self):
        with LOCK:
            row = self.one("SELECT v FROM sysmeta WHERE k='seq'")
            n = int(row["v"]) + 1 if row else 1
            self.execute("UPDATE sysmeta SET v=? WHERE k='seq'", (str(n),))
            return n


DB = Store()


# ---------------------------------------------------------------- 时间 / JSON 工具
def now_ts():
    return time.time()


def cst_now():
    return datetime.now(CST)


def cst_today():
    return cst_now().strftime("%Y-%m-%d")


def fmt_ts(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M")


def jload(s, default):
    if s is None or s == "":
        return default
    if isinstance(s, (list, dict)):
        return s
    try:
        return json.loads(s)
    except Exception:
        return default


def jdump(v):
    return json.dumps(v, ensure_ascii=False)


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
        row = DB.one("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                        WHERE s.token=?""", (token,))
    return row if row and row["status"] == "active" else None


def client_ip(h):
    xff = h.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return h.client_address[0] if h.client_address else ""


def ip_allowed(allow_text, ip):
    items = [x.strip() for x in re.split(r"[,\s]+", allow_text or "") if x.strip()]
    if not items:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for it in items:
        try:
            if "/" in it:
                if addr in ipaddress.ip_network(it, strict=False):
                    return True
            elif addr == ipaddress.ip_address(it):
                return True
        except ValueError:
            continue
    return False


# ---------------------------------------------------------------- 分组 / 模型
def groups_all():
    return DB.query("SELECT id, name, pct, tagline, sort FROM groups ORDER BY sort ASC, id ASC")


def group_by_id(gid):
    return DB.one("SELECT id, name, pct, tagline, sort FROM groups WHERE id=?", (gid,))


def models_all():
    return DB.query("""SELECT m.*, g.name AS group_name, g.pct AS pct, g.tagline AS group_tagline
                       FROM models m LEFT JOIN groups g ON g.id=m.group_id
                       ORDER BY g.sort ASC, m.group_id ASC, m.id ASC""")


def model_by_id(mid):
    return DB.one("""SELECT m.*, g.name AS group_name, g.pct AS pct
                     FROM models m LEFT JOIN groups g ON g.id=m.group_id WHERE m.id=?""", (mid,))


def model_public(m):
    pct = m.get("pct") or 0.0
    return {
        "id": m["id"], "name": m["name"], "vendor": m["vendor"],
        "group_id": m["group_id"], "group_name": m.get("group_name") or m["group_id"],
        "pct": pct,
        "list_in": m["list_in"], "list_out": m["list_out"],
        "list_cache_read": m["list_cache_read"], "list_cache_write": m["list_cache_write"],
        "price_in": round(m["list_in"] * pct, 4),
        "price_out": round(m["list_out"] * pct, 4),
        "price_cache_read": round(m["list_cache_read"] * pct, 5),
        "price_cache_write": round(m["list_cache_write"] * pct, 5),
        "note": m.get("note") or "",
        # 兼容老落地页字段名（官方标价）
        "official_in": m["list_in"], "official_out": m["list_out"],
    }


def models_for_key(key):
    gid = key.get("group_id") or "standard"
    rows = [m for m in models_all() if m["group_id"] == gid]
    allow = jload(key.get("allow_models"), None)
    if allow:
        rows = [m for m in rows if m["id"] in allow]
    return rows


# ---------------------------------------------------------------- 计费
def compute_cost(m, in_tok, out_tok, cache_read=0, cache_write=0):
    """按分项：Input(扣除缓存命中部分) / Cache read / Cache write / Output × 标价，再 × 分组折扣。"""
    pct = m.get("pct") or 0.0
    fresh = max(0, in_tok - cache_read)
    items = [
        {"item": "Input",       "tokens": fresh,       "unit": m["list_in"],           "amount": round(fresh * m["list_in"] / 1e6, 8)},
        {"item": "Cache read",  "tokens": cache_read,  "unit": m["list_cache_read"],   "amount": round(cache_read * m["list_cache_read"] / 1e6, 8)},
        {"item": "Cache write", "tokens": cache_write, "unit": m["list_cache_write"],  "amount": round(cache_write * m["list_cache_write"] / 1e6, 8)},
        {"item": "Output",      "tokens": out_tok,     "unit": m["list_out"],          "amount": round(out_tok * m["list_out"] / 1e6, 8)},
    ]
    list_cost = round(sum(x["amount"] for x in items), 8)
    charged = round(list_cost * pct, 8)
    return {"breakdown": items, "list_cost": list_cost, "pct": pct, "charged": charged}


def _plan_avail(p):
    """月卡受每日额度限制；其他整池可用。"""
    rem = max(0.0, p.get("remaining") or 0.0)
    if p["kind"] == "monthly":
        daily_left = max(0.0, (p.get("daily_allowance") or 0.0) - (p.get("daily_used") or 0.0))
        return min(rem, daily_left)
    return rem


def plans_active(uid, now=None, today=None):
    """生效中的余额层（按到期时间升序），月卡附带日额度重置后的当日可用额。"""
    now = now or now_ts()
    today = today or cst_today()
    rows = DB.query("""SELECT * FROM plans WHERE user_id=? AND active=1 AND valid_until>?
                       ORDER BY valid_until ASC""", (uid, now))
    out = []
    for p in rows:
        d = dict(p)
        d["daily_used"] = d.get("daily_used") or 0.0
        if d["kind"] == "monthly" and d.get("daily_date") != today:
            d["daily_used"] = 0.0
            d["daily_date"] = today
        d["available"] = _plan_avail(d)
        out.append(d)
    return out


def deduct_balance(uid, group_id, cost, now=None):
    """按扣费顺序从各余额层扣款（券 → 月卡 → 7天卡 → 钱包，可切钱包优先）。
    成功返回 layers 列表，余额不足返回 None。调用方需持 LOCK。"""
    now = now or now_ts()
    today = cst_today()
    u = DB.one("SELECT balance, deduct_order FROM users WHERE id=?", (uid,))
    if not u:
        return None
    cost = round(float(cost or 0), 8)
    wallet = round(max(0.0, u["balance"] or 0.0), 8)
    order_pref = u.get("deduct_order") or "benefits_first"

    plans = plans_active(uid, now, today)
    vouchers, monthly, weekly = [], [], []
    for p in plans:
        if p["kind"] == "voucher":
            if not p.get("scope_group") or p["scope_group"] == group_id:
                vouchers.append(p)
        elif p["kind"] == "monthly":
            monthly.append(p)
        elif p["kind"] == "weekly":
            weekly.append(p)

    def segs(items):
        return [("plan", p, round(p["available"], 8)) for p in items if p["available"] > 0]

    if order_pref == "wallet_first":
        order = [("wallet", None, wallet)] + segs(vouchers) + segs(monthly) + segs(weekly)
    else:
        order = segs(vouchers) + segs(monthly) + segs(weekly) + [("wallet", None, wallet)]

    total = round(sum(s[2] for s in order), 8)
    if total + 1e-12 < cost:
        return None
    if cost <= 0:
        return []

    need = cost
    layers = []
    wallet_left = wallet
    for kind, p, avail in order:
        if need <= 0:
            break
        if avail <= 0:
            continue
        use = round(min(avail, need), 8)
        if use <= 0:
            continue
        if kind == "wallet":
            wallet_left = round(wallet_left - use, 8)
            layers.append({"layer": "wallet", "name": "钱包余额", "plan_id": None, "amount": use})
        else:
            new_rem = round(max(0.0, (p.get("remaining") or 0.0) - use), 8)
            if p["kind"] == "monthly":
                DB.execute("UPDATE plans SET remaining=?, daily_used=?, daily_date=? WHERE id=?",
                           (new_rem, round((p.get("daily_used") or 0.0) + use, 8), today, p["id"]))
                p["daily_used"] = round((p.get("daily_used") or 0.0) + use, 8)
            else:
                DB.execute("UPDATE plans SET remaining=? WHERE id=?", (new_rem, p["id"]))
            p["remaining"] = new_rem
            layers.append({"layer": p["kind"], "name": p.get("name") or p["kind"],
                           "plan_id": p["id"], "amount": use})
        need = round(need - use, 8)

    if wallet_left != wallet:
        DB.execute("UPDATE users SET balance=? WHERE id=?", (wallet_left, uid))
    return layers


# ---------------------------------------------------------------- P2 子账户 / 推广 / 兑换 / 签到
class SubBlocked(Exception):
    """子账户无权执行的操作（充值/套餐/兑换/签到/推广）。"""


def ensure_not_sub(uid):
    u = DB.one("SELECT parent_id FROM users WHERE id=?", (uid,))
    if u and u.get("parent_id"):
        raise SubBlocked("子账户不能执行该操作，请由主账号操作")


def billing_context(uid):
    """(payer, member)：子账户由主账号付费；普通账号 payer=自己, member=None。"""
    u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
    if u and u.get("parent_id"):
        p = DB.one("SELECT * FROM users WHERE id=?", (u["parent_id"],))
        return p, u
    return u, None


def member_spent(uid):
    row = DB.one("""SELECT COALESCE(SUM(COALESCE(charged, cost, 0)), 0) AS s
                    FROM usage WHERE user_id=? AND ok=1""", (uid,))
    return round(row["s"] or 0.0, 8)


def usage_scope(uid, sub, alias="usage"):
    """主账号看「自己 + 名下子账户」的用量；子账户只看自己的。"""
    if sub:
        return "%s.user_id=?" % alias, [uid]
    return "(%s.user_id=? OR %s.payer_id=?)" % (alias, alias), [uid, uid]


def level_for(valid_paid):
    cur = REFERRAL_LEVELS[0]
    for lv in REFERRAL_LEVELS:
        if valid_paid >= lv[3]:
            cur = lv
    nxt = next((lv for lv in REFERRAL_LEVELS if lv[3] > valid_paid), None)
    return {"code": cur[0], "name": cur[1], "rate": cur[2], "min_users": cur[3],
            "next_name": nxt[1] if nxt else None, "next_rate": nxt[2] if nxt else None,
            "next_min_users": nxt[3] if nxt else None}


def referral_stats(uid):
    u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
    if not u or not u.get("partner"):
        return None
    valid_paid = DB.one("""SELECT COUNT(DISTINCT b.id) AS c FROM users b
                           WHERE b.referred_by=? AND EXISTS (
                             SELECT 1 FROM orders o WHERE o.user_id=b.id AND o.status='paid' AND o.pay>0)""",
                        (uid,))["c"]
    lv = level_for(valid_paid)
    refs = DB.query("""SELECT b.id, b.email, b.created,
                              (SELECT COUNT(*) FROM orders o WHERE o.user_id=b.id AND o.status='paid' AND o.pay>0) AS paid_orders,
                              (SELECT COALESCE(SUM(o.pay),0) FROM orders o WHERE o.user_id=b.id AND o.status='paid' AND o.pay>0) AS paid_amount
                       FROM users b WHERE b.referred_by=? ORDER BY b.created DESC LIMIT 200""", (uid,))
    for r in refs:
        r["email"] = mask_email(r["email"])
        r["valid"] = bool(r.pop("paid_orders"))
    return {"level": lv, "valid_paid_users": valid_paid,
            "referred_total": len(refs), "referred": refs,
            "commission_balance": round(u.get("commission_balance") or 0, 4),
            "total_commission": round(u.get("total_commission") or 0, 4),
            "min_withdraw": REFERRAL_MIN_WITHDRAW,
            "levels": [{"code": c, "name": n, "rate": r, "min_users": m} for c, n, r, m in REFERRAL_LEVELS]}


def mask_email(e):
    if not e or "@" not in e:
        return e or ""
    a, b = e.split("@", 1)
    return (a[:2] if len(a) > 2 else a[:1]) + "***@" + b


def notify_ticket(email, tid, title, body):
    """工单每一步给用户发邮件通知；未配邮箱 → 演示模式，返回 (0, 原因)。"""
    if not email:
        return 0, "账号无邮箱"
    if not mailer:
        return 0, "邮件模块未加载"
    try:
        ok, msg = mailer.send_text(email, "【模型网关】工单 %s · %s" % (tid, title), body)
    except Exception as e:
        ok, msg = False, "发送异常：%s" % str(e)[:80]
    return (1 if ok else 0), msg



# ---------------------------------------------------------------- 模拟模型
def mock_completion(model_id, messages):
    user_txt = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            user_txt = str(m.get("content", ""))
            break
    reply = ("【本地模拟响应·未连接真实模型】\n模型：%s\n你刚说：%s\n"
             "这是一条由网关原型生成的演示回复，用于验证「一个 Key 换 Base URL」的完整调用链路。"
             % (model_id, user_txt[:80] or "(空)"))
    in_tok = max(8, len(user_txt) // 2 + 8)
    out_tok = max(4, len(reply) // 2)
    return reply, in_tok, out_tok


def _cache_tokens_from_usage(usage):
    """从上游 usage 里取缓存读/写 token，兼容 OpenAI / Anthropic / 移动云常见命名。
    返回 (cache_read, cache_write)。"""
    cr = cw = 0
    ptd = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    itd = usage.get("input_tokens_details") or {}
    for obj in (ptd, itd, usage):
        if cr:
            break
        for k in ("cached_tokens", "cache_read_tokens", "cache_read_input_tokens",
                  "prompt_cache_hit_tokens", "cache_hit_tokens"):
            v = obj.get(k)
            if v:
                try:
                    cr = int(v); break
                except Exception:
                    pass
    for obj in (ptd, itd, usage):
        if cw:
            break
        for k in ("cache_creation_tokens", "cache_write_tokens", "cache_creation_input_tokens",
                  "prompt_cache_write_tokens", "cache_write_input_tokens"):
            v = obj.get(k)
            if v:
                try:
                    cw = int(v); break
                except Exception:
                    pass
    return cr, cw


def upstream_cost(spec, in_tok, out_tok, cache_read=0, cache_write=0):
    """按注册表里的移动云结算单价算我方真实成本（元）。
    spec 可选字段：cost_in / cost_out / cost_cache_read / cost_cache_write（元/百万 token）；
    未配则用移动云 DeepSeek-V4-Flash-0731 官方目录价兜底（in=2, out=8, 缓存命中=0.04）。"""
    # 注意：0.0 是合法成本（免费上游），不能用 `or` 兜底（0.0 or 2.0 == 2.0 会算错）
    ci = spec.get("cost_in"); ci = float(ci) if ci is not None else 2.0
    co = spec.get("cost_out"); co = float(co) if co is not None else 8.0
    ccr = spec.get("cost_cache_read")
    ccr = float(ccr) if ccr is not None else 0.04
    ccw = spec.get("cost_cache_write")
    ccw = float(ccw) if ccw is not None else ci
    fresh = max(0, in_tok - cache_read)
    return round((fresh * ci + cache_read * ccr + cache_write * ccw + out_tok * co) / 1e6, 8)


def upstream_completion(model_id, spec, messages, body):
    """转发到上游总闸（移动云 MoMA，OpenAI 兼容 /v1/chat/completions）。
    返回 (reply, in_tok, out_tok, cache_read, cache_write, raw_usage)。
    失败抛 RuntimeError，由 gateway_call 转标准错误。总闸 Key 只从环境变量读。"""
    key = upstream_key(spec)
    if not key:
        raise RuntimeError("upstream key not configured (env: %s)" % (spec.get("key_env") or "?"))
    base = (spec.get("base_url") or "").rstrip("/")
    if not base.startswith("http"):
        raise RuntimeError("upstream base_url invalid")
    umodel = upstream_model_id(spec, model_id)
    url = base + "/chat/completions"
    payload = {"model": umodel, "messages": messages, "stream": False}
    for k in ("temperature", "top_p", "max_tokens", "presence_penalty", "frequency_penalty", "stop"):
        if k in body and body[k] is not None:
            payload[k] = body[k]
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "User-Agent": "huige-model-gateway/1.0",
    })
    timeout = float(os.environ.get("UPSTREAM_TIMEOUT", "90"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("upstream HTTP %d: %s" % (e.code, detail))
    except Exception as e:
        raise RuntimeError("upstream unreachable: %s" % e)
    try:
        j = json.loads(raw)
        choices = j.get("choices") or []
        if not choices:
            raise ValueError("no choices")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        content = "" if content is None else str(content)
        reasoning = msg.get("reasoning_content")
        if reasoning:
            content = content + "\n\n[思考过程]\n" + str(reasoning)
        usage = j.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        cache_read, cache_write = _cache_tokens_from_usage(usage)
    except Exception as e:
        raise RuntimeError("upstream bad response: %s | %s" % (e, raw[:200]))
    if in_tok <= 0:
        in_tok = max(8, sum(len(str(m.get("content") or "")) for m in (messages or [])) // 2)
    if out_tok <= 0:
        out_tok = max(4, len(content) // 2)
    return content, in_tok, out_tok, cache_read, cache_write, usage


def upstream_completion_multi(model_id, spec, messages, body):
    """多候选故障转移：按序尝试每个上游，429/5xx/超时/不可用自动切下一家。
    返回 (result_tuple, used_spec, attempts)；全失败抛 RuntimeError（含所有尝试的错误）。
    result_tuple = (reply, in_tok, out_tok, cache_read, cache_write, raw_usage)。"""
    cands = resolve_candidates(spec)
    if not cands:
        raise RuntimeError("no upstream candidates")
    attempts = []
    last = None
    for i, candidate in enumerate(cands):
        label = str(candidate.get("provider") or candidate.get("name") or ("cand%d" % i))[:24]
        try:
            result = upstream_completion(model_id, candidate, messages, body)
            attempts.append({"provider": label, "ok": True})
            return result, candidate, attempts
        except Exception as e:
            msg = str(e)[:160]
            attempts.append({"provider": label, "ok": False, "error": msg})
            last = msg
    raise RuntimeError("all %d upstreams failed: %s" % (len(cands), last or "unknown"))


def check_key(raw, ip=None):
    """校验 API Key 自身限制。返回 (key_row, err)；err=(http, code, message)。"""
    if not raw:
        return None, (401, "invalid_api_key", "Invalid API Key")
    h = hashlib.sha256(raw.encode()).hexdigest()
    key = DB.one("SELECT * FROM api_keys WHERE hash=?", (h,))
    if not key:
        return None, (401, "invalid_api_key", "Invalid API Key")
    if key.get("revoked"):
        return key, (403, "api_key_disabled", "This API key has been revoked")
    if not (key.get("enabled") if key.get("enabled") is not None else 1):
        return key, (403, "api_key_disabled", "This API key is disabled")
    if key.get("expires") and time.time() > key["expires"]:
        return key, (403, "api_key_expired", "This API key expired on %s" % fmt_ts(key["expires"]))
    if key.get("ip_allow") and ip is not None and not ip_allowed(key["ip_allow"], ip):
        return key, (403, "ip_not_allowed", "Your IP (%s) is not on this API key's IP allow-list" % ip)
    u = DB.one("SELECT status FROM users WHERE id=?", (key["user_id"],))
    if not u or u["status"] != "active":
        return key, (403, "account_disabled", "The account for this API key is disabled")
    if key.get("quota") is not None and (key.get("spent") or 0.0) >= key["quota"]:
        return key, (402, "api_key_quota_exhausted",
                     "This API key's spending cap is used up (¥%.4f / ¥%.4f); it does not draw on your account balance"
                     % (key.get("spent") or 0.0, key["quota"]))
    return key, None


def record_error(key, model_id, err, rid, now=None):
    """把失败请求记入用量日志（错误类型）。无效 Key 无归属用户，不记。"""
    if not key:
        return
    now = now or now_ts()
    code = err[1] if len(err) > 1 else "error"
    msg = err[2] if len(err) > 2 else ""
    uk = DB.one("SELECT parent_id, email FROM users WHERE id=?", (key["user_id"],)) or {}
    payer_id = uk.get("parent_id") or key["user_id"]
    member_email = uk.get("email") if uk.get("parent_id") else None
    DB.execute("""INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok,
                  key_id,group_id,charged,request_id,err,payer_id,member_email)
                  VALUES(?,?,?,?,?,0,0,0,0,?,?,0,?,?,?,?)""",
               (uuid.uuid4().hex, now, key["user_id"], key["tail"], model_id or "",
                key["id"], key.get("group_id"), rid, ("%s: %s" % (code, msg))[:300],
                payer_id, member_email))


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
    rid = getattr(h, "_rid", None)
    if rid:
        h.send_header("X-Request-Id", rid)
    h.end_headers()
    h.wfile.write(body)


def sse_chunks(ctx):
    """把 ctx 的模拟回复构造成标准 OpenAI SSE 流（含 finish_reason 与 [DONE]）。
    /v1/chat/completions 的 stream=true 与 /v1/stream/chat/completions 共用。"""
    reply, rid, mid = ctx["reply"], ctx["rid"], ctx["model_id"]
    chunks = [reply[i:i+12] for i in range(0, len(reply), 12)] or [""]
    lines = []
    for i, piece in enumerate(chunks):
        delta = {"role": "assistant", "content": piece} if i == 0 else {"content": piece}
        obj = {"id": "chatcmpl-" + rid[-12:], "object": "chat.completion.chunk",
               "created": int(ctx["now"]), "model": mid,
               "choices": [{"index": 0, "delta": delta,
                            "finish_reason": "stop" if i == len(chunks) - 1 else None}]}
        lines.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines)


def send_err(h, err, rid=None):
    http_code, code, msg = err
    rid = rid or getattr(h, "_rid", "")
    return send(h, http_code, {"error": {
        "message": "%s (request id: %s)" % (msg, rid),
        "type": "invalid_request_error", "code": code}})


def billing_public(ctx):
    """多协议响应里附带的统一计费明细（去掉内部 key/user 对象）。"""
    c = ctx["calc"]
    return {"request_id": ctx["rid"], "protocol": ctx["proto"],
            "group": ctx["gid"], "group_name": ctx["model"].get("group_name"),
            "discount_pct": c["pct"], "list_cost": c["list_cost"],
            "charged": c["charged"], "breakdown": c["breakdown"], "layers": ctx["layers"],
            "via_upstream": bool(ctx.get("via_upstream")),
            "provider": ctx.get("used_provider"),
            "cache_read": ctx.get("cache_read") or 0, "cache_write": ctx.get("cache_write") or 0}


def gateway_call(h, body, proto="chat", model_override=None):
    """多协议共用的鉴权 / 限流 / 计费内核。
    返回 (ctx, err)：err=(http, code, msg) 或 None；ctx 含 reply / 用量 / 计费明细。
    各协议端点只负责把 ctx 组装成自己的响应格式。调用方需自行持 LOCK。"""
    rid = getattr(h, "_rid", "req_" + uuid.uuid4().hex[:20])
    key, err = check_key(bearer(h), client_ip(h))
    if err:
        record_error(key, (model_override or ""), err, rid)
        return None, err
    model_id = str(model_override or body.get("model") or "")
    model = model_by_id(model_id)
    gid = key.get("group_id") or "standard"
    if not model or model["group_id"] != gid:
        err = (404, "model_not_found", "Model not found for this token's group: %s" % (model_id or "(empty)"))
        record_error(key, model_id, err, rid)
        return None, err
    allow = jload(key.get("allow_models"), None)
    if allow and model_id not in allow:
        err = (403, "model_not_allowed_for_key",
               "Model %s is not allowed for this API key (allowed: %s)" % (model_id, ", ".join(allow)))
        record_error(key, model_id, err, rid)
        return None, err
    payer, member = billing_context(key["user_id"])
    if member:
        if not payer or payer["status"] != "active":
            err = (403, "account_disabled", "The master account is disabled")
            record_error(key, model_id, err, rid)
            return None, err
        if not payer.get("sub_enabled"):
            err = (403, "sub_accounts_disabled", "Sub-accounts are disabled on the master account")
            record_error(key, model_id, err, rid)
            return None, err
        if member.get("spend_cap") is not None:
            mspent = member_spent(member["id"])
            if mspent >= member["spend_cap"] - 1e-12:
                err = (402, "member_quota_exhausted",
                       "Sub-account spending cap reached (¥%.4f / ¥%.4f)" % (mspent, member["spend_cap"]))
                record_error(key, model_id, err, rid)
                return None, err
    now = now_ts()
    recent = DB.query("SELECT id FROM usage WHERE key_tail=? AND ts>? AND ok=1", (key["tail"], now - 60))
    if len(recent) >= 20:
        return None, (429, "rate_limit_exceeded", "Rate limit exceeded (20/min)")
    msgs = body.get("messages") or []
    if not msgs and body.get("input"):
        msgs = [{"role": "user", "content": str(body["input"])}]
    if not msgs and body.get("prompt"):
        p = body["prompt"]
        if isinstance(p, list):
            p = "".join(str(x.get("text") or x.get("content") or "") for x in p if isinstance(x, dict))
        msgs = [{"role": "user", "content": str(p)}]
    if not msgs and proto == "gemini":
        contents = body.get("contents") or []
        parts = []
        for c in contents:
            for part in (c.get("parts") or []):
                parts.append(str(part.get("text") or ""))
        msgs = [{"role": "user", "content": " ".join(parts)}]
    spec = UPSTREAM_REGISTRY.get(model_id)
    up_cost, raw_usage = 0.0, None
    attempts, used_provider = [], None
    if spec:
        # 真实上游：多候选故障转移（429/5xx/超时自动切下一家），末尾可放移动云兜底
        # 用上游返回的真实 token + 缓存命中计费；失败不扣费、记错误日志
        try:
            result, used_spec, attempts = upstream_completion_multi(model_id, spec, msgs, body)
            reply, in_tok, out_tok, cache_read, cache_write, raw_usage = result
            used_provider = str(used_spec.get("provider") or used_spec.get("name") or "upstream")[:40]
        except Exception as e:
            err = (502, "upstream_error", str(e)[:300])
            record_error(key, model_id, err, rid, now)
            return None, err
        up_cost = upstream_cost(used_spec, in_tok, out_tok, cache_read, cache_write)
    else:
        reply, in_tok, out_tok = mock_completion(model_id, msgs)
        if len(msgs) >= 3:
            cache_read, cache_write = in_tok // 2, 0
        else:
            cache_read, cache_write = 0, in_tok // 10
    calc = compute_cost(model, in_tok, out_tok, cache_read, cache_write)
    layers = deduct_balance(payer["id"], gid, calc["charged"], now)
    if layers is None:
        err = (402, "insufficient_user_quota",
               ("Insufficient balance on the master account: this request costs ¥%.6f"
                if member else "Insufficient balance: this request costs ¥%.6f") % calc["charged"])
        record_error(key, model_id, err, rid, now)
        return None, err
    DB.execute("UPDATE api_keys SET spent=COALESCE(spent,0)+? WHERE id=?", (calc["charged"], key["id"]))
    dur_ms = max(1, int((time.time() - now) * 1000))
    client = str(body.get("client") or h.headers.get("X-Client-Name") or proto)[:40]
    stream_flag = 1 if body.get("stream") else 0
    DB.execute("""INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok,
                  key_id,group_id,cache_read,cache_write,list_cost,discount,charged,
                  layers,breakdown,client,dur_ms,stream,request_id,err,payer_id,member_email,
                  upstream_cost,via_upstream,upstream_usage)
                  VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,'',?,?,?,?,?)""",
               (uuid.uuid4().hex, now, key["user_id"], key["tail"], model_id,
                in_tok, out_tok, calc["charged"], key["id"], gid,
                cache_read, cache_write, calc["list_cost"], calc["pct"], calc["charged"],
                jdump(layers), jdump(calc["breakdown"]), client, dur_ms,
                stream_flag, rid, payer["id"], member["email"] if member else None,
                up_cost, 1 if spec else 0,
                jdump({"usage": raw_usage, "provider": used_provider, "attempts": attempts})
                if (raw_usage or attempts) else None))
    return {
        "rid": rid, "now": now, "model": model, "model_id": model_id, "gid": gid,
        "reply": reply, "in_tok": in_tok, "out_tok": out_tok,
        "cache_read": cache_read, "cache_write": cache_write,
        "calc": calc, "layers": layers, "proto": proto, "key": key,
        "via_upstream": bool(spec), "upstream_cost": up_cost, "raw_usage": raw_usage,
        "used_provider": used_provider, "attempts": attempts,
    }, None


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
    if a.lower().startswith("bearer "):
        return a[7:].strip()
    return ""


def api_error(msg, code="BAD_REQUEST"):
    return {"error": {"message": msg, "code": code}}


# ---------------------------------------------------------------- 参数解析
def parse_quota(v):
    if v in (None, ""):
        return None
    try:
        q = float(v)
    except (TypeError, ValueError):
        raise ValueError("消费封顶必须是不小于 0 的数字")
    if q < 0:
        raise ValueError("消费封顶必须是不小于 0 的数字")
    return round(q, 8)


def parse_expires(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt_ = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        raise ValueError("过期时间格式不正确")
    if dt_.tzinfo is None:
        dt_ = dt_.replace(tzinfo=CST)
    return dt_.timestamp()


def clean_allow_models(v, gid):
    if not v:
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            v = [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list):
        return None
    valid = {m["id"] for m in models_all() if m["group_id"] == gid}
    picked = [x for x in v if x in valid]
    return jdump(picked) if picked else None


# ---------------------------------------------------------------- 账户 / 余额业务
def grant_signup(uid, now=None):
    """注册赠送：¥8 新人体验券（仅标准分组，30 天有效）"""
    now = now or now_ts()
    DB.execute("""INSERT INTO plans(id,user_id,kind,name,total_credit,remaining,daily_allowance,
                  daily_used,daily_date,scope_group,valid_from,valid_until,active,created)
                  VALUES(?,?,?,?,?,?,NULL,0,NULL,?,?,?,1,?)""",
               ("pl_" + uuid.uuid4().hex[:10], uid, "voucher", "新人体验券",
                VOUCHER_BONUS, VOUCHER_BONUS, "standard", now, now + VOUCHER_DAYS * 86400, fmt_ts(now)))


def pay_commission(uid, oid, pay, now):
    """被推荐人产生已支付订单 → 给推荐人记一笔佣金（比例 = 推荐人当前等级）。"""
    u = DB.one("SELECT referred_by FROM users WHERE id=?", (uid,))
    if not u or not u.get("referred_by"):
        return None
    pid = u["referred_by"]
    partner = DB.one("SELECT id, status, commission_balance FROM users WHERE id=? AND partner=1", (pid,))
    if not partner or partner["status"] != "active" or pid == uid:
        return None
    cnt = DB.one("""SELECT COUNT(DISTINCT b.id) AS c FROM users b
                    WHERE b.referred_by=? AND EXISTS (
                      SELECT 1 FROM orders o WHERE o.user_id=b.id AND o.status='paid' AND o.pay>0)""",
                 (pid,))["c"]
    rate = level_for(cnt)["rate"]
    amt = round(float(pay) * rate, 4)
    if amt <= 0:
        return None
    DB.execute("""INSERT INTO commissions(id,partner_id,buyer_id,order_id,order_pay,rate,amount,created)
                  VALUES(?,?,?,?,?,?,?,?)""",
               ("cm_" + uuid.uuid4().hex[:10], pid, uid, oid, pay, rate, amt, now))
    DB.execute("""UPDATE users SET commission_balance=COALESCE(commission_balance,0)+?,
                               total_commission=COALESCE(total_commission,0)+? WHERE id=?""",
               (amt, amt, pid))
    return amt


def perform_topup(uid, product, amount=None, method="alipay"):
    """扫码支付下单并即时到账（钱包 / 7天卡 / 月卡）。子账户禁止充值/买套餐。"""
    ensure_not_sub(uid)
    if method not in TOPUP_METHODS:
        raise ValueError("不支持的支付方式")
    now = now_ts()
    if product == "wallet":
        try:
            amt = round(float(amount), 2)
        except (TypeError, ValueError):
            raise ValueError("充值金额不正确")
        if amt < 1 or amt > 100000:
            raise ValueError("充值金额需在 1 ~ 100000 元之间")
        kind, name, pay, credit, days, daily = "wallet", "钱包充值", amt, amt, 0, None
    else:
        p = PRODUCTS.get(product)
        if not p:
            raise ValueError("未知商品")
        kind, name, pay, credit = p["kind"], p["name"], p["price"], p["credit"]
        days, daily = p["days"], p["daily"]
    oid = "ORD" + str(DB.next_seq()).zfill(4)
    DB.execute("""INSERT INTO orders(id,user_id,kind,name,pay,credit,method,status,created,paid_at,invoiced)
                  VALUES(?,?,?,?,?,?,?,'paid',?,?,0)""",
               (oid, uid, kind, name, pay, credit, method, now, now))
    if kind == "wallet":
        DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?", (credit, uid))
    else:
        DB.execute("""INSERT INTO plans(id,user_id,kind,name,total_credit,remaining,daily_allowance,
                      daily_used,daily_date,scope_group,valid_from,valid_until,active,created)
                      VALUES(?,?,?,?,?,?,?,0,NULL,NULL,?,?,1,?)""",
                   ("pl_" + uuid.uuid4().hex[:10], uid, kind, name, credit, credit, daily,
                    now, now + days * 86400, fmt_ts(now)))
    pay_commission(uid, oid, pay, now)
    u = DB.one("SELECT balance FROM users WHERE id=?", (uid,))
    return {"ok": True,
            "order": {"id": oid, "name": name, "pay": pay, "credit": credit,
                      "method": method, "status": "paid", "created": now},
            "balance": round(u["balance"] or 0, 4)}


def usage_public(r):
    d = dict(r)
    d["breakdown"] = jload(r.get("breakdown"), [])
    d["layers"] = jload(r.get("layers"), [])
    return d


def dashboard_payload(uid, user, sub, rows, models, groups):
    """数据看板指标：陪伴天数 / 连续活跃 / 近 7 天用量成本 / 使用类型 / 模型分布 / 缓存价值。
    全部由 usage 行实时汇总，不落额外表。调用方需持 LOCK。"""
    now_dt = cst_now()
    today0 = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    start7 = (today0 - timedelta(days=6)).timestamp()
    ok_rows = [r for r in rows if r.get("ok")]
    attempts = len(rows)
    okc = len(ok_rows)

    days_with_us = 1
    try:
        cd = datetime.strptime(str(user.get("created") or "")[:16], "%Y-%m-%d %H:%M").replace(tzinfo=CST)
        days_with_us = max(1, (now_dt.date() - cd.date()).days + 1)
    except Exception:
        pass

    def daykey(ts):
        return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d")

    act_set = {daykey(r["ts"]) for r in ok_rows if r.get("ts")}
    d = now_dt.date()
    if d.isoformat() not in act_set and (d - timedelta(days=1)).isoformat() not in act_set:
        streak = 0
    else:
        cur = d if d.isoformat() in act_set else (d - timedelta(days=1))
        streak = 0
        while cur.isoformat() in act_set:
            streak += 1
            cur = cur - timedelta(days=1)

    day_list = [(today0 - timedelta(days=6 - i)).date().isoformat() for i in range(7)]
    day_calls = {x: 0 for x in day_list}
    for r in ok_rows:
        k = daykey(r["ts"]) if r.get("ts") else ""
        if k in day_calls:
            day_calls[k] += 1
    activity = [{"date": x, "calls": day_calls[x]} for x in day_list]

    r7 = [r for r in ok_rows if (r.get("ts") or 0) >= start7]
    err7 = sum(1 for r in rows if not r.get("ok") and (r.get("ts") or 0) >= start7)
    req7 = len(r7)
    tok_all = sum((r["in_tok"] or 0) + (r["out_tok"] or 0) for r in ok_rows)
    cost7 = round(sum(r["charged"] or 0 for r in r7), 8)
    list7 = round(sum(r["list_cost"] or 0 for r in r7), 8)
    savings7 = round(max(0.0, list7 - cost7), 8)

    m_by_id = {m["id"]: m for m in models}
    g_pct = {g["id"]: g.get("pct") or 0 for g in groups}
    cache_val = 0.0
    for r in r7:
        cr = r.get("cache_read") or 0
        if not cr:
            continue
        m = m_by_id.get(r.get("model"))
        if not m:
            continue
        pct = g_pct.get(r.get("group_id") or m.get("group_id"), m.get("pct") or 0)
        diff = (m.get("list_in") or 0) - (m.get("list_cache_read") or 0)
        if diff > 0:
            cache_val += cr * diff * pct / 1e6
    cache_val7 = round(cache_val, 8)

    # 模型调用分布（全部成功调用，Top 5）
    mcnt = {}
    for r in ok_rows:
        mid = r.get("model") or "unknown"
        mcnt[mid] = mcnt.get(mid, 0) + 1
    top = sorted(mcnt.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    model_top = [{"id": mid, "name": (m_by_id.get(mid) or {}).get("name") or mid,
                  "calls": c, "share": round(c / okc, 4) if okc else 0}
                 for mid, c in top]

    # 活跃度排名（按付费账号归并；前 N%）
    ranked = DB.query("SELECT user_id, payer_id FROM usage WHERE ok=1 AND ts>=?", (start7,))
    owner_counts = {}
    for r in ranked:
        o = r.get("payer_id") or r.get("user_id")
        owner_counts[o] = owner_counts.get(o, 0) + 1
    mine = req7
    pct_rank = None
    total_owners = len(owner_counts)
    if mine > 0 and total_owners > 0:
        more = sum(1 for v in owner_counts.values() if v > mine)
        pct_rank = max(1, min(100, ((more + 1) * 100 + total_owners - 1) // total_owners))

    out_tok7 = sum(r["out_tok"] or 0 for r in r7)
    avg_total = (sum((r["in_tok"] or 0) + (r["out_tok"] or 0) for r in r7) / req7) if req7 else 0
    avg_out = (out_tok7 / req7) if req7 else 0
    if req7 == 0:
        persona = {"key": "new", "title": "新手上路",
                   "desc": "还没有成功的调用记录。创建 API Key 发起第一次请求，这里就会生成你的使用画像。"}
    elif avg_total >= 4000:
        persona = {"key": "deep", "title": "深度推理者",
                   "desc": "你的单次请求通常携带更长的上下文和输出，更偏复杂任务与工程级推理。"}
    elif avg_out >= 800:
        persona = {"key": "writer", "title": "内容产出者",
                   "desc": "单次输出偏长，常见于写作、总结与代码生成这类重产出的任务。"}
    elif avg_total < 300:
        persona = {"key": "light", "title": "轻量问答者",
                   "desc": "单次请求短小精悍，主要是问答与快速查询，响应快、成本低。"}
    else:
        persona = {"key": "balanced", "title": "均衡使用者",
                   "desc": "上下文与输出比较均衡，日常问答和轻量开发都能覆盖。"}

    return {
        "days_with_us": days_with_us,
        "streak": streak,
        "active_7d": sum(1 for x in day_list if day_calls[x] > 0),
        "activity": activity,
        "req_total": okc,
        "attempts": attempts,
        "success_rate": round(okc / attempts, 4) if attempts else None,
        "req_7d": req7,
        "err_7d": err7,
        "tok_total": tok_all,
        "cost_7d": cost7,
        "list_7d": list7,
        "savings_7d": savings7,
        "cache_value_7d": cache_val7,
        "percentile": pct_rank,
        "active_accounts": total_owners,
        "persona": persona,
        "milestones": [{"days": n, "done": streak >= n} for n in (5, 10, 15)],
        "model_top": model_top,
        "models_count": len(models),
        "groups_count": len(groups),
    }


def overview_payload(uid):
    with LOCK:
        u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
        sub = bool(u.get("parent_id"))
        payer_id = u["parent_id"] if sub else uid
        payer = DB.one("SELECT balance, status, email FROM users WHERE id=?", (payer_id,)) or {"balance": 0}
        where, args = usage_scope(uid, sub)
        rows = DB.query("""SELECT COALESCE(charged, cost, 0) AS charged,
                                  COALESCE(list_cost, COALESCE(charged, cost, 0)) AS list_cost,
                                  COALESCE(cache_read, 0) AS cache_read,
                                  COALESCE(in_tok, 0) AS in_tok, COALESCE(out_tok, 0) AS out_tok, ok,
                                  ts, model, group_id
                           FROM usage WHERE """ + where, tuple(args))
        plans = plans_active(payer_id)
        nkeys = DB.one("""SELECT COUNT(*) AS c FROM api_keys WHERE user_id=?
                          AND revoked=0 AND COALESCE(enabled,1)=1""", (uid,))["c"]
        norders = DB.one("SELECT COUNT(*) AS c FROM orders WHERE user_id=? AND status='paid'", (uid,))["c"]
        mspent = member_spent(uid) if sub else None
        ms = models_all()
        gs = groups_all()
        dash = dashboard_payload(uid, u, sub, rows, ms, gs)
    ok_rows = [r for r in rows if r["ok"]]
    total_cost = sum(r["charged"] or 0 for r in ok_rows)
    list_total = sum(r["list_cost"] or 0 for r in ok_rows)
    return {
        "balance": round(payer["balance"] or 0, 8),
        "deduct_order": u["deduct_order"] or "benefits_first",
        "sub": ({"parent_email": payer.get("email"),
                 "spend_cap": u.get("spend_cap"), "spent": mspent} if sub else None),
        "is_sub": sub,
        "sub_enabled": bool(u.get("sub_enabled")),
        "total_calls": len(rows), "ok_calls": len(ok_rows),
        "total_cost": round(total_cost, 8),
        "list_cost": round(list_total, 8),
        "savings": round(list_total - total_cost, 8),
        "cache_tokens": sum(r["cache_read"] or 0 for r in ok_rows),
        "active_keys": nkeys,
        "paid_orders": norders,
        "dash": dash,
        "plans": plans,
        "groups": groups_all(),
        "models": [model_public(m) for m in models_all()],
        "products": PRODUCTS,
        "methods": METHOD_NAMES,
    }


# ---------------------------------------------------------------- 路由
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_OPTIONS(self):
        send(self, 204, b"")

    def do_GET(self):
        self._rid = "req_" + uuid.uuid4().hex[:20]
        p = urlparse(self.path)
        path, q = p.path, parse_qs(p.query)

        # 静态页面
        if path in ("/", "/index.html"):
            return serve_file(self, "index.html")
        if path in ("/console", "/console.html"):
            return serve_file(self, "console.html")
        if path in ("/login", "/login.html"):
            return serve_file(self, "login.html")
        # P4 公开页面
        if path in ("/pricing", "/pricing.html"):
            return serve_file(self, "pricing.html")
        if path in ("/docs", "/docs.html", "/help"):
            return serve_file(self, "docs.html")
        if path in ("/speedtest", "/speedtest.html"):
            return serve_file(self, "speedtest.html")
        if path in ("/privacy-policy", "/privacy.html"):
            return serve_file(self, "privacy.html")
        if path in ("/refund-policy", "/refund.html"):
            return serve_file(self, "refund.html")
        if path in ("/user-agreement", "/terms.html"):
            return serve_file(self, "terms.html")
        if path == "/app.js":
            return serve_file(self, "app.js")
        if path == "/health":
            return send(self, 200, {"ok": True, "mode": DB.mode, "auth": True, "ts": now_ts()})

        # ---- 备份导出
        if path == "/api/backup/export":
            expect = os.environ.get("BACKUP_TOKEN", "gw-backup-2026-claw")
            got = q.get("token", [""])[0]
            if got != expect:
                return send(self, 401, {"error": {"message": "备份密钥错误", "code": "BAD_TOKEN"}})
            with LOCK:
                tables = {}
                for t in ALL_TABLES:
                    try:
                        tables[t] = DB.query("SELECT * FROM %s" % t)
                    except Exception:
                        tables[t] = []
                return send(self, 200, {"ok": True,
                    "meta": {"mode": DB.mode, "ts": now_ts(),
                             "backup_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "source": "线上站点（API导出）"},
                    "tables": tables})

        # ---- OpenAI 兼容：模型列表（API Key 鉴权）
        if path == "/v1/models":
            with LOCK:
                key, err = check_key(bearer(self), client_ip(self))
                if err:
                    return send_err(self, err)
                data = []
                for m in models_for_key(key):
                    pub = model_public(m)
                    data.append({"id": pub["id"], "object": "model", "owned_by": pub["vendor"],
                                 "group": pub["group_id"], "price_in": pub["price_in"],
                                 "price_out": pub["price_out"], "list_in": pub["list_in"],
                                 "list_out": pub["list_out"]})
            return send(self, 200, {"object": "list", "data": data})

        # P5 用户名查重（公开）
        if path == "/api/user/check_username":
            from urllib.parse import unquote
            name = unquote(q.get("username", [""])[0]).strip().lower()
            if not name:
                return send(self, 400, api_error("缺少 username", "BAD_PARAM"))
            with LOCK:
                taken = DB.one("SELECT id FROM users WHERE lower(username)=? OR lower(email)=?", (name, name))
            return send(self, 200, {"available": not bool(taken), "username": name})

        # P4 公开定价页数据（7 分组双价，无需登录）
        if path == "/api/pricing":
            return send(self, 200, {"groups": PRICING_GROUPS,
                                    "currency": "CNY", "unit": "元 / 百万 token",
                                    "source": "REA 逆向 heyroute.ai 定价结构"})

        # 落地页公开拉价目（无登录）
        if path == "/api/overview" and not auth_user(self):
            with LOCK:
                return send(self, 200, {"public": True,
                                        "models": [model_public(m) for m in models_all()]})

        # 余额查询 API（API Key 鉴权，须放在登录守卫之前）
        if path in ("/v1/dashboard/billing/subscription", "/v1/dashboard/billing/usage",
                    "/api/usage/token/"):
            with LOCK:
                key, err = check_key(bearer(self), client_ip(self))
                if err:
                    return send_err(self, err)
                u = DB.one("SELECT * FROM users WHERE id=?", (key["user_id"],))
                payer_id = u.get("parent_id") or u["id"]
                payer = DB.one("SELECT balance FROM users WHERE id=?", (payer_id,)) or {"balance": 0}
                rows = DB.query("""SELECT COALESCE(charged,cost,0) AS charged, ts FROM usage
                                   WHERE user_id=? OR payer_id=?""", (u["id"], payer_id))
                total = round(sum(r["charged"] or 0 for r in rows), 8)
                today0 = cst_now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                today = round(sum(r["charged"] or 0 for r in rows if (r["ts"] or 0) >= today0), 8)
            if path == "/v1/dashboard/billing/subscription":
                return send(self, 200, {"object": "billing_subscription", "has_payment_method": True,
                    "canceled": False, "cancel_at_period_end": False,
                    "soft_limit_usd": round(payer["balance"] or 0, 2),
                    "hard_limit_usd": round(payer["balance"] or 0, 2),
                    "system_hard_limit_usd": round(payer["balance"] or 0, 2),
                    "access_until": 0, "plan": {"title": "Model Gateway", "id": "gw"}})
            if path == "/v1/dashboard/billing/usage":
                return send(self, 200, {"object": "list", "total_usage": round(total * 100, 2),
                    "data": [{"type": "usage", "amount": round(today * 100, 2),
                              "timestamp": int(now_ts())}]})
            return send(self, 200, {"success": True, "message": "", "data": {
                "total_usage": round(total, 8), "today_usage": round(today, 8),
                "balance": round(payer["balance"] or 0, 8)}})

        user = auth_user(self)
        if not user:
            return send(self, 401, {"error": {"message": "未登录或登录已过期", "code": "UNAUTHORIZED"}})
        uid = user["id"]
        is_sub = bool(user.get("parent_id"))

        if path == "/api/auth/me":
            with LOCK:
                payer, member = billing_context(uid)
            return send(self, 200, {"user": {"id": uid, "email": user["email"],
                                             "balance": round((payer or {}).get("balance") or 0, 8),
                                             "deduct_order": user.get("deduct_order") or "benefits_first",
                                             "is_sub": bool(member),
                                             "parent_email": (payer or {}).get("email") if member else None}})

        # ---- P7 企业版 / 运营层通用记录
        if path in ("/api/enterprise/customers", "/api/enterprise/credits", "/api/enterprise/logs",
                    "/api/enterprise/usage", "/api/enterprise/bills", "/api/enterprise/quote",
                    "/api/analytics", "/api/marketing/dashboard", "/api/agent-ops",
                    "/api/deployment", "/api/edge-pool", "/api/service-status",
                    "/api/support/admin/conversations"):
            tmap = {"/api/enterprise/customers":"customer", "/api/enterprise/credits":"enterprise_credit",
                    "/api/enterprise/logs":"enterprise_log", "/api/enterprise/usage":"enterprise_usage",
                    "/api/enterprise/bills":"enterprise_bill", "/api/enterprise/quote":"quote",
                    "/api/analytics":"analytics", "/api/marketing/dashboard":"marketing",
                    "/api/agent-ops":"agent_ops", "/api/deployment":"deployment",
                    "/api/edge-pool":"edge_pool", "/api/service-status":"service_status",
                    "/api/support/admin/conversations":"support_conv"}
            typ = tmap[path]
            with LOCK:
                rows = DB.query("SELECT id,type,title,payload,status,created FROM ops_records WHERE user_id=? AND type=? ORDER BY created DESC LIMIT 200",(uid,typ))
            items=[]
            for r in rows:
                d=dict(r); d["payload"]=jload(d.get("payload"),{}); items.append(d)
            stat = None
            if typ in ("analytics","marketing","enterprise_usage"):
                stat = {"total_calls": sum((x["payload"] or {}).get("calls",0) for x in items),
                        "total_cost": round(sum((x["payload"] or {}).get("cost",0) for x in items),8),
                        "records": len(items)}
            return send(self, 200, {"type":typ, "items":items, "stats":stat})

        # ---- P6 渠道深度：路由 / 上游 / Key 池
        if path == "/api/channel/routing":
            with LOCK:
                rows = DB.query("SELECT id,name,match_model,upstream_id,enabled,priority,created FROM channel_routes WHERE user_id=? ORDER BY priority DESC,created DESC",(uid,))
            return send(self, 200, {"routes": [dict(r) for r in rows]})
        if path == "/api/channel/upstream":
            with LOCK:
                rows = DB.query("SELECT id,name,base_url,group_id,status,latency_ms,created FROM upstreams WHERE user_id=? ORDER BY created DESC",(uid,))
            return send(self, 200, {"upstreams": [dict(r) for r in rows]})
        if path == "/api/channel/key-pools":
            with LOCK:
                rows = DB.query("SELECT * FROM key_pools WHERE user_id=? ORDER BY created DESC",(uid,))
            return send(self, 200, {"pools": [dict(r) for r in rows]})
        # ---- P6 钱包：人民币 / 应收 / 授信
        if path == "/api/rmb-wallet":
            with LOCK:
                w = DB.one("SELECT balance,frozen,updated FROM rmb_wallet WHERE user_id=?",(uid,)) or {"balance":0,"frozen":0,"updated":None}
            return send(self, 200, {"wallet": w})
        if path == "/api/receivables":
            with LOCK:
                rows = DB.query("SELECT * FROM receivables WHERE user_id=? ORDER BY created DESC",(uid,))
            return send(self, 200, {"receivables": [dict(r) for r in rows]})
        if path == "/api/credit-grants":
            with LOCK:
                given = DB.query("SELECT * FROM credit_grants WHERE from_user=? ORDER BY created DESC",(uid,))
                got = DB.query("SELECT * FROM credit_grants WHERE to_user=? ORDER BY created DESC",(uid,))
            return send(self, 200, {"granted": [dict(r) for r in given], "received": [dict(r) for r in got]})

        # ---- P5 站内消息
        if path == "/api/inbox":
            with LOCK:
                rows = DB.query("""SELECT id,kind,title,body,read,ref,created FROM inbox
                                   WHERE user_id=? ORDER BY created DESC LIMIT 100""", (uid,))
                unread = DB.one("SELECT COUNT(*) AS c FROM inbox WHERE user_id=? AND read=0", (uid,))["c"]
            return send(self, 200, {"messages": [dict(r) for r in rows], "unread": unread})

        if path == "/api/inbox/unread-count":
            with LOCK:
                n = DB.one("SELECT COUNT(*) AS c FROM inbox WHERE user_id=? AND read=0", (uid,))["c"]
            return send(self, 200, {"unread": n})

        # ---- P5 邮件通知分类偏好
        if path == "/api/user/self/notify-email-categories":
            with LOCK:
                rows = DB.query("SELECT category,enabled FROM notify_prefs WHERE user_id=?", (uid,))
            prefs = {r["category"]: bool(r["enabled"]) for r in rows}
            for c in NOTIFY_CATEGORIES:
                prefs.setdefault(c, True)
            return send(self, 200, {"categories": NOTIFY_CATEGORIES, "prefs": prefs})

        if path == "/api/overview":
            return send(self, 200, overview_payload(uid))

        if path == "/api/catalog":
            return send(self, 200, {"groups": groups_all(),
                                    "models": [model_public(m) for m in models_all()]})

        if path == "/api/keys":
            with LOCK:
                rows = DB.query("""SELECT k.id, k.name, k.tail, k.created, k.revoked, k.enabled,
                                          k.group_id, k.allow_models, k.ip_allow, k.quota, k.spent,
                                          k.expires, g.name AS group_name, g.pct AS pct
                                   FROM api_keys k LEFT JOIN groups g ON g.id=k.group_id
                                   WHERE k.user_id=? ORDER BY k.created DESC""", (uid,))
            out = []
            now = now_ts()
            for r in rows:
                d = dict(r)
                d["allow_models"] = jload(r.get("allow_models"), []) or []
                d["spent"] = round(r.get("spent") or 0, 6)
                d["enabled"] = r.get("enabled") if r.get("enabled") is not None else 1
                if r.get("revoked"):
                    d["status"], d["status_text"] = "revoked", "已吊销"
                elif not d["enabled"]:
                    d["status"], d["status_text"] = "disabled", "已停用"
                elif r.get("expires") and now > r["expires"]:
                    d["status"], d["status_text"] = "expired", "已过期"
                else:
                    d["status"], d["status_text"] = "active", "生效"
                out.append(d)
            return send(self, 200, {"keys": out})

        if path == "/api/usage":
            try:
                days = max(1, min(365, int(q.get("days", ["30"])[0])))
            except ValueError:
                days = 30
            since = now_ts() - days * 86400
            where, args = usage_scope(uid, is_sub, "u")
            with LOCK:
                rows = DB.query("""SELECT u.*, k.name AS key_name FROM usage u
                                   LEFT JOIN api_keys k ON k.id=u.key_id
                                   WHERE """ + where + """ AND u.ts>=?
                                   ORDER BY u.ts DESC LIMIT 300""",
                                tuple(args) + (since,))
            return send(self, 200, {"usage": [usage_public(r) for r in rows]})

        if path == "/api/usage/daily":
            try:
                days = max(1, min(90, int(q.get("days", ["7"])[0])))
            except ValueError:
                days = 7
            start_dt = cst_now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
            since = start_dt.timestamp()
            where, args = usage_scope(uid, is_sub, "u")
            with LOCK:
                rows = DB.query("""SELECT u.ts, u.key_id, u.key_tail, u.in_tok, u.out_tok,
                                          COALESCE(u.charged, u.cost, 0) AS charged, u.ok,
                                          k.name AS key_name, u.member_email
                                   FROM usage u LEFT JOIN api_keys k ON k.id=u.key_id
                                   WHERE """ + where + """ AND u.ts>=? AND u.ok=1 ORDER BY u.ts ASC""",
                                tuple(args) + (since,))
                w2, a2 = usage_scope(uid, is_sub, "usage")
                recent = DB.query("SELECT in_tok, out_tok FROM usage WHERE " + w2 + " AND ts>? AND ok=1",
                                  tuple(a2) + (now_ts() - 60,))
            day_list = [(start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
            byday = {d: {"total": 0.0, "by_key": {}} for d in day_list}
            keys_meta = {}
            for r in rows:
                d = datetime.fromtimestamp(r["ts"], CST).strftime("%Y-%m-%d")
                if d not in byday:
                    continue
                amt = r["charged"] or 0.0
                kid = r["key_id"] or ("tail:" + (r["key_tail"] or ""))
                kname = r["key_name"] or ("Key····" + (r["key_tail"] or ""))
                if r.get("member_email"):
                    kname = r["member_email"].split("@")[0] + " · " + kname
                byday[d]["total"] += amt
                bk = byday[d]["by_key"]
                if kid not in bk:
                    bk[kid] = {"key_id": kid, "key_name": kname, "tail": r["key_tail"] or "", "amount": 0.0}
                bk[kid]["amount"] += amt
                keys_meta[kid] = {"key_id": kid, "key_name": kname, "tail": r["key_tail"] or ""}
            out_days = []
            for d in day_list:
                x = byday[d]
                out_days.append({"date": d, "total": round(x["total"], 8),
                                 "by_key": sorted([dict(v, amount=round(v["amount"], 8))
                                                   for v in x["by_key"].values()],
                                                  key=lambda z: -z["amount"])})
            rpm = len(recent)
            tpm = sum((r["in_tok"] or 0) + (r["out_tok"] or 0) for r in recent)
            return send(self, 200, {"days": out_days, "keys": list(keys_meta.values()),
                                    "rpm": rpm, "tpm": tpm})

        if path == "/api/logs":
            typ = q.get("type", ["all"])[0]
            items = []
            with LOCK:
                if typ in ("all", "consume", "error"):
                    where, args = usage_scope(uid, is_sub, "u")
                    rows = DB.query("""SELECT u.*, k.name AS key_name FROM usage u
                                       LEFT JOIN api_keys k ON k.id=u.key_id
                                       WHERE """ + where + """ ORDER BY u.ts DESC LIMIT 200""", tuple(args))
                    for r in rows:
                        if typ == "consume" and not r["ok"]:
                            continue
                        if typ == "error" and r["ok"]:
                            continue
                        d = usage_public(r)
                        d["type"] = "consume" if r["ok"] else "error"
                        items.append(d)
                if typ in ("all", "topup"):
                    for o in DB.query("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 100", (uid,)):
                        items.append({"type": "topup", "id": o["id"], "ts": o["created"],
                                      "name": o["name"], "pay": o["pay"], "credit": o["credit"],
                                      "method": o["method"], "status": o["status"],
                                      "kind": o["kind"], "invoiced": o["invoiced"]})
                if typ in ("all", "redeem"):
                    for x in DB.query("""SELECT r.id, r.created, r.code, r.kind, r.value
                                         FROM redeem_logs r WHERE r.user_id=? ORDER BY r.created DESC LIMIT 100""", (uid,)):
                        items.append({"type": "redeem", "ts": x["created"], "code": x["code"],
                                      "kind": x["kind"], "value": x["value"]})
            items.sort(key=lambda x: x.get("ts") or 0, reverse=True)
            return send(self, 200, {"logs": items[:200]})

        if path == "/api/plans":
            with LOCK:
                payer, _m = billing_context(uid)
            return send(self, 200, {"plans": plans_active((payer or {}).get("id") or uid)})

        if path == "/api/orders":
            with LOCK:
                rows = DB.query("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 200", (uid,))
            return send(self, 200, {"orders": rows})

        if path == "/api/invoices":
            with LOCK:
                rows = DB.query("SELECT * FROM invoices WHERE user_id=? ORDER BY created DESC LIMIT 100", (uid,))
            for r in rows:
                r["order_ids"] = jload(r.get("order_ids"), [])
            return send(self, 200, {"invoices": rows})

        if path == "/api/tickets":
            with LOCK:
                rows = DB.query("""SELECT t.id, t.title, t.status, t.created, t.category, t.priority,
                                          t.updated, t.closed_at,
                                          (SELECT COUNT(*) FROM ticket_messages m WHERE m.ticket_id=t.id) AS msg_count,
                                          (SELECT body FROM ticket_messages m WHERE m.ticket_id=t.id
                                           ORDER BY m.created ASC LIMIT 1) AS snippet
                                   FROM tickets t WHERE t.user_id=?
                                   ORDER BY COALESCE(t.updated, 0) DESC, t.created DESC""", (uid,))
            return send(self, 200, {"tickets": [dict(r, snippet=(r.get("snippet") or "")[:90]) for r in rows],
                                    "categories": TICKET_CATEGORIES, "priorities": TICKET_PRIORITIES})

        if path == "/api/ticket":
            tid = q.get("id", [""])[0]
            with LOCK:
                t = DB.one("SELECT * FROM tickets WHERE id=? AND user_id=?", (tid, uid))
                if not t:
                    return send(self, 404, api_error("工单不存在", "NOT_FOUND"))
                msgs = DB.query("SELECT id, sender, body, created, email_sent, email_note FROM ticket_messages WHERE ticket_id=? ORDER BY created ASC", (tid,))
            return send(self, 200, {"ticket": dict(t), "messages": msgs})

        if path == "/api/sub":
            with LOCK:
                u = DB.one("SELECT sub_enabled FROM users WHERE id=?", (uid,))
                invites = DB.query("""SELECT id, token, name, max_uses, used, expires, active, created
                                      FROM sub_invites WHERE owner_id=? ORDER BY created DESC LIMIT 100""", (uid,))
                mems = DB.query("SELECT id, email, status, spend_cap, created FROM users WHERE parent_id=? ORDER BY created DESC", (uid,))
                for m in mems:
                    m["spent"] = member_spent(m["id"])
                    m["keys"] = DB.one("""SELECT COUNT(*) AS c FROM api_keys WHERE user_id=?
                                          AND revoked=0 AND COALESCE(enabled,1)=1""", (m["id"],))["c"]
                    m["spend_cap"] = m.get("spend_cap")
            now = now_ts()
            host = self.headers.get("Host") or ("127.0.0.1:%d" % PORT_GUESS)
            base = "http://" + host
            for iv in invites:
                iv["link"] = base + "/login?invite=" + iv["token"]
                iv["status"] = ("已撤销" if not iv.get("active") else
                                "已用完" if (iv["used"] or 0) >= (iv["max_uses"] or 0) else
                                "已过期" if (iv.get("expires") and iv["expires"] < now) else "有效")
            return send(self, 200, {"sub_enabled": bool(u and u.get("sub_enabled")),
                                    "invites": invites, "members": mems,
                                    "is_sub": is_sub})

        if path == "/api/referral":
            with LOCK:
                u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
                stats = referral_stats(uid)
                payouts = DB.query("SELECT * FROM payouts WHERE user_id=? ORDER BY created DESC LIMIT 100", (uid,))
            host = self.headers.get("Host") or ("127.0.0.1:%d" % PORT_GUESS)
            code = (u or {}).get("referral_code")
            return send(self, 200, {"partner": bool(u and u.get("partner")),
                                    "code": code, "link": (("http://" + host + "/login?ref=" + code) if code else None),
                                    "stats": stats, "payouts": payouts, "is_sub": is_sub})

        if path == "/api/checkin":
            today = cst_today()
            with LOCK:
                hist = DB.query("SELECT date, amount, streak FROM checkins WHERE user_id=? ORDER BY date DESC LIMIT 31", (uid,))
            done = any(h["date"] == today for h in hist)
            yday = (cst_now().date() - timedelta(days=1)).strftime("%Y-%m-%d")
            streak = hist[0]["streak"] if (hist and hist[0]["date"] in (today, yday)) else 0
            return send(self, 200, {"checked_today": done, "streak": streak,
                                    "history": hist, "base": CHECKIN_BASE,
                                    "week_bonus": CHECKIN_WEEK_BONUS, "is_sub": is_sub})


        return send(self, 404, {"error": "not found"})

    def do_POST(self):
        self._rid = "req_" + uuid.uuid4().hex[:20]
        p = urlparse(self.path)
        path = p.path
        body = read_json(self)

        # ---------------- P5 注册验证码挑战 / 校验（无需登录）
        if path == "/api/registration-captcha/challenge":
            import random
            a, b = random.randint(2, 9), random.randint(2, 9)
            cid = "cap_" + uuid.uuid4().hex[:12]
            with LOCK:
                DB.execute("INSERT INTO captchas(id,challenge,answer,used,expires,created) VALUES(?,?,?,0,?,?)",
                           (cid, "%d + %d" % (a, b), str(a + b), now_ts() + 300, now_ts()))
            return send(self, 200, {"challenge_id": cid, "question": "%d + %d = ?" % (a, b),
                                    "expires_in": 300, "notice": "本地演示验证码：请计算题目答案"})

        if path == "/api/registration-captcha/verify":
            cid = str(body.get("challenge_id") or "")
            ans = str(body.get("answer") or "").strip()
            with LOCK:
                row = DB.one("SELECT * FROM captchas WHERE id=?", (cid,))
                if not row or row["expires"] < now_ts() or row["answer"] != ans:
                    return send(self, 400, api_error("验证码错误或已过期", "CAPTCHA_INVALID"))
            return send(self, 200, {"ok": True, "captcha_token": "ok:" + cid})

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
            invite_tok = str(body.get("invite") or "").strip()
            ref_code = str(body.get("ref") or "").strip().upper()
            username = str(body.get("username") or "").strip().lower()[:32]
            cap_tok = str(body.get("captcha_token") or "").strip()
            if cap_tok.startswith("ok:"):
                with LOCK:
                    crow = DB.one("SELECT * FROM captchas WHERE id=?", (cap_tok[3:],))
                    if not crow or crow["used"] or crow["expires"] < now_ts():
                        return send(self, 400, api_error("验证码已失效", "CAPTCHA_INVALID"))
                with LOCK:
                    DB.execute("UPDATE captchas SET used=1 WHERE id=?", (cap_tok[3:],))
            now = now_ts()
            with LOCK:
                if DB.one("SELECT id FROM users WHERE email=?", (email,)):
                    return send(self, 409, {"error": {"message": "该邮箱已注册", "code": "DUPLICATE"}})
                if username and DB.one("SELECT id FROM users WHERE lower(username)=?", (username,)):
                    return send(self, 409, api_error("用户名已被占用", "USERNAME_TAKEN"))
                parent_id = None
                referred_by = None
                notice = SIGNUP_NOTICE
                if invite_tok:
                    iv = DB.one("SELECT * FROM sub_invites WHERE token=?", (invite_tok,))
                    if (not iv or not iv.get("active")
                            or (iv["max_uses"] is not None and (iv["used"] or 0) >= iv["max_uses"])
                            or (iv.get("expires") and iv["expires"] < now)):
                        return send(self, 400, api_error("邀请链接无效或已失效", "INVITE_INVALID"))
                    owner = DB.one("SELECT id, sub_enabled, status FROM users WHERE id=?", (iv["owner_id"],))
                    if not owner or not owner.get("sub_enabled") or owner["status"] != "active":
                        return send(self, 400, api_error("主账号未开启子账户功能或已被冻结", "INVITE_INVALID"))
                    parent_id = owner["id"]
                elif ref_code:
                    p = DB.one("SELECT id, status FROM users WHERE referral_code=?", (ref_code,))
                    if p and p["status"] == "active":
                        referred_by = p["id"]
                uid = "u_" + uuid.uuid4().hex[:12]
                salt, ph = hash_pw(pw)
                if parent_id:
                    DB.execute("""INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order,parent_id,is_sub)
                                  VALUES(?,?,?,?,?,?,'active','benefits_first',?,1)""",
                               (uid, email, ph, salt, 0.0, fmt_ts(now), parent_id))
                    DB.execute("UPDATE sub_invites SET used=COALESCE(used,0)+1 WHERE token=?", (invite_tok,))
                    notice = "已通过邀请加入团队子账户：由主账号统一付费；子账户不能充值 / 买套餐 / 兑换 / 参与推广"
                else:
                    DB.execute("""INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order,referred_by)
                                  VALUES(?,?,?,?,?,?,'active','benefits_first',?)""",
                               (uid, email, ph, salt, SIGNUP_BONUS, fmt_ts(now), referred_by))
                    grant_signup(uid)
                token = "sess-" + uuid.uuid4().hex
                DB.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)",
                           (token, uid, now))
                if username:
                    DB.execute("UPDATE users SET username=? WHERE id=?", (username, uid))
                DB.execute("""INSERT INTO inbox(id,user_id,kind,title,body,read,created)
                              VALUES(?,?,?,?,?,0,?)""",
                           ("in_" + uuid.uuid4().hex[:12], uid, "welcome", "欢迎使用模型网关",
                            "你的账号已开通，赠送 ¥88 体验金和 ¥8 新人体验券。创建 API Key 即可开始调用。", now))
            return send(self, 200, {"ok": True, "token": token,
                "user": {"id": uid, "email": email, "balance": 0.0 if parent_id else SIGNUP_BONUS,
                         "is_sub": bool(parent_id)},
                "notice": notice})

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
                           (token, u["id"], now_ts()))
            return send(self, 200, {"ok": True, "token": token,
                "user": {"id": u["id"], "email": u["email"], "balance": round(u["balance"], 4)}})

        # ---------------- 找回密码·第1步：申请重置码
        if path == "/api/auth/forgot":
            email = str(body.get("email", "")).strip().lower()
            with LOCK:
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                if not u:
                    return send(self, 200, {"ok": True, "email_sent": True,
                        "notice": "若该邮箱已注册，重置码已发送到邮箱，请查收（15分钟内有效）"})
                code = "%06d" % (uuid.uuid4().int % 1000000)
                DB.execute("DELETE FROM reset_codes WHERE email=?", (email,))
                DB.execute("INSERT INTO reset_codes(email,code,expires,used) VALUES(?,?,?,0)",
                           (email, code, now_ts() + 900))
                sent, msg = False, "邮件模块未加载"
                if mailer:
                    sent, msg = mailer.send_code(email, code, "找回密码")
                if sent:
                    return send(self, 200, {"ok": True, "email_sent": True,
                        "notice": "重置验证码已发送到你的邮箱，请查收（15分钟内有效）"})
                return send(self, 200, {"ok": True, "email_sent": False,
                    "notice": "%s（演示模式直接显示）" % msg, "demo_code": code})

        # ---------------- 找回密码·第2步：用重置码设新密码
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
                if not row or row["used"] or row["expires"] < now_ts() or row["code"] != code:
                    return send(self, 400, {"error": {"message": "重置码无效或已过期", "code": "BAD_CODE"}})
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                if not u:
                    return send(self, 400, {"error": {"message": "账号不存在", "code": "NO_USER"}})
                salt, ph = hash_pw(pw)
                DB.execute("UPDATE users SET pw_hash=?,salt=? WHERE id=?", (ph, salt, u["id"]))
                DB.execute("UPDATE reset_codes SET used=1 WHERE email=?", (email,))
                DB.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
                return send(self, 200, {"ok": True, "notice": "密码已重置，请用新密码登录"})

        # ---------------- 网关核心：聊天补全（API Key 鉴权）
        if path == "/v1/chat/completions":
            with LOCK:
                ctx, err = gateway_call(self, body, "chat")
                if err:
                    return send_err(self, err)
                # stream=true 必须返回标准 OpenAI SSE，否则客户端报 Stream ended without finish_reason
                if body.get("stream"):
                    return send(self, 200, sse_chunks(ctx), "text/event-stream; charset=utf-8")
                rid, now, model, model_id, gid = ctx["rid"], ctx["now"], ctx["model"], ctx["model_id"], ctx["gid"]
                reply, in_tok, out_tok = ctx["reply"], ctx["in_tok"], ctx["out_tok"]
                calc, layers, cache_read = ctx["calc"], ctx["layers"], ctx["cache_read"]
            return send(self, 200, {
                "id": "chatcmpl-" + rid[-12:], "object": "chat.completion",
                "created": int(now), "model": model_id,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                          "total_tokens": in_tok + out_tok,
                          "prompt_tokens_details": {"cached_tokens": cache_read}},
                "_billing": billing_public(ctx),
                "_notice": ("上游总闸真实转发 | " if ctx.get("via_upstream") else "本地模拟响应·未连接真实模型 | ")
                           + "本次实扣 ¥%.6f（标价 ¥%.6f × 分组折扣 %.0f%%）"
                           % (calc["charged"], calc["list_cost"], calc["pct"] * 100),
            })

        # ================= P3 多协议端点（共用 gateway_call 计费内核）=================
        # OpenAI Responses API：/v1/responses
        if path in ("/v1/responses", "/v1/responses/"):
            with LOCK:
                ctx, err = gateway_call(self, body, "responses")
                if err:
                    return send_err(self, err)
            out = [{"type": "message", "id": "msg_" + ctx["rid"][-12:], "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": ctx["reply"],
                                 "annotations": [], "logprobs": []}]}]
            return send(self, 200, {
                "id": "resp_" + ctx["rid"][-12:], "object": "response",
                "created_at": int(ctx["now"]), "status": "completed",
                "model": ctx["model_id"], "output": out,
                "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                "usage": {"input_tokens": ctx["in_tok"], "output_tokens": ctx["out_tok"],
                          "total_tokens": ctx["in_tok"] + ctx["out_tok"],
                          "input_tokens_details": {"cached_tokens": ctx["cache_read"]},
                          "output_tokens_details": {"reasoning_tokens": 0}},
                "_billing": billing_public(ctx),
            })

        # Anthropic Messages API：/v1/messages（兼容 x-api-key）
        if path in ("/v1/messages", "/v1/messages/", "/v1/messages/count_tokens"):
            raw = self.headers.get("X-API-Key") or bearer(self)
            # gateway_call 用 bearer()，临时把 x-api-key 塞进 Authorization
            if not bearer(self) and raw:
                self.headers["Authorization"] = "Bearer " + raw
            if path.endswith("/count_tokens"):
                with LOCK:
                    ctx, err = gateway_call(self, body, "messages")
                    if err:
                        return send_err(self, err)
                return send(self, 200, {"input_tokens": ctx["in_tok"] + ctx["cache_read"],
                                        "_notice": "计数已计入用量（演示）"})
            with LOCK:
                ctx, err = gateway_call(self, body, "messages")
                if err:
                    return send_err(self, err)
            return send(self, 200, {
                "id": "msg_" + ctx["rid"][-12:], "type": "message", "role": "assistant",
                "model": ctx["model_id"],
                "content": [{"type": "text", "text": ctx["reply"]}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": ctx["in_tok"], "output_tokens": ctx["out_tok"],
                          "cache_creation_input_tokens": ctx["cache_write"],
                          "cache_read_input_tokens": ctx["cache_read"]},
                "_billing": billing_public(ctx),
            })

        # Gemini 原生：/v1beta/models/{model}:generateContent[:streamGenerateContent]
        if path.startswith("/v1beta/models/") and (":generateContent" in path or ":embedContent" in path):
            parts = path.split("/")
            model_seg = parts[3] if len(parts) > 3 else ""
            model_id = model_seg.split(":")[0]
            with LOCK:
                ctx, err = gateway_call(self, body, "gemini", model_override=model_id)
                if err:
                    return send_err(self, err)
            return send(self, 200, {
                "candidates": [{"content": {"parts": [{"text": ctx["reply"]}], "role": "model"},
                                "finishReason": "STOP", "index": 0,
                                "citationMetadata": {"citations": []}}],
                "usageMetadata": {"promptTokenCount": ctx["in_tok"],
                                  "cachedContentTokenCount": ctx["cache_read"],
                                  "candidatesTokenCount": ctx["out_tok"],
                                  "totalTokenCount": ctx["in_tok"] + ctx["out_tok"]},
                "modelVersion": ctx["model_id"],
                "_billing": billing_public(ctx),
            })

        # 图片生成 / 编辑：/v1/images/generations、/v1/images/edits
        if path in ("/v1/images/generations", "/v1/images/edits"):
            with LOCK:
                ctx, err = gateway_call(self, body, "images")
                if err:
                    return send_err(self, err)
            n = max(1, min(4, int(body.get("n") or 1)))
            return send(self, 200, {
                "created": int(ctx["now"]),
                "data": [{"b64_json": base64.b64encode(
                    ("[mock-image:%s#%d] %s" % (ctx["model_id"], i, ctx["reply"])).encode()).decode(),
                          "revised_prompt": str(body.get("prompt") or "")[:200]} for i in range(n)],
                "_billing": billing_public(ctx),
                "_notice": "本地模拟图片（未连接真实绘图模型）",
            })

        # 视频生成：/v1/videos/generations
        if path in ("/v1/videos/generations", "/v1/videos"):
            with LOCK:
                ctx, err = gateway_call(self, body, "videos")
                if err:
                    return send_err(self, err)
            return send(self, 200, {
                "id": "vid_" + ctx["rid"][-12:], "object": "video.generation",
                "status": "completed", "model": ctx["model_id"],
                "data": [{"url": "/v1/videos/mock-%s.mp4" % ctx["rid"][-8:],
                          "description": ctx["reply"][:200]}],
                "_billing": billing_public(ctx),
                "_notice": "本地模拟视频（未连接真实视频模型）",
            })

        # SSE 流式对话：/v1/chat/completions 的 stream=1 已在上面走非流式；
        # 独立的 /v1/stream/chat/completions 走 SSE 分块返回
        if path in ("/v1/stream/chat/completions",):
            with LOCK:
                ctx, err = gateway_call(self, body, "stream")
                if err:
                    return send_err(self, err)
            return send(self, 200, sse_chunks(ctx), "text/event-stream; charset=utf-8")

        # ---------------- 管理员：上游模型探测（验证真实 model id 是否生效）
        # 用服务端已配的上游 Key 直连移动云，返回原始响应里的 model 字段，
        # 用来一锤定音确认「我们发 1017，移动云认不认 1017」。
        if path == "/api/admin/upstream/probe":
            tok = self.headers.get("X-Admin-Token", "").strip()
            if not tok or tok != ADMIN_TOKEN:
                return send(self, 401, api_error("管理员口令错误", "BAD_ADMIN_TOKEN"))
            probe_key = (os.environ.get("MOMA_API_KEY") or "").strip()
            if not probe_key:
                return send(self, 400, api_error("MOMA_API_KEY 未配置"))
            models = body.get("models") or ["deepseek-v4.1-flash-1017", "deepseek-v4.1-flash",
                                            "deepseek-v4-flash-0731", "deepseek-v4.1-flash-1017-invalid"]
            out = []
            for mid in models[:10]:
                mid = str(mid)[:80]
                payload = json.dumps({"model": mid, "messages": [{"role": "user", "content": "hi"}],
                                      "max_tokens": 5}).encode("utf-8")
                req = urllib.request.Request("https://moma.cmecloud.cn/v1/chat/completions",
                    data=payload, headers={"Authorization": "Bearer " + probe_key,
                    "Content-Type": "application/json"}, method="POST")
                rec = {"requested_model": mid}
                try:
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        j = json.loads(resp.read().decode("utf-8", "replace"))
                    rec.update({"http": 200, "response_model": j.get("model"),
                                "usage": j.get("usage"),
                                "content": str(((j.get("choices") or [{}])[0].get("message") or {}).get("content") or "")[:80]})
                except urllib.error.HTTPError as e:
                    rec.update({"http": e.code, "error": e.read().decode("utf-8", "replace")[:200]})
                except Exception as e:
                    rec.update({"http": -1, "error": str(e)[:200]})
                out.append(rec)
            return send(self, 200, {"ok": True, "probes": out})

        # ---------------- 管理员：批量生成兑换码（X-Admin-Token = BACKUP_TOKEN）
        if path == "/api/admin/redeem/gen":
            tok = self.headers.get("X-Admin-Token", "").strip()
            if not tok or tok != ADMIN_TOKEN:
                return send(self, 401, api_error("管理员口令错误", "BAD_ADMIN_TOKEN"))
            kind = str(body.get("kind") or "wallet").strip()
            if kind not in REDEEM_KINDS:
                return send(self, 400, api_error("kind 仅支持 %s" % "/".join(REDEEM_KINDS), "BAD_PARAM"))
            try:
                value = round(float(body.get("value")), 2)
            except (TypeError, ValueError):
                return send(self, 400, api_error("value 必须为正数", "BAD_PARAM"))
            if value <= 0:
                return send(self, 400, api_error("value 必须为正数", "BAD_PARAM"))
            try:
                cnt = max(1, min(200, int(body.get("count") or 1)))
            except (TypeError, ValueError):
                cnt = 1
            try:
                days = int(body.get("days") or 0)
            except (TypeError, ValueError):
                days = 0
            if kind != "wallet" and days <= 0:
                days = 7 if kind == "weekly" else 30
            daily = None
            if kind == "monthly":
                try:
                    daily = round(float(body.get("daily") or (value / days)), 4)
                except (TypeError, ValueError):
                    daily = round(value / max(1, days), 4)
            scope = (str(body.get("scope_group") or "standard") if kind == "voucher" else None)
            try:
                max_uses = max(1, min(10000, int(body.get("max_uses") or 1)))
            except (TypeError, ValueError):
                max_uses = 1
            try:
                ed = int(body.get("expires_days") or 0)
            except (TypeError, ValueError):
                ed = 0
            expires = (now_ts() + ed * 86400) if ed > 0 else None
            batch = "B" + uuid.uuid4().hex[:6].upper()
            codes = []
            with LOCK:
                for _ in range(cnt):
                    code = "GW-" + uuid.uuid4().hex[:4].upper() + "-" + uuid.uuid4().hex[:4].upper()
                    DB.execute("""INSERT INTO redeem_codes(code,kind,value,days,daily,scope_group,max_uses,
                                  used,expires,batch,created) VALUES(?,?,?,?,?,?,?,0,?,?,?)""",
                               (code, kind, value, days if kind != "wallet" else None, daily, scope,
                                max_uses, expires, batch, now_ts()))
                    codes.append(code)
            return send(self, 200, {"ok": True, "batch": batch, "kind": kind, "value": value, "codes": codes})

        # ---------------- 以下 /api/* 需登录 token
        user = auth_user(self)
        if not user:
            return send(self, 401, {"error": {"message": "未登录或登录已过期", "code": "UNAUTHORIZED"}})
        uid = user["id"]
        is_sub = bool(user.get("parent_id"))

        if path == "/api/auth/logout":
            token = bearer(self)
            with LOCK:
                DB.execute("DELETE FROM sessions WHERE token=?", (token,))
            return send(self, 200, {"ok": True})

        # ---- P7 企业版 / 运营层通用写入
        if path.startswith("/api/enterprise/") or path in ("/api/analytics","/api/marketing/dashboard",
                "/api/agent-ops","/api/deployment","/api/edge-pool","/api/service-status",
                "/api/support/admin/conversations"):
            if is_sub: return send(self,403,api_error("子账户不能管理企业/运营数据","SUB_ACCOUNT_FORBIDDEN"))
            tmap={"/api/enterprise/customers":"customer","/api/enterprise/credits":"enterprise_credit",
                  "/api/enterprise/logs":"enterprise_log","/api/enterprise/usage":"enterprise_usage",
                  "/api/enterprise/bills":"enterprise_bill","/api/enterprise/quote":"quote",
                  "/api/analytics":"analytics","/api/marketing/dashboard":"marketing",
                  "/api/agent-ops":"agent_ops","/api/deployment":"deployment",
                  "/api/edge-pool":"edge_pool","/api/service-status":"service_status",
                  "/api/support/admin/conversations":"support_conv"}
            typ=tmap.get(path)
            if not typ: return send(self,404,api_error("未知类型","NOT_FOUND"))
            action=str(body.get("action") or "add"); rid=str(body.get("id") or "")
            with LOCK:
                if action in ("delete","resolve","close") and rid:
                    DB.execute("UPDATE ops_records SET status=? WHERE id=? AND user_id=?",
                               ("deleted" if action=="delete" else "resolved",rid,uid))
                    return send(self,200,{"ok":True})
                oid="op_"+uuid.uuid4().hex[:10]
                title=str(body.get("title") or typ)[:120]
                payload=body.get("payload") if isinstance(body.get("payload"),dict) else {k:v for k,v in body.items() if k not in ("title","action","id")}
                DB.execute("INSERT INTO ops_records(id,user_id,type,title,payload,status,created) VALUES(?,?,?,?,?,?,?)",
                           (oid,uid,typ,title,jdump(payload),str(body.get("status") or "active"),now_ts()))
            return send(self,200,{"ok":True,"id":oid,"type":typ})

        # ---- P6 渠道路由 / 上游 / Key 池 管理
        if path in ("/api/channel/routing", "/api/channel/upstream", "/api/channel/key-pools"):
            if is_sub:
                return send(self, 403, api_error("子账户不能管理渠道", "SUB_ACCOUNT_FORBIDDEN"))
            action = str(body.get("action") or "add")
            rid = str(body.get("id") or "")
            if path == "/api/channel/routing":
                table = "channel_routes"
                if action == "delete" and rid:
                    with LOCK: DB.execute("DELETE FROM channel_routes WHERE id=? AND user_id=?",(rid,uid))
                    return send(self, 200, {"ok":True})
                if action == "toggle" and rid:
                    with LOCK: DB.execute("UPDATE channel_routes SET enabled=1-enabled WHERE id=? AND user_id=?",(rid,uid))
                    return send(self, 200, {"ok":True})
                name=str(body.get("name") or "route"); match=str(body.get("match_model") or "*")
                up=str(body.get("upstream_id") or ""); pri=int(body.get("priority") or 0)
                with LOCK:
                    oid="rt_"+uuid.uuid4().hex[:10]
                    DB.execute("INSERT INTO channel_routes(id,user_id,name,match_model,upstream_id,enabled,priority,created) VALUES(?,?,?,?,?,1,?,?)",
                               (oid,uid,name,match,up,pri,now_ts()))
                return send(self,200,{"ok":True,"id":oid})
            if path == "/api/channel/upstream":
                if action == "delete" and rid:
                    with LOCK: DB.execute("DELETE FROM upstreams WHERE id=? AND user_id=?",(rid,uid))
                    return send(self, 200, {"ok":True})
                name=str(body.get("name") or "upstream"); base=str(body.get("base_url") or "").rstrip("/")
                apikey=str(body.get("api_key") or ""); g=str(body.get("group_id") or "standard")
                if not base.startswith(("http://","https://")):
                    return send(self,400,api_error("base_url 必须以 http(s):// 开头","BAD_URL"))
                with LOCK:
                    oid="up_"+uuid.uuid4().hex[:10]
                    kh=hashlib.sha256(apikey.encode()).hexdigest()[:16] if apikey else None
                    DB.execute("INSERT INTO upstreams(id,user_id,name,base_url,api_key_hash,group_id,status,created) VALUES(?,?,?,?,?,?, 'active',?)",
                               (oid,uid,name,base,kh,g,now_ts()))
                return send(self,200,{"ok":True,"id":oid,"notice":"API Key 只存哈希，不回显"})
            # key-pools
            if action == "delete" and rid:
                with LOCK: DB.execute("DELETE FROM key_pools WHERE id=? AND user_id=?",(rid,uid))
                return send(self,200,{"ok":True})
            name=str(body.get("name") or "pool"); g=str(body.get("group_id") or "standard")
            total=max(1,min(1000,int(body.get("total") or 10)))
            with LOCK:
                oid="kp_"+uuid.uuid4().hex[:10]
                DB.execute("INSERT INTO key_pools(id,user_id,name,group_id,total,used,enabled,created) VALUES(?,?,?,?,?,0,1,?)",
                           (oid,uid,name,g,total,now_ts()))
            return send(self,200,{"ok":True,"id":oid})

        # ---- P6 人民币钱包充值（模拟）/ 应收 / 授信
        if path == "/api/rmb-wallet/topup":
            if is_sub: return send(self,403,api_error("子账户不能充值","SUB_ACCOUNT_FORBIDDEN"))
            try: amt=round(float(body.get("amount")),2)
            except (TypeError,ValueError): return send(self,400,api_error("金额无效","BAD_PARAM"))
            if amt<=0: return send(self,400,api_error("金额必须为正","BAD_PARAM"))
            with LOCK:
                DB.execute("""INSERT INTO rmb_wallet(user_id,balance,frozen,updated) VALUES(?,?,0,?)
                              ON CONFLICT(user_id) DO UPDATE SET balance=rmb_wallet.balance+excluded.balance,updated=excluded.updated""",
                           (uid,amt,now_ts()))
                w=DB.one("SELECT balance FROM rmb_wallet WHERE user_id=?",(uid,))
            return send(self,200,{"ok":True,"balance":round(w["balance"],2),"notice":"扫码充值已到账（自填金额，无自动核销）"})
        if path == "/api/receivables":
            if is_sub: return send(self,403,api_error("子账户不能管理应收","SUB_ACCOUNT_FORBIDDEN"))
            action=str(body.get("action") or "add"); rid=str(body.get("id") or "")
            with LOCK:
                if action=="settle" and rid:
                    DB.execute("UPDATE receivables SET status='paid' WHERE id=? AND user_id=?",(rid,uid))
                    return send(self,200,{"ok":True})
                if action=="delete" and rid:
                    DB.execute("DELETE FROM receivables WHERE id=? AND user_id=?",(rid,uid))
                    return send(self,200,{"ok":True})
                customer=str(body.get("customer") or "")[:80]
                try: amt=round(float(body.get("amount")),2)
                except (TypeError,ValueError): return send(self,400,api_error("金额无效","BAD_PARAM"))
                oid="rc_"+uuid.uuid4().hex[:10]
                DB.execute("INSERT INTO receivables(id,user_id,customer,amount,status,created) VALUES(?,?,?,?,'pending',?)",
                           (oid,uid,customer,amt,now_ts()))
            return send(self,200,{"ok":True,"id":oid})
        if path == "/api/credit-grants":
            if is_sub: return send(self,403,api_error("子账户不能发放授信","SUB_ACCOUNT_FORBIDDEN"))
            email=str(body.get("email") or "").strip().lower()
            try: amt=round(float(body.get("amount")),2)
            except (TypeError,ValueError): return send(self,400,api_error("金额无效","BAD_PARAM"))
            if amt<=0: return send(self,400,api_error("金额必须为正","BAD_PARAM"))
            with LOCK:
                target=DB.one("SELECT id,email FROM users WHERE email=?",(email,))
                if not target or target["id"]==uid:
                    return send(self,400,api_error("目标用户不存在或不能给自己发放","NO_TARGET"))
                oid="cg_"+uuid.uuid4().hex[:10]
                DB.execute("INSERT INTO credit_grants(id,from_user,to_user,amount,note,created) VALUES(?,?,?,?,?,?)",
                           (oid,uid,target["id"],amt,str(body.get("note") or "")[:200],now_ts()))
                DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?",(amt,target["id"]))
                DB.execute("""INSERT INTO inbox(id,user_id,kind,title,body,read,created) VALUES(?,?,?,?,?,0,?)""",
                           ("in_"+uuid.uuid4().hex[:12],target["id"],"credit","收到授信额度",
                            "你收到 ¥%.2f 授信额度：%s"%(amt,str(body.get("note") or "")[:120]),now_ts()))
            return send(self,200,{"ok":True,"id":oid,"to":target["email"],"amount":amt})

        # ---- P5 站内消息已读
        if path in ("/api/user/inbox/read", "/api/user/inbox/read-all"):
            mid = str(body.get("id") or "")
            with LOCK:
                if path.endswith("read-all"):
                    DB.execute("UPDATE inbox SET read=1 WHERE user_id=?", (uid,))
                else:
                    DB.execute("UPDATE inbox SET read=1 WHERE id=? AND user_id=?", (mid, uid))
            return send(self, 200, {"ok": True})

        # ---- P5 邮件通知分类偏好（PUT/POST 兼容）
        if path == "/api/user/self/notify-email-categories":
            prefs = body.get("prefs") or {}
            with LOCK:
                for c in NOTIFY_CATEGORIES:
                    if c in prefs:
                        DB.execute("""INSERT INTO notify_prefs(user_id,category,enabled) VALUES(?,?,?)
                                      ON CONFLICT(user_id,category) DO UPDATE SET enabled=excluded.enabled""",
                                   (uid, c, 1 if prefs[c] else 0))
            return send(self, 200, {"ok": True, "prefs": prefs})

        # ---- P5 批量建 Key
        if path == "/api/token/batch/keys":
            if is_sub:
                return send(self, 403, api_error("子账户不能批量创建 Key", "SUB_ACCOUNT_FORBIDDEN"))
            try:
                count = max(1, min(20, int(body.get("count") or 5)))
            except (TypeError, ValueError):
                count = 5
            gid = str(body.get("group_id") or "standard")
            names = str(body.get("prefix") or "batch")
            quota = body.get("quota")
            out = []
            with LOCK:
                for i in range(count):
                    raw, h = gen_api_key()
                    kid = "k_" + uuid.uuid4().hex[:10]
                    DB.execute("""INSERT INTO api_keys(id,user_id,name,hash,tail,created,group_id,quota,spent)
                                  VALUES(?,?,?,?,?,?,?,?,0)""",
                               (kid, uid, "%s-%d" % (names, i + 1), h, raw[-4:], now_ts(), gid, quota))
                    out.append({"id": kid, "name": "%s-%d" % (names, i + 1), "key": raw, "tail": raw[-4:]})
            return send(self, 200, {"ok": True, "keys": out,
                                    "notice": "完整 Key 仅显示这一次，请立即保存"})

        # ---- Key 管理
        if path == "/api/key/create":
            gid = str(body.get("group_id") or "standard")
            if not group_by_id(gid):
                return send(self, 400, api_error("分组不存在", "BAD_GROUP"))
            try:
                quota = parse_quota(body.get("quota"))
                expires = parse_expires(body.get("expires"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_PARAM"))
            name = (str(body.get("name") or "").strip() or "未命名 Key")[:40]
            ip_allow = str(body.get("ip_allow") or "").strip()[:800] or None
            allow = clean_allow_models(body.get("allow_models"), gid)
            with LOCK:
                raw, h = gen_api_key()
                kid = "key_" + uuid.uuid4().hex[:8]
                DB.execute("""INSERT INTO api_keys(id,user_id,name,hash,tail,created,revoked,
                              group_id,allow_models,ip_allow,quota,spent,expires,enabled)
                              VALUES(?,?,?,?,?,?,0,?,?,?,?,0,?,1)""",
                           (kid, uid, name, h, raw[-6:], fmt_ts(now_ts()),
                            gid, allow, ip_allow, quota, expires))
            return send(self, 200, {"key": raw, "tail": raw[-6:], "id": kid,
                "notice": "完整 Key 仅显示这一次，请立即复制保存"})

        if path == "/api/key/update":
            kid = str(body.get("id") or "")
            with LOCK:
                k = DB.one("SELECT * FROM api_keys WHERE id=? AND user_id=?", (kid, uid))
                if not k:
                    return send(self, 404, api_error("Key 不存在", "NOT_FOUND"))
                gid = str(body.get("group_id") or k.get("group_id") or "standard")
                if not group_by_id(gid):
                    return send(self, 400, api_error("分组不存在", "BAD_GROUP"))
                try:
                    quota = parse_quota(body["quota"]) if "quota" in body else k.get("quota")
                    expires = parse_expires(body["expires"]) if "expires" in body else k.get("expires")
                except ValueError as e:
                    return send(self, 400, api_error(str(e), "BAD_PARAM"))
                name = ((str(body.get("name") or k.get("name") or "").strip()) or "未命名 Key")[:40]
                if "ip_allow" in body:
                    ip_allow = str(body.get("ip_allow") or "").strip()[:800] or None
                else:
                    ip_allow = k.get("ip_allow")
                if "allow_models" in body:
                    allow = clean_allow_models(body.get("allow_models"), gid)
                elif gid == k.get("group_id"):
                    allow = k.get("allow_models")
                else:
                    allow = None
                DB.execute("""UPDATE api_keys SET name=?, group_id=?, quota=?, expires=?,
                              ip_allow=?, allow_models=? WHERE id=? AND user_id=?""",
                           (name, gid, quota, expires, ip_allow, allow, kid, uid))
            return send(self, 200, {"ok": True})

        if path == "/api/key/toggle":
            kid = str(body.get("id") or "")
            enabled = 1 if body.get("enabled") else 0
            with LOCK:
                DB.execute("UPDATE api_keys SET enabled=? WHERE id=? AND user_id=?", (enabled, kid, uid))
            return send(self, 200, {"ok": True})

        if path == "/api/key/revoke":
            with LOCK:
                DB.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND user_id=?",
                           (body.get("id"), uid))
            return send(self, 200, {"ok": True})

        # ---- 充值（模拟支付）
        if path == "/api/topup":
            try:
                with LOCK:
                    r = perform_topup(uid, str(body.get("product") or "wallet"),
                                      body.get("amount"), str(body.get("method") or "alipay"))
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_TOPUP"))
            return send(self, 200, r)

        if path == "/api/recharge":      # 兼容旧接口：等同钱包充值
            try:
                with LOCK:
                    r = perform_topup(uid, "wallet", body.get("amount"), str(body.get("method") or "alipay"))
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_TOPUP"))
            return send(self, 200, {"ok": True, "balance": r["balance"], "order": r["order"]})

        # ---- 发票（原型：提交即开票，返回票据记录供打印）
        if path == "/api/invoice":
            oid = str(body.get("order_id") or "")
            title = str(body.get("title") or "").strip()[:80]
            tax_no = str(body.get("tax_no") or "").strip()[:40]
            email = str(body.get("email") or "").strip()[:120]
            if not title:
                return send(self, 400, api_error("请填写发票抬头", "INVOICE_TITLE_REQUIRED"))
            with LOCK:
                o = DB.one("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, uid))
                if not o:
                    return send(self, 404, api_error("订单不存在", "ORDER_NOT_FOUND"))
                if o.get("invoiced"):
                    return send(self, 400, api_error("该订单已开过发票", "ALREADY_INVOICED"))
                now = now_ts()
                iid = "inv_" + uuid.uuid4().hex[:8]
                doc_no = "FP" + cst_now().strftime("%Y%m%d") + str(uuid.uuid4().int % 900000 + 100000)
                DB.execute("""INSERT INTO invoices(id,user_id,order_ids,title,tax_no,email,amount,doc_no,status,created)
                              VALUES(?,?,?,?,?,?,?,?,'issued',?)""",
                           (iid, uid, jdump([oid]), title, tax_no, email, o["pay"], doc_no, now))
                DB.execute("UPDATE orders SET invoiced=1 WHERE id=?", (oid,))
                inv = {"id": iid, "order_ids": [oid], "title": title, "tax_no": tax_no,
                       "email": email, "amount": o["pay"], "doc_no": doc_no,
                       "status": "issued", "created": now}
            return send(self, 200, {"ok": True, "invoice": inv})

        # ---- 账户设置
        if path == "/api/settings":
            od = str(body.get("deduct_order") or "")
            if od not in DEDUCT_ORDERS:
                return send(self, 400, api_error("扣费顺序取值无效", "BAD_SETTING"))
            with LOCK:
                DB.execute("UPDATE users SET deduct_order=? WHERE id=?", (od, uid))
            return send(self, 200, {"ok": True, "deduct_order": od})

        if path == "/api/password":
            old = str(body.get("old") or "")
            new = str(body.get("new") or "")
            new2 = body.get("new2")
            if len(new) < 6:
                return send(self, 400, api_error("新密码至少 6 位", "BAD_PASSWORD"))
            if new2 is not None and new != str(new2):
                return send(self, 400, api_error("两次输入的新密码不一致", "PASSWORD_MISMATCH"))
            with LOCK:
                u = DB.one("SELECT pw_hash, salt FROM users WHERE id=?", (uid,))
                if not verify_pw(old, u["salt"], u["pw_hash"]):
                    return send(self, 400, api_error("原密码不正确", "BAD_OLD_PASSWORD"))
                salt, ph = hash_pw(new)
                DB.execute("UPDATE users SET pw_hash=?, salt=? WHERE id=?", (ph, salt, uid))
            return send(self, 200, {"ok": True})

        # ---- 工单（分类 + 正文 + 线程 + 每步邮件通知 + 一键结案）
        if path == "/api/ticket":
            title = (str(body.get("title") or "").strip() or "无标题")[:60]
            category = str(body.get("category") or "").strip()
            if category not in TICKET_CATEGORIES:
                category = "其他"
            priority = str(body.get("priority") or "普通").strip()
            if priority not in TICKET_PRIORITIES:
                priority = "普通"
            content = (str(body.get("content") or "").strip() or title)[:4000]
            now = now_ts()
            with LOCK:
                tid = "T" + str(DB.next_seq())
                sent, note = notify_ticket(
                    user["email"], tid, title,
                    "你的工单已提交。\n\n分类：%s\n优先级：%s\n标题：%s\n\n%s\n\n—— 模型网关"
                    % (category, priority, title, content))
                DB.execute("""INSERT INTO tickets(id,user_id,title,status,created,category,priority,updated,closed_at)
                              VALUES(?,?,?,'待受理',?,?,?,?,NULL)""",
                           (tid, uid, title, fmt_ts(now), category, priority, now))
                DB.execute("""INSERT INTO ticket_messages(id,ticket_id,sender,body,created,email_sent,email_note)
                              VALUES(?,?,?,?,?,?,?)""",
                           ("tm_" + uuid.uuid4().hex[:10], tid, "user", content, now, sent, note))
            return send(self, 200, {"ok": True, "ticket": {"id": tid, "title": title, "status": "待受理",
                                                          "category": category, "priority": priority},
                                    "email_sent": bool(sent), "email_note": note})

        if path == "/api/ticket/reply":
            tid = str(body.get("id") or "")
            content = str(body.get("content") or "").strip()[:4000]
            if not content:
                return send(self, 400, api_error("回复内容不能为空", "EMPTY_REPLY"))
            with LOCK:
                t = DB.one("SELECT * FROM tickets WHERE id=? AND user_id=?", (tid, uid))
                if not t:
                    return send(self, 404, api_error("工单不存在", "NOT_FOUND"))
                if t["status"] == "已结案":
                    return send(self, 400, api_error("工单已结案，如需继续请新建工单", "TICKET_CLOSED"))
                now = now_ts()
                sent, note = notify_ticket(user["email"], tid, t["title"],
                                           "你的工单有新回复：\n\n%s\n\n—— 模型网关" % content)
                DB.execute("""INSERT INTO ticket_messages(id,ticket_id,sender,body,created,email_sent,email_note)
                              VALUES(?,?,?,?,?,?,?)""",
                           ("tm_" + uuid.uuid4().hex[:10], tid, "user", content, now, sent, note))
                DB.execute("UPDATE tickets SET status='处理中', updated=? WHERE id=?", (now, tid))
            return send(self, 200, {"ok": True, "status": "处理中", "email_sent": bool(sent), "email_note": note})

        if path == "/api/ticket/close":
            tid = str(body.get("id") or "")
            with LOCK:
                t = DB.one("SELECT * FROM tickets WHERE id=? AND user_id=?", (tid, uid))
                if not t:
                    return send(self, 404, api_error("工单不存在", "NOT_FOUND"))
                if t["status"] == "已结案":
                    return send(self, 400, api_error("工单已结案", "TICKET_CLOSED"))
                now = now_ts()
                sent, note = notify_ticket(user["email"], tid, t["title"], "你的工单已结案。\n\n—— 模型网关")
                DB.execute("""INSERT INTO ticket_messages(id,ticket_id,sender,body,created,email_sent,email_note)
                              VALUES(?,?,?,?,?,?,?)""",
                           ("tm_" + uuid.uuid4().hex[:10], tid, "system", "用户已结案", now, sent, note))
                DB.execute("UPDATE tickets SET status='已结案', updated=?, closed_at=? WHERE id=?", (now, now, tid))
            return send(self, 200, {"ok": True, "status": "已结案", "email_sent": bool(sent), "email_note": note})

        # ---- 子账户（主账号视角；子账户本人只读）
        if path.startswith("/api/sub/") and is_sub:
            return send(self, 403, api_error("子账户无权管理团队", "SUB_ACCOUNT_FORBIDDEN"))

        if path == "/api/sub/toggle":
            enabled = 1 if body.get("enabled") else 0
            with LOCK:
                DB.execute("UPDATE users SET sub_enabled=? WHERE id=?", (enabled, uid))
            return send(self, 200, {"ok": True, "sub_enabled": bool(enabled)})

        if path == "/api/sub/invite/create":
            with LOCK:
                u = DB.one("SELECT sub_enabled FROM users WHERE id=?", (uid,))
                if not u or not u.get("sub_enabled"):
                    return send(self, 403, api_error("请先开启子账户功能", "SUB_DISABLED"))
                try:
                    max_uses = max(1, min(1000, int(body.get("max_uses") or 1)))
                except (TypeError, ValueError):
                    max_uses = 1
                try:
                    days = int(body.get("expires_days") or 0)
                except (TypeError, ValueError):
                    days = 0
                expires = (now_ts() + days * 86400) if days > 0 else None
                name = (str(body.get("name") or "").strip() or "团队成员邀请")[:40]
                token = "inv_" + uuid.uuid4().hex[:16]
                iid = "si_" + uuid.uuid4().hex[:8]
                DB.execute("""INSERT INTO sub_invites(id,owner_id,token,name,max_uses,used,expires,active,created)
                              VALUES(?,?,?,?,?,0,?,1,?)""",
                           (iid, uid, token, name, max_uses, expires, now_ts()))
            return send(self, 200, {"ok": True, "invite": {
                "id": iid, "token": token, "name": name, "max_uses": max_uses, "used": 0,
                "expires": expires, "active": 1}})

        if path == "/api/sub/invite/revoke":
            with LOCK:
                DB.execute("UPDATE sub_invites SET active=0 WHERE id=? AND owner_id=?",
                           (str(body.get("id") or ""), uid))
            return send(self, 200, {"ok": True})

        if path == "/api/sub/member/create":
            email = str(body.get("email") or "").strip().lower()
            password = str(body.get("password") or "")
            if "@" not in email or len(email) > 120:
                return send(self, 400, api_error("邮箱格式不正确", "BAD_EMAIL"))
            if len(password) < 6:
                return send(self, 400, api_error("密码至少 6 位", "BAD_PASSWORD"))
            try:
                capv = parse_quota(body.get("spend_cap"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_PARAM"))
            with LOCK:
                owner = DB.one("SELECT sub_enabled FROM users WHERE id=?", (uid,))
                if not owner or not owner.get("sub_enabled"):
                    return send(self, 403, api_error("请先开启子账户功能", "SUB_DISABLED"))
                if DB.one("SELECT id FROM users WHERE email=?", (email,)):
                    return send(self, 409, api_error("该邮箱已注册", "DUPLICATE"))
                salt, ph = hash_pw(password)
                mid = "u_" + uuid.uuid4().hex[:12]
                DB.execute("""INSERT INTO users(id,email,pw_hash,salt,balance,created,status,deduct_order,
                              parent_id,is_sub,spend_cap) VALUES(?,?,?,?,0,?,'active','benefits_first',?,1,?)""",
                           (mid, email, ph, salt, fmt_ts(now_ts()), uid, capv))
            return send(self, 200, {"ok": True, "member": {"id": mid, "email": email, "spend_cap": capv}})

        if path == "/api/sub/member/update":
            mid = str(body.get("id") or "")
            try:
                capv = parse_quota(body.get("spend_cap"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_PARAM"))
            with LOCK:
                if not DB.one("SELECT id FROM users WHERE id=? AND parent_id=?", (mid, uid)):
                    return send(self, 404, api_error("成员不存在", "NOT_FOUND"))
                DB.execute("UPDATE users SET spend_cap=? WHERE id=?", (capv, mid))
            return send(self, 200, {"ok": True, "spend_cap": capv})

        if path == "/api/sub/member/status":
            mid = str(body.get("id") or "")
            status = str(body.get("status") or "")
            if status not in ("active", "disabled"):
                return send(self, 400, api_error("状态取值无效", "BAD_PARAM"))
            with LOCK:
                if not DB.one("SELECT id FROM users WHERE id=? AND parent_id=?", (mid, uid)):
                    return send(self, 404, api_error("成员不存在", "NOT_FOUND"))
                DB.execute("UPDATE users SET status=? WHERE id=?", (status, mid))
                if status == "disabled":
                    DB.execute("DELETE FROM sessions WHERE user_id=?", (mid,))
            return send(self, 200, {"ok": True, "status": status})

        # ---- 推广分佣
        if path.startswith("/api/referral/") and is_sub:
            return send(self, 403, api_error("子账户不能参与推广", "SUB_ACCOUNT_FORBIDDEN"))

        if path == "/api/referral/join":
            with LOCK:
                u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
                if u.get("referral_code"):
                    code = u["referral_code"]
                    DB.execute("UPDATE users SET partner=1 WHERE id=?", (uid,))
                else:
                    code = None
                    for _ in range(5):
                        c = "R" + uuid.uuid4().hex[:6].upper()
                        if not DB.one("SELECT id FROM users WHERE referral_code=?", (c,)):
                            code = c
                            break
                    if not code:
                        return send(self, 500, api_error("生成推广码失败，请重试", "CODE_GEN_FAILED"))
                    DB.execute("UPDATE users SET partner=1, referral_code=? WHERE id=?", (code, uid))
            return send(self, 200, {"ok": True, "partner": True, "code": code})

        if path == "/api/referral/transfer":
            try:
                amt = round(float(body.get("amount")), 2)
            except (TypeError, ValueError):
                return send(self, 400, api_error("转余额金额不正确", "BAD_AMOUNT"))
            if amt < 0.01:
                return send(self, 400, api_error("转余额金额至少 ¥0.01", "BAD_AMOUNT"))
            with LOCK:
                u = DB.one("SELECT partner, commission_balance FROM users WHERE id=?", (uid,))
                if not u or not u.get("partner"):
                    return send(self, 403, api_error("请先成为渠道伙伴", "NOT_PARTNER"))
                cb = round(u.get("commission_balance") or 0, 4)
                if amt > cb + 1e-9:
                    return send(self, 400, api_error("可转佣金不足（当前 ¥%.2f）" % cb, "INSUFFICIENT_COMMISSION"))
                now = now_ts()
                DB.execute("""UPDATE users SET commission_balance=COALESCE(commission_balance,0)-?,
                              balance=COALESCE(balance,0)+? WHERE id=?""", (amt, amt, uid))
                DB.execute("""INSERT INTO payouts(id,user_id,kind,amount,account,status,created,done_at)
                              VALUES(?,?,'transfer',?,?,'done',?,?)""",
                           ("po_" + uuid.uuid4().hex[:8], uid, amt, "转为钱包余额", now, now))
            return send(self, 200, {"ok": True, "amount": amt, "commission_balance": round(cb - amt, 4)})

        if path == "/api/referral/withdraw":
            account = str(body.get("account") or "").strip()[:120]
            if not account:
                return send(self, 400, api_error("请填写收款账户（支付宝 / 微信 / 银行卡）", "ACCOUNT_REQUIRED"))
            try:
                amt = round(float(body.get("amount")), 2)
            except (TypeError, ValueError):
                return send(self, 400, api_error("提现金额不正确", "BAD_AMOUNT"))
            if amt < REFERRAL_MIN_WITHDRAW:
                return send(self, 400, api_error("最低提现 ¥%.2f" % REFERRAL_MIN_WITHDRAW, "BAD_AMOUNT"))
            with LOCK:
                u = DB.one("SELECT partner, commission_balance FROM users WHERE id=?", (uid,))
                if not u or not u.get("partner"):
                    return send(self, 403, api_error("请先成为渠道伙伴", "NOT_PARTNER"))
                cb = round(u.get("commission_balance") or 0, 4)
                if amt > cb + 1e-9:
                    return send(self, 400, api_error("可提现佣金不足（当前 ¥%.2f）" % cb, "INSUFFICIENT_COMMISSION"))
                pid = "po_" + uuid.uuid4().hex[:8]
                now = now_ts()
                DB.execute("UPDATE users SET commission_balance=COALESCE(commission_balance,0)-? WHERE id=?",
                           (amt, uid))
                DB.execute("""INSERT INTO payouts(id,user_id,kind,amount,account,status,created,done_at)
                              VALUES(?,?,'withdraw',?,?,'pending',?,NULL)""",
                           (pid, uid, amt, account, now))
            return send(self, 200, {"ok": True, "payout": {"id": pid, "kind": "withdraw", "amount": amt,
                                                          "account": account, "status": "pending",
                                                          "created": now},
                                    "commission_balance": round(cb - amt, 4)})

        # ---- 兑换码
        if path == "/api/redeem":
            try:
                ensure_not_sub(uid)
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            code = str(body.get("code") or "").strip().upper()
            if not code:
                return send(self, 400, api_error("请输入兑换码", "REDEEM_INVALID"))
            with LOCK:
                c = DB.one("SELECT * FROM redeem_codes WHERE UPPER(code)=?", (code,))
                now = now_ts()
                if not c:
                    return send(self, 400, api_error("兑换码不存在", "REDEEM_INVALID"))
                if c.get("expires") and c["expires"] < now:
                    return send(self, 400, api_error("兑换码已过期", "REDEEM_EXPIRED"))
                if (c["used"] or 0) >= (c["max_uses"] or 1):
                    return send(self, 400, api_error("兑换码已被用完", "REDEEM_USED"))
                if DB.one("SELECT id FROM redeem_logs WHERE code=? AND user_id=?", (c["code"], uid)):
                    return send(self, 400, api_error("你已兑换过该兑换码", "REDEEM_DUPLICATE"))
                kind, val = c["kind"], round(c["value"] or 0, 4)
                if kind == "wallet":
                    DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?", (val, uid))
                    notice = "兑换成功：钱包到账 ¥%.2f" % val
                else:
                    name = {"voucher": "兑换·体验券", "weekly": "兑换·7天卡", "monthly": "兑换·月卡"}[kind]
                    days = c.get("days") or (7 if kind == "weekly" else 30)
                    daily = c.get("daily") if kind == "monthly" else None
                    DB.execute("""INSERT INTO plans(id,user_id,kind,name,total_credit,remaining,daily_allowance,
                                  daily_used,daily_date,scope_group,valid_from,valid_until,active,created)
                                  VALUES(?,?,?,?,?,?,?,0,NULL,?,?,?,1,?)""",
                               ("pl_" + uuid.uuid4().hex[:10], uid, kind, name, val, val, daily,
                                c.get("scope_group") if kind == "voucher" else None,
                                now, now + days * 86400, fmt_ts(now)))
                    notice = "兑换成功：%s 到账 ¥%.2f（%d 天有效）" % (name, val, days)
                DB.execute("UPDATE redeem_codes SET used=COALESCE(used,0)+1 WHERE code=?", (c["code"],))
                DB.execute("INSERT INTO redeem_logs(id,code,user_id,kind,value,created) VALUES(?,?,?,?,?,?)",
                           ("rl_" + uuid.uuid4().hex[:10], c["code"], uid, kind, val, now))
            return send(self, 200, {"ok": True, "kind": kind, "value": val, "notice": notice})

        # ---- 每日签到
        if path == "/api/checkin":
            try:
                ensure_not_sub(uid)
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            today = cst_today()
            with LOCK:
                if DB.one("SELECT id FROM checkins WHERE user_id=? AND date=?", (uid, today)):
                    return send(self, 400, api_error("今日已签到，明天再来", "CHECKED_IN"))
                prev = DB.one("SELECT date, streak FROM checkins WHERE user_id=? ORDER BY date DESC LIMIT 1", (uid,))
                yday = (cst_now().date() - timedelta(days=1)).strftime("%Y-%m-%d")
                streak = (prev["streak"] + 1) if (prev and prev["date"] == yday) else 1
                amount = round(CHECKIN_BASE + (CHECKIN_WEEK_BONUS if streak % 7 == 0 else 0), 2)
                DB.execute("INSERT INTO checkins(id,user_id,date,amount,streak,ts) VALUES(?,?,?,?,?,?)",
                           ("ck_" + uuid.uuid4().hex[:10], uid, today, amount, streak, now_ts()))
                DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?", (amount, uid))
                bal = DB.one("SELECT balance FROM users WHERE id=?", (uid,))["balance"]
            return send(self, 200, {"ok": True, "date": today, "amount": amount, "streak": streak,
                                    "balance": round(bal or 0, 8)})

        if path == "/api/reset":   # 演示用：只重置当前用户（主账号连同名下子账户数据）
            with LOCK:
                for m in DB.query("SELECT id FROM users WHERE parent_id=?", (uid,)):
                    DB.execute("DELETE FROM api_keys WHERE user_id=?", (m["id"],))
                    DB.execute("DELETE FROM usage WHERE user_id=? OR payer_id=?", (m["id"], m["id"]))
                    DB.execute("DELETE FROM sessions WHERE user_id=?", (m["id"],))
                    DB.execute("DELETE FROM tickets WHERE user_id=?", (m["id"],))
                    DB.execute("DELETE FROM users WHERE id=?", (m["id"],))
                DB.execute("DELETE FROM ticket_messages WHERE ticket_id IN (SELECT id FROM tickets WHERE user_id=?)", (uid,))
                DB.execute("DELETE FROM tickets WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM sub_invites WHERE owner_id=?", (uid,))
                DB.execute("DELETE FROM commissions WHERE partner_id=? OR buyer_id=?", (uid, uid))
                DB.execute("DELETE FROM payouts WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM redeem_logs WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM checkins WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM api_keys WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM usage WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM plans WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM orders WHERE user_id=?", (uid,))
                DB.execute("DELETE FROM invoices WHERE user_id=?", (uid,))
                if user.get("parent_id"):
                    return send(self, 200, {"ok": True})
                DB.execute("""UPDATE users SET balance=?, deduct_order='benefits_first', spend_cap=NULL,
                              referral_code=NULL, referred_by=NULL, partner=0,
                              commission_balance=0, total_commission=0 WHERE id=?""",
                           (SIGNUP_BONUS, uid))
                grant_signup(uid)
            return send(self, 200, {"ok": True})

        return send(self, 404, {"error": "not found"})


if __name__ == "__main__":
    ENV_PORT = os.environ.get("PORT")
    PORT = int(ENV_PORT or "8765")
    ON_CLOUD = bool(ENV_PORT) or bool(os.environ.get("RENDER") or os.environ.get("IS_RENDER"))
    HOST = "0.0.0.0" if ON_CLOUD else "127.0.0.1"
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    show = HOST
    print("=" * 60)
    print(" AI 模型聚合网关 · 分组计费版（P0+P1）  " + ("（云端）" if ON_CLOUD else "（本地）"))
    print(" 数据库   %s%s" % (DB.mode, "  [DATABASE_URL]" if DB.pg else "  [本地文件]"))
    print(" 分组     %s" % " / ".join(g["name"] for g in groups_all()))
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
