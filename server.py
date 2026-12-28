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
import sys
import contextlib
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
# 对外站点地址：本地开发可设 http://127.0.0.1:8811，公网默认 Render 域名。
# 客户端接入文档的 Base URL 从这里取，同一套代码本地/公网自动适配，不硬编码。
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://huige-model-gateway.onrender.com").rstrip("/")
LOCK = threading.RLock()
PBKDF2_ROUNDS = 100000
CST = timezone(timedelta(hours=8))

# ---- P0 整改开关（fail-closed：默认按"生产约束"收紧；原型演示需显式打开）----
# PRODUCTION=1 时：关闭演示重置/普通授信/未验证注册额度、验证码永不回显、充值只建待核单。
# 未设置时按"受控原型"运行，保留演示能力，但所有演示调用都不扣费、不触发真实上游。
def _env_flag(name, default=False):
    v = os.environ.get(name, "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default

PRODUCTION = _env_flag("PRODUCTION", False)
# 原型测试专用：允许 mock 调用走计费内核（仅本地金额、不碰真实上游/真实资金）。
# 默认关闭：演示调用不扣费。测试计费分项时显式设 ALLOW_MOCK_BILLING=1。
ALLOW_MOCK_BILLING = _env_flag("ALLOW_MOCK_BILLING", False)
# 独立凭据：备份与管理分开，均无默认值；缺配置即拒绝（fail-closed）
BACKUP_TOKEN = os.environ.get("BACKUP_TOKEN", "").strip()
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "").strip()
# 付费预算约束：单次请求可执行的最大费用、平台总预算、单次最大 token
MAX_CHARGE_PER_REQ = float(os.environ.get("MAX_CHARGE_PER_REQ", "5") or 5)
PLATFORM_BUDGET = float(os.environ.get("PLATFORM_BUDGET", "1000") or 1000)
MAX_TOKENS_PER_REQ = int(os.environ.get("MAX_TOKENS_PER_REQ", "32000") or 32000)
# N6：账号类接口限流（次数/窗口秒），可通过环境变量覆盖
RATE_LIMITS = {
    "/api/auth/register": (int(os.environ.get("RL_REGISTER", "5")), 300),
    "/api/auth/login":    (int(os.environ.get("RL_LOGIN", "10")), 300),
    "/api/auth/forgot":   (int(os.environ.get("RL_FORGOT", "3")), 300),
    "/api/auth/reset":    (int(os.environ.get("RL_RESET", "5")), 300),
    "/api/auth/verify":   (int(os.environ.get("RL_VERIFY", "10")), 300),
    "/api/auth/resend-verification": (int(os.environ.get("RL_RESEND", "3")), 300),
}
_RATE_BUCKETS = {}   # key=(path, ip) -> list[timestamp]
# 说明（2026-12-18 辉哥方向更正）：已撤销"亏损模型发布阻断 / 毛利率目标 / 亏损引流门槛"。
# 负毛利模型照常上架、照常接受真实请求、不改价；成本与客户扣费只做分账准确记录与差异告警。
# LOSS_LEADER_* 不再参与任何启用决策，保留空兼容占位仅为旧配置兼容读取，不做门槛。
# 未验证注册默认不发可用于真实上游的额度（生产强制 0）
SIGNUP_BONUS = 0.0 if PRODUCTION else 88.00     # 注册体验金（钱包）
VOUCHER_BONUS = 0.0 if PRODUCTION else 8.00     # 新人体验券（仅标准分组可用，30 天有效）
VOUCHER_DAYS = 30
SIGNUP_NOTICE = "已赠送体验金 %.2f 元 + ¥%.0f 新人体验券（标准分组专用）" % (SIGNUP_BONUS, VOUCHER_BONUS)

# ---------------------------------------------------------------- 计量口径（2026-12-18 方向更正）
# 金额固定舍入点：所有客户扣费/上游成本/差额一律 round 到 8 位小数（元），禁止在中途提前截断。
MONEY_DP = 8
# 客户价格版本：客户侧标价×分组折扣的算法版本（compute_cost 分项口径），用于对账可追溯。
PRICE_VERSION = os.environ.get("PRICE_VERSION", "client-tier-v1-20261218")
# 上游费率版本：移动云目录价快照版本（in2/out8/cache_read0.04 元/百万 token，白天档）。
RATE_VERSION = os.environ.get("RATE_VERSION", "moma-ds-v4flash-0731-day-v1-20261218")
# 对账币种：本系统一律人民币计价。
CURRENCY = os.environ.get("CURRENCY", "CNY")

def money(x):
    """统一金额舍入：固定 MONEY_DP 位，避免各处精度漂移。"""
    return round(float(x or 0), MONEY_DP)

ALL_TABLES = ["users", "sessions", "api_keys", "usage", "tickets", "reset_codes",
              "sysmeta", "groups", "models", "plans", "orders", "invoices",
              "sub_invites", "ticket_messages", "commissions", "payouts",
              "redeem_codes", "redeem_logs", "checkins", "email_verifications",
              "inbox", "captchas", "notify_prefs",
              "channel_routes", "upstreams", "key_pools",
              "receivables", "credit_grants", "rmb_wallet", "ops_records", "reservations", "verify_audits"]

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
    # 湖北移动2（goldlok）：上游结算价暂按标价估算，待账单核对；Key 只从环境变量读。
    _hb2 = {
        "base_url": "https://api.goldlok.net/v1", "key_env": "HUBEI_MOBILE2_API_KEY",
        "upstream_model": "GLM-5.3-Flash", "name": "GLM-5.3-Flash",
        "vendor": "湖北移动2", "group_id": "standard",
        "list_in": 2.0, "list_out": 10.0,
        "cost_in": 2.0, "cost_out": 10.0, "cost_cache_read": 0.2, "cost_cache_write": 2.0,
        "provider": "湖北移动2",
        "always_reasoning": True,   # GLM-5.3-Flash 强制思考：reasoning token 不受 max_tokens 钳制，预留需加余量
    }
    return {
        "GLM-5.3-Flash": _hb2,
        "glm-5.3-flash": _hb2,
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
ON_CLOUD = False   # 模块级默认；__main__ 启动时按 RENDER/IS_RENDER 覆盖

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


def unit_economics_note(model_id, group_id, list_in, list_out, spec):
    """单位经济性【记录】：计算客户售价 vs 上游成本的分账明细与差异标记。
    2026-12-18 方向更正：不再阻断发布、不再拒绝请求、不再设毛利率目标或亏损门槛。
    返回 (reason, detail)：reason 仅用于展示/告警（profitable / below_cost_noted），
    detail 含 sell_in/out、cost_in/out 与差额，供对账与差异告警使用。不改任何价格。"""
    pct = next((p for g, _n, p, _t, _s in GROUP_SEED if g == group_id), 0.0)
    ci = float(spec.get("cost_in") if spec.get("cost_in") is not None else 2.0)
    co = float(spec.get("cost_out") if spec.get("cost_out") is not None else 8.0)
    sell_in = float(list_in) * pct
    sell_out = float(list_out) * pct
    detail = {"model": model_id, "group": group_id, "pct": pct,
              "sell_in": round(sell_in, 6), "cost_in": ci, "diff_in": round(sell_in - ci, 6),
              "sell_out": round(sell_out, 6), "cost_out": co, "diff_out": round(sell_out - co, 6)}
    below = (sell_in + 1e-9 < ci) or (sell_out + 1e-9 < co)
    return ("below_cost_noted" if below else "profitable"), detail


# 兼容旧名：任何遗留调用都不再产生阻断语义
def unit_economics_gate(model_id, group_id, list_in, list_out, spec):
    reason, detail = unit_economics_note(model_id, group_id, list_in, list_out, spec)
    return True, reason, detail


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

def public_products():
    """生产只展示当前可下单的充值；演示环境保留完整原型商品。"""
    out = {"wallet": {"kind": "wallet", "name": "钱包充值"}}
    if not PRODUCTION:
        out.update(PRODUCTS)
    return out
TOPUP_METHODS = ["alipay", "wechat", "stripe", "crypto", "rmb"]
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
         upstream_cost REAL DEFAULT 0, via_upstream INTEGER DEFAULT 0, upstream_usage TEXT,
         request_model TEXT, upstream_model TEXT, usage_source TEXT DEFAULT 'unknown',
         usage_confirmed INTEGER DEFAULT 0, price_version TEXT, rate_version TEXT,
         currency TEXT DEFAULT 'CNY', provider_request_id TEXT)""",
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
    """CREATE TABLE IF NOT EXISTS email_verifications (
         email TEXT NOT NULL, code TEXT NOT NULL, expires REAL NOT NULL,
         used INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
         created REAL NOT NULL)""",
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
    """CREATE TABLE IF NOT EXISTS verify_audits (
         id TEXT PRIMARY KEY, order_id TEXT NOT NULL, user_id TEXT,
         operator TEXT, payment_ref TEXT, amount REAL, created REAL NOT NULL)""",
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
    # ---- P0-3 付费调用前原子额度预留
    """CREATE TABLE IF NOT EXISTS reservations (
         id TEXT PRIMARY KEY, user_id TEXT NOT NULL, payer_id TEXT, key_id TEXT,
         model TEXT, reserve_amount REAL NOT NULL, final_amount REAL,
         status TEXT NOT NULL, created REAL NOT NULL, settled REAL,
         layers TEXT, req_id TEXT, upstream_amount REAL NOT NULL DEFAULT 0)""",
    # N2：upstream_amount=按上游成本预留(平台预算口径)，reserve_amount=按客户扣费预留(用户/Key/子账号口径)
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
        ("email_verified", "INTEGER DEFAULT 0"),
    ],
    "tickets": [
        ("category", "TEXT"),
        ("priority", "TEXT"),
        ("updated", "REAL"),
        ("closed_at", "REAL"),
    ],
    "orders": [
        ("plan_days", "INTEGER DEFAULT 0"),
        ("plan_daily", "REAL"),
        ("verified_by", "TEXT"),
        ("ledger", "TEXT DEFAULT 'users'"),
        ("verify_ref", "TEXT"),
    ],
    "reset_codes": [
        ("attempts", "INTEGER DEFAULT 0"),
        ("request_ip", "TEXT"),
    ],
    "captchas": [
        ("verify_token", "TEXT"),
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
        ("request_model", "TEXT"),
        ("upstream_model", "TEXT"),
        ("usage_source", "TEXT DEFAULT 'unknown'"),
        ("usage_confirmed", "INTEGER DEFAULT 0"),
        ("price_version", "TEXT"),
        ("rate_version", "TEXT"),
        ("currency", "TEXT DEFAULT 'CNY'"),
        ("provider_request_id", "TEXT"),
    ],
}


class _SqliteTx:
    """SQLite 显式事务：BEGIN IMMEDIATE 拿写锁，提交/回滚。"""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        return False


class Store:
    def __init__(self):
        # 测试专用：DATABASE_URL=sqlite:///<路径> 走本地 SQLite（生产不会用此前缀）
        self._sqlite_url = DATABASE_URL.startswith("sqlite:///") if DATABASE_URL else False
        self.pg = bool(DATABASE_URL and _psycopg and not self._sqlite_url)
        self.conn = self._new_conn()
        self.mode = "postgres" if self.pg else "sqlite"
        self._tx_depth = 0   # 事务嵌套深度（同一连接，RLock 保护）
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
        db_file = DATABASE_URL[len("sqlite:///"):] if self._sqlite_url else DB_FILE
        conn = sqlite3.connect(db_file, check_same_thread=False)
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
        # 事务内不自动提交；外层 context manager 统一 COMMIT/ROLLBACK
        if not self.pg and self._tx_depth == 0:
            self.conn.commit()
        return cur

    def query(self, sql, params=()):
        cur = self._cursor(sql, params)
        return [dict(r) for r in cur.fetchall()]

    @contextlib.contextmanager
    def transaction(self):
        """原子事务：入账 / 订单 / 佣金 / 预留 / 结算必须同事务。
        - SQLite：BEGIN IMMEDIATE，拿写锁，COMMIT/ROLLBACK。
        - PG：psycopg 的 conn.transaction() 在 autocommit 连接上开显式事务块。
        调用方仍需持全局 LOCK（本进程串行），这里只保证 DB 层原子性。"""
        with LOCK:
            self._tx_depth += 1
            top = self._tx_depth == 1
            if not top:
                # 嵌套：复用外层事务
                try:
                    yield self
                finally:
                    self._tx_depth -= 1
                return
            if self.pg:
                ctx = self.conn.transaction()
            else:
                ctx = _SqliteTx(self.conn)
            try:
                with ctx:
                    yield self
            finally:
                self._tx_depth -= 1

    def rollback_point(self):
        """供失败回滚测试观测：当前事务深度。"""
        return self._tx_depth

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
            gid = first.get("group_id") or "standard"
            # 单位经济性【只记录不阻断】：负毛利照常上架、照常接受真实请求、不改价。
            # reason/detail 仅用于 sysmeta 差异告警与对账展示。
            reason, detail = unit_economics_note(mid, gid, lin, lout, first)
            self.execute("""INSERT INTO sysmeta(k,v) VALUES(?,?)
                            ON CONFLICT(k) DO UPDATE SET v=excluded.v""",
                         ("unit_econ_note_" + mid, json.dumps({"reason": reason, **detail})))
            note = "上游真实转发（%d 候选）：%s" % (len(cands), str(first.get("upstream_model") or mid))
            if reason == "below_cost_noted":
                note += " [成本倒挂·已记录差异告警，不影响上架]"
            self.execute("""INSERT INTO models(id,name,vendor,group_id,list_in,list_out,
                              list_cache_read,list_cache_write,note) VALUES(?,?,?,?,?,?,?,?,?)""",
                         (mid, first.get("name") or mid, first.get("vendor") or "上游总闸",
                          gid, lin, lout, round(lin * 0.1, 4), round(lin * 1.25, 4), note))

    def next_seq(self):
        with LOCK:
            row = self.one("SELECT v FROM sysmeta WHERE k='seq'")
            n = int(row["v"]) + 1 if row else 1
            self.execute("UPDATE sysmeta SET v=? WHERE k='seq'", (str(n),))
            return n


def validate_runtime(on_cloud):
    """N4 启动强校验：生产必需项缺失即拒绝启动；演示禁止真实上游；只输出存在性不输出值。"""
    required = []
    if PRODUCTION:
        required = ["DATABASE_URL", "ADMIN_TOKEN", "BACKUP_TOKEN"]
        if ALLOW_MOCK_BILLING:
            required.append("(ALLOW_MOCK_BILLING 不得与 PRODUCTION 同时开启)")
        missing = [k for k in required if k.startswith("(") or not os.environ.get(k, "").strip()]
        if missing:
            sys.stderr.write("启动失败：生产模式缺失必需配置 %s\n" % ", ".join(missing))
            sys.exit(2)
        if not UPSTREAM_REGISTRY:
            sys.stderr.write("启动失败：生产模式未配置任何可用上游(UPSTREAM_REGISTRY)\n")
            sys.exit(2)
    if on_cloud and not PRODUCTION:
        sys.stderr.write("启动失败：云端运行必须显式设置 PRODUCTION=1\n")
        sys.exit(2)
    # 演示模式禁止配置真实上游 Key（防演示误调真实付费上游）
    if not PRODUCTION:
        real_keys = [k for k in os.environ if k.endswith("_API_KEY") and
                     os.environ.get(k, "").strip() and k != "STUB_UPSTREAM_KEY"]
        # 注意：这里只判断"存在性"，绝不输出值
        if real_keys:
            sys.stderr.write("警告：演示模式检测到真实上游 Key 已配置（%s），将不使用\n" % ", ".join(real_keys))


# N4：启动强校验必须在连接数据库【之前】执行（此前 psycopg 缺失时 DB 初始化走 sqlite
# 兜底才“碰巧”先报校验错误；本机装回 psycopg 后，坏 DSN 会在校验前崩，遮蔽真实提示）。
validate_runtime(bool(os.environ.get("RENDER") or os.environ.get("IS_RENDER")))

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


def rate_limit(h, path):
    """N6：账号类接口限流。用真实 TCP 远端地址做 key（不用可伪造的 XFF）。
    返回 True=放行，False=超限。窗口内超过 max 次即拒绝。"""
    conf = RATE_LIMITS.get(path)
    if not conf:
        return True
    mx, window = conf
    real_ip = h.client_address[0] if h.client_address else "unknown"
    key = (path, real_ip)
    now = now_ts()
    with LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, [])
        # 清理窗口外记录
        cut = now - window
        bucket[:] = [t for t in bucket if t > cut]
        if len(bucket) >= mx:
            return False
        bucket.append(now)
        return True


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


def model_capability(mid):
    """P0-4：模型能力分级。real=已配置上游且 Key 就绪；demo=本地演示不扣费；unavailable=不可用。"""
    spec = UPSTREAM_REGISTRY.get(mid)
    if spec:
        # 有注册表还要确认至少能解析出候选与 Key（不实际调用）
        try:
            cands = resolve_candidates(spec)
            if cands and any(upstream_key(c) for c in cands):
                return "real"
        except Exception:
            pass
        return "unavailable"
    return "demo"


def models_with_capability(rows):
    """给模型列表附带 capability 字段；生产模式只保留 real（不展示演示/不可用能力）。"""
    out = []
    for m in rows:
        cap = model_capability(m["id"])
        if PRODUCTION and cap != "real":
            continue
        d = model_public(m)
        d["capability"] = cap
        d["streaming"] = "unverified"   # 流式未经端到端验证，不标真实流式
        out.append(d)
    return out


def available_raw_models(rows=None):
    """服务端可选模型：生产只保留已配置凭据的真实上游，历史统计仍可使用全量模型。"""
    rows = models_all() if rows is None else rows
    return rows if not PRODUCTION else [m for m in rows if model_capability(m["id"]) == "real"]


def public_pricing_groups():
    """只根据当前模型库生成公开价目；不把静态参考表当成可售商品。"""
    grouped = {}
    for m in models_with_capability(models_all()):
        grouped.setdefault(m["group_id"], []).append({
            "id": m["id"], "list_in": m["list_in"], "price_in": m["price_in"],
            "list_cache": m["list_cache_read"], "price_cache": m["price_cache_read"],
            "list_out": m["list_out"], "price_out": m["price_out"],
        })
    result = []
    for g in groups_all():
        rows = grouped.get(g["id"])
        if not rows:
            continue
        result.append({"id": g["id"], "name": g["name"], "pct": g["pct"],
                       "desc": g.get("tagline") or "", "endpoints": "/v1/chat/completions",
                       "models": rows})
    return result


def models_for_key(key):
    gid = key.get("group_id") or "standard"
    rows = [m for m in available_raw_models() if m["group_id"] == gid]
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


# ---------------------------------------------------------------- P0-3 付费调用前原子预留
def estimate_max_charge(model, body, msgs=None, spec=None):
    """N2 硬边界：保守估算最坏费用，超限则拒绝（不截断后放行）。
    输入 token 按字符数上界估算（2 字符≈1 token，保守），输出按请求 max_tokens 上限。
    返回 dict：ok / customer_charge / upstream_cost / in_tok / out_cap / reason。
    - 客户扣费用列表价×分组折扣；平台预算用上游成本（spec.cost_*），二者分开。
    - 任何维度超限 -> ok=False，调用方必须在请求上游前拒绝，绝不静默截断。"""
    try:
        req_out = int(body.get("max_tokens") or body.get("max_completion_tokens") or 0)
    except (TypeError, ValueError):
        req_out = -1
    if req_out < 0:
        return {"ok": False, "reason": "bad_max_tokens"}
    if req_out == 0:
        req_out = 1024                       # 未指定时给保守默认
    # 输入 token 保守估算：按 2 字符/token（比常见的 4 更保守），覆盖中文/代码
    in_est = 0
    if msgs:
        total_chars = sum(len(str(m.get("content") or "")) for m in msgs if isinstance(m, dict))
        in_est = max(1, (total_chars + 1) // 2)
    else:
        in_est = req_out
    # 硬边界：超限直接判定 over_limit，不做 min 截断
    if req_out > MAX_TOKENS_PER_REQ or in_est > MAX_TOKENS_PER_REQ:
        return {"ok": False, "reason": "token_limit_exceeded",
                "in_tok": in_est, "out_cap": req_out}
    # always_reasoning 模型：reasoning token 不受 max_tokens 钳制（GLM-5.3-Flash 实测），预留加余量；
    # 极短 prompt 的真实 in token 高于字符估算（'hi' 实测 15~18 token），in_est 设下限。
    def _spec_first(s):
        if isinstance(s, dict) and isinstance(s.get("candidates"), list) and s["candidates"]:
            return s["candidates"][0]
        return s if isinstance(s, dict) else {}
    _spec0 = _spec_first(spec)
    if _spec0.get("always_reasoning"):
        req_out_eff = req_out + 2048
        in_est = max(in_est, 16)
    else:
        req_out_eff = req_out
    # 客户侧最坏费用（列表价 × 折扣，缓存命中按 0 计=最贵）
    cust = compute_cost(model, in_est, req_out_eff, 0, 0)["charged"]
    if cust > MAX_CHARGE_PER_REQ:
        return {"ok": False, "reason": "charge_limit_exceeded",
                "in_tok": in_est, "out_cap": req_out, "customer_charge": round(cust, 8)}
    # 平台侧最坏上游成本：按 spec 的 cost_* 单价（spec 可能是多候选 list，取每个候选最坏值）
    cands = resolve_candidates(spec)
    if cands:
        def _c(v, fb):
            return float(v) if v is not None else fb
        # 多候选取最贵的单价，保守覆盖故障转移到高价候选的情况
        cin = max(_c(c.get("cost_in"), 2.0) for c in cands)
        cout = max(_c(c.get("cost_out"), 8.0) for c in cands)
        upstream = round((in_est * cin + req_out_eff * cout) / 1e6, 8)
    else:
        upstream = 0.0
    return {"ok": True, "customer_charge": round(cust, 8), "upstream_cost": upstream,
            "in_tok": in_est, "out_cap": req_out}


def _platform_spent():
    r = DB.one("SELECT v FROM sysmeta WHERE k='platform_reserved'")
    return float(r["v"]) if r else 0.0


def reserve_budget(uid, payer_id, key_id, group_id, model_id, customer_charge,
                   upstream_cost=0.0, key_quota=None, key_spent=0.0,
                   member=None, member_spent=0.0, req_id=""):
    """调付费上游【前】原子预留。两个口径分开：
    - 平台预算按【上游成本】预留（我方真实支出上限）；
    - 用户钱包/套餐、Key 封顶、子账号封顶按【客户扣费】预留。
    成功返回 (rid, layers)；不足返回 (None, err_code)。同一事务。"""
    customer_charge = round(float(customer_charge), 8)
    upstream_cost = round(float(upstream_cost), 8)
    if customer_charge <= 0 and upstream_cost <= 0:
        return "free_" + uuid.uuid4().hex[:12], []
    rid = "rsv_" + uuid.uuid4().hex[:12]
    with DB.transaction():
        # 1) 平台总预算按上游成本检查 + 累加
        cur = _platform_spent()
        if cur + upstream_cost > PLATFORM_BUDGET:
            return None, "platform_budget_exceeded"
        # 2) Key 消费封顶（客户扣费口径）
        if key_quota is not None:
            if (float(key_spent or 0) + customer_charge) > float(key_quota) + 1e-12:
                return None, "key_quota_exceeded"
        # 3) 子账号封顶（客户扣费口径）
        if member is not None and member.get("spend_cap") is not None:
            if member_spent + customer_charge > float(member["spend_cap"]) + 1e-12:
                return None, "member_quota_exhausted"
        # 4) 用户钱包/套餐按客户扣费预留
        layers = deduct_balance(payer_id, group_id, customer_charge)
        if layers is None:
            return None, "insufficient_user_quota"
        # 5) 平台预算按上游成本累加 + Key spent 按客户扣费累加 + 记录
        new_total = str(round(cur + upstream_cost, 8))
        if DB.one("SELECT v FROM sysmeta WHERE k='platform_reserved'"):
            DB.execute("UPDATE sysmeta SET v=? WHERE k='platform_reserved'", (new_total,))
        else:
            DB.execute("INSERT INTO sysmeta(k,v) VALUES('platform_reserved',?)", (new_total,))
        DB.execute("UPDATE api_keys SET spent=COALESCE(spent,0)+? WHERE id=?", (customer_charge, key_id))
        DB.execute("""INSERT INTO reservations(id,user_id,payer_id,key_id,model,reserve_amount,
                      upstream_amount,status,created,layers,req_id)
                      VALUES(?,?,?,?,?,?,?,'reserved',?,?,?)""",
                   (rid, uid, payer_id, key_id, model_id, customer_charge,
                    upstream_cost, now_ts(), jdump(layers), req_id))
    return rid, layers


def _refund_layers(uid, payer_id, layers, amount):
    """把 amount 按原扣费层比例退回（预留>实际结算时退差，释放时全退）。"""
    amount = round(float(amount), 8)
    if amount <= 0 or not layers:
        return
    total = round(sum(l["amount"] for l in layers), 8)
    if total <= 0:
        return
    for l in layers:
        share = round(amount * (l["amount"] / total), 8)
        if share <= 0:
            continue
        if l["layer"] == "wallet":
            DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?", (share, payer_id))
        elif l.get("plan_id"):
            DB.execute("UPDATE plans SET remaining=CASE WHEN total_credit < COALESCE(remaining,0)+? THEN total_credit ELSE COALESCE(remaining,0)+? END WHERE id=?",
                       (share, share, l["plan_id"]))
            if l["layer"] == "monthly":
                DB.execute("UPDATE plans SET daily_used=CASE WHEN 0 > COALESCE(daily_used,0)-? THEN 0 ELSE COALESCE(daily_used,0)-? END WHERE id=?",
                           (share, share, l["plan_id"]))


def settle_reservation(rid, actual_charge, actual_upstream_cost=0.0):
    """结算预留。客户扣费与上游成本分开结算：
    - 平台预算按实际上游成本冲抵预留；
    - 用户/Key 按实际客户扣费结算。
    若实际客户扣费 > 预留，或实际上游成本 > 预留成本：不得返回成功，标记 pending_reconcile，
    保留足额预留（不退还），等待人工对账，绝不虚报已扣金额。幂等。"""
    actual = round(float(actual_charge), 8)
    actual_up = round(float(actual_upstream_cost), 8)
    with DB.transaction():
        r = DB.one("SELECT * FROM reservations WHERE id=?", (rid,))
        if not r or r["status"] != "reserved":
            return False
        reserved = float(r["reserve_amount"])
        reserved_up = float(r.get("upstream_amount") or 0)
        # 超预留：不结算、不退款、标记待对账
        if actual > reserved + 1e-9 or actual_up > reserved_up + 1e-9:
            DB.execute("UPDATE reservations SET status='pending_reconcile', final_amount=? WHERE id=?",
                       (actual, rid))
            return False
        old_layers = jload(r.get("layers"), [])
        # 1) 退还客户预留 + 平台成本预留
        if reserved > 0:
            _refund_layers(r["user_id"], r["payer_id"], old_layers, reserved)
        DB.execute("UPDATE api_keys SET spent=CASE WHEN 0 > COALESCE(spent,0)-? THEN 0 ELSE COALESCE(spent,0)-? END WHERE id=?",
                   (reserved, reserved, r["key_id"]))
        cur = _platform_spent()
        DB.execute("UPDATE sysmeta SET v=? WHERE k='platform_reserved'",
                   (str(round(max(0.0, cur - reserved_up), 8)),))
        # 2) 按实际客户扣费重扣（真实分层）
        actual_layers = []
        if actual > 0:
            gid = (DB.one("SELECT group_id FROM api_keys WHERE id=?", (r["key_id"],)) or {}).get("group_id") or "standard"
            actual_layers = deduct_balance(r["payer_id"], gid, actual) or []
            DB.execute("UPDATE api_keys SET spent=COALESCE(spent,0)+? WHERE id=?",
                       (actual, r["key_id"]))
        cur2 = _platform_spent()
        if DB.one("SELECT v FROM sysmeta WHERE k='platform_reserved'"):
            DB.execute("UPDATE sysmeta SET v=? WHERE k='platform_reserved'",
                       (str(round(cur2 + actual_up, 8)),))
        else:
            DB.execute("INSERT INTO sysmeta(k,v) VALUES('platform_reserved',?)",
                       (str(round(actual_up, 8)),))
        DB.execute("UPDATE reservations SET final_amount=?,status='settled',settled=?,layers=? WHERE id=?",
                   (actual, now_ts(), jdump(actual_layers), rid))
    return True


def release_reservation(rid):
    """上游明确失败：全额退还预留，status=released。幂等。"""
    with DB.transaction():
        r = DB.one("SELECT * FROM reservations WHERE id=?", (rid,))
        if not r or r["status"] != "reserved":
            return False
        reserved = float(r["reserve_amount"])
        reserved_up = float(r.get("upstream_amount") or 0)
        layers = jload(r.get("layers"), [])
        _refund_layers(r["user_id"], r["payer_id"], layers, reserved)
        cur = _platform_spent()
        DB.execute("UPDATE sysmeta SET v=? WHERE k='platform_reserved'",
                   (str(round(max(0.0, cur - reserved_up), 8)),))
        DB.execute("UPDATE api_keys SET spent=CASE WHEN 0 > COALESCE(spent,0)-? THEN 0 ELSE COALESCE(spent,0)-? END WHERE id=?",
                   (reserved, reserved, r["key_id"]))
        DB.execute("UPDATE reservations SET final_amount=0,status='released',settled=? WHERE id=?",
                   (now_ts(), rid))
    return True


def mark_pending_reconcile(rid):
    """结果不明（超时/断连）：保留预留，标记待对账，不自动退款也不自动结算。"""
    with DB.transaction():
        r = DB.one("SELECT status FROM reservations WHERE id=?", (rid,))
        if not r or r["status"] != "reserved":
            return False
        DB.execute("UPDATE reservations SET status='pending_reconcile' WHERE id=?", (rid,))
    return True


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


class UpstreamIndeterminate(Exception):
    """上游结果不明（超时/连接断开）：可能已扣费，禁止盲目重试/转移。"""


def upstream_completion(model_id, spec, messages, body):
    """转发到上游总闸（移动云 MoMA，OpenAI 兼容 /v1/chat/completions）。
    返回 (reply, in_tok, out_tok, cache_read, cache_write, raw_usage)。
    明确失败抛 RuntimeError；结果不明抛 UpstreamIndeterminate。总闸 Key 只从环境变量读。"""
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
        # 明确失败（上游已答复失败）：可安全故障转移
        raise RuntimeError("upstream HTTP %d: %s" % (e.code, detail))
    except Exception as e:
        # N3：超时 / 连接断开 = 结果不明，上游可能已扣费，禁止盲目切下一家
        emsg = str(e).lower()
        if ("timed out" in emsg or "timeout" in emsg or "connection reset" in emsg
                or "remote end closed" in emsg or "connection aborted" in emsg
                or "broken pipe" in emsg or isinstance(e, TimeoutError)):
            raise UpstreamIndeterminate("upstream indeterminate: %s" % e)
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
        usage = dict(j.get("usage") or {})
        in_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        cache_read, cache_write = _cache_tokens_from_usage(usage)
    except Exception as e:
        raise RuntimeError("upstream bad response: %s | %s" % (e, raw[:200]))
    # 计量准确性：usage 是否由上游真实返回。缺失 token 时上面的字符数推算仅供展示，
    # 绝不能标记为"已确认用量"参与对账；这里显式落 _usage_confirmed=False。
    confirmed = in_tok > 0 and out_tok > 0
    if in_tok <= 0:
        in_tok = max(8, sum(len(str(m.get("content") or "")) for m in (messages or [])) // 2)
    if out_tok <= 0:
        out_tok = max(4, len(content) // 2)
    usage["_usage_confirmed"] = confirmed
    usage["_provider_request_id"] = str(j.get("id") or "")[:80]
    return content, in_tok, out_tok, cache_read, cache_write, usage


def upstream_completion_multi(model_id, spec, messages, body):
    """多候选故障转移（N3）：只对【明确失败】(4xx/5xx/key未配/坏响应) 切下一家。
    超时/连接断开=结果不明，默认立即停止转移抛 UpstreamIndeterminate，避免双重上游费用；
    仅当该候选显式配置 idempotent_key=true 时才允许对不明结果重试（供应商支持幂等键）。
    返回 (result_tuple, used_spec, attempts)。"""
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
        except UpstreamIndeterminate as e:
            msg = str(e)[:160]
            attempts.append({"provider": label, "ok": False, "indeterminate": True, "error": msg})
            # 只有显式声明幂等键的候选才允许对不明结果继续
            if candidate.get("idempotent_key") is True:
                last = msg
                continue
            raise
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


def _extract_messages(body, proto):
    msgs = body.get("messages") or []
    if not msgs and body.get("input"):
        msgs = [{"role": "user", "content": str(body["input"])}]
    if not msgs and body.get("prompt"):
        p = body["prompt"]
        if isinstance(p, list):
            p = "".join(str(x.get("text") or x.get("content") or "") for x in p if isinstance(x, dict))
        msgs = [{"role": "user", "content": str(p)}]
    if not msgs and proto == "gemini":
        parts = []
        for c in (body.get("contents") or []):
            for part in (c.get("parts") or []):
                parts.append(str(part.get("text") or ""))
        msgs = [{"role": "user", "content": " ".join(parts)}]
    return msgs


def gateway_call(h, body, proto="chat", model_override=None):
    """多协议共用的鉴权 / 限流 / 计费内核（P0-3/P0-4 重构）。
    返回 (ctx, err)。三段式：prepare(持锁,鉴权+能力校验+原子预留) → 网络(不持锁)
    → finalize(持锁,精确结算+落 usage)。调用方不再需要持有 LOCK。"""
    rid = getattr(h, "_rid", "req_" + uuid.uuid4().hex[:20])
    now = now_ts()

    # ---------- 阶段 A：鉴权 + 能力校验 + 原子预留（持锁，快，不碰网络）----------
    with LOCK:
        key, err = check_key(bearer(h), client_ip(h))
        if err:
            record_error(key, "", err, rid, now)
            return None, err
        model_id = str(model_override or body.get("model") or "")
        model = model_by_id(model_id)
        gid = key.get("group_id") or "standard"
        if not model or model["group_id"] != gid:
            err = (404, "model_not_found", "Model not found for this token's group: %s" % (model_id or "(empty)"))
            record_error(key, model_id, err, rid, now)
            return None, err
        allow = jload(key.get("allow_models"), None)
        if allow and model_id not in allow:
            err = (403, "model_not_allowed_for_key", "Model %s is not allowed for this key" % model_id)
            record_error(key, model_id, err, rid, now)
            return None, err
        payer, member = billing_context(key["user_id"])
        if member:
            if not payer or payer["status"] != "active":
                return None, (403, "account_disabled", "Master account disabled")
            if not payer.get("sub_enabled"):
                return None, (403, "sub_accounts_disabled", "Sub-accounts disabled")
        # 限流
        recent = DB.query("SELECT id FROM usage WHERE key_tail=? AND ts>? AND ok=1",
                          (key["tail"], now - 60))
        if len(recent) >= 20:
            return None, (429, "rate_limit_exceeded", "Rate limit exceeded (20/min)")
        msgs = _extract_messages(body, proto)
        spec = UPSTREAM_REGISTRY.get(model_id)
        # P0-4 能力校验：生产模式只认已配置且协议验证通过的能力；未配置能力不可用且不扣费
        if PRODUCTION and not spec:
            return None, (503, "capability_unavailable",
                          "Model %s has no configured upstream; capability unavailable in production" % model_id)
        if PRODUCTION and model_capability(model_id) != "real":
            return None, (503, "capability_unavailable",
                          "Model %s has no usable upstream credential; capability unavailable in production" % model_id)
        # P0-4 演示调用（mock）默认不扣费、不预留、不触发真实上游；
        # 仅 ALLOW_MOCK_BILLING=1 的原型测试下才让 mock 走计费内核（验证分项数学，非真实资金）。
        is_demo = (not spec) and not ALLOW_MOCK_BILLING
        billable = not is_demo
        max_charge = 0.0
        out_cap = 0
        reserve_id = None
        if billable:
            est = estimate_max_charge(model, body, msgs, spec)
            if not est.get("ok"):
                # 超硬边界：请求上游前拒绝，绝不静默截断后放行
                reason = est.get("reason")
                return None, (413, reason, "请求超出可执行上限，已拒绝（未调用上游）")
            max_charge = est["customer_charge"]
            out_cap = est["out_cap"]
            upstream_reserve = est["upstream_cost"]
            mspent = member_spent(member["id"]) if member else 0.0
            reserve_id, rerr = reserve_budget(
                key["user_id"], payer["id"], key["id"], gid, model_id, max_charge,
                upstream_cost=upstream_reserve,
                key_quota=key.get("quota"), key_spent=key.get("spent") or 0.0,
                member=member, member_spent=mspent, req_id=rid)
            if reserve_id is None:
                code_msg = {"platform_budget_exceeded": "平台上游成本预算已达上限",
                            "key_quota_exceeded": "该 Key 消费封顶已到（预留超额，零上游调用）",
                            "member_quota_exhausted": "子账号消费封顶已到",
                            "insufficient_user_quota": "余额不足以覆盖本次请求的最大费用"}
                out_code = "api_key_quota_exhausted" if rerr == "key_quota_exceeded" else rerr
                return None, (402, out_code, code_msg.get(rerr, "配额不足"))
        prep = {"rid": rid, "now": now, "key": key, "model": model, "model_id": model_id,
                "gid": gid, "payer": payer, "member": member, "msgs": msgs, "spec": spec,
                "is_demo": is_demo, "reserve_id": reserve_id, "max_charge": max_charge,
                "out_cap": out_cap}

    # ---------- 阶段 B：网络调用（不持全局锁）----------
    up_cost, raw_usage = 0.0, None
    attempts, used_provider, used_spec = [], None, None
    if spec:
        # N2：限制实际转发的请求体——输出 token 强制钳制到已预留的 out_cap，
        # 原始请求里的超大 max_tokens 绝不透传给上游（否则预留与实际不符）。
        fwd_body = dict(body)
        if out_cap:
            fwd_body["max_tokens"] = out_cap
            fwd_body["max_completion_tokens"] = out_cap
        try:
            result, used_spec, attempts = upstream_completion_multi(model_id, spec, msgs, fwd_body)
            reply, in_tok, out_tok, cache_read, cache_write, raw_usage = result
            used_provider = str(used_spec.get("provider") or used_spec.get("name") or "upstream")[:40]
        except (TimeoutError, UpstreamIndeterminate) as e:
            # 结果不明：已停止故障转移，预留转待对账，不自动退款、不重复请求上游
            with LOCK:
                if reserve_id: mark_pending_reconcile(reserve_id)
            return None, (504, "upstream_indeterminate", str(e)[:200])
        except Exception as e:
            emsg = str(e)
            # 明确失败（HTTP 4xx/5xx、key 未配、坏响应）：全额释放预留，可安全转移
            with LOCK:
                if reserve_id: release_reservation(reserve_id)
            return None, (502, "upstream_error", emsg[:300])
        up_cost = upstream_cost(used_spec, in_tok, out_tok, cache_read, cache_write)
    else:
        # 演示 mock：不预留、不扣费
        reply, in_tok, out_tok = mock_completion(model_id, msgs)
        if len(msgs) >= 3:
            cache_read, cache_write = in_tok // 2, 0
        else:
            cache_read, cache_write = 0, in_tok // 10

    # ---------- 阶段 C：结算 + 落 usage（同一原子事务 + request_id 幂等）----------
    with DB.transaction():
        # N3 幂等：同一 request_id 已落成功流水直接返回，不重复扣费/记账
        dup = DB.one("SELECT id,charged FROM usage WHERE request_id=? AND ok=1", (rid,))
        if dup:
            return {"rid": rid, "now": now, "model": model, "model_id": model_id, "gid": gid,
                    "reply": reply, "in_tok": in_tok, "out_tok": out_tok,
                    "cache_read": cache_read, "cache_write": cache_write,
                    "calc": compute_cost(model, in_tok, out_tok, cache_read, cache_write),
                    "layers": [], "proto": proto, "key": key, "via_upstream": bool(spec),
                    "is_demo": is_demo, "upstream_cost": up_cost, "raw_usage": raw_usage,
                    "used_provider": used_provider, "attempts": attempts,
                    "idempotent_replay": True}, None
        calc = compute_cost(model, in_tok, out_tok, cache_read, cache_write)
        actual = 0.0 if is_demo else calc["charged"]
        # 结算失败（实际费用超预留）→ 预留已标记待对账，不写成功流水、不返回成功
        if reserve_id:
            settled = settle_reservation(reserve_id, actual, up_cost)
            if not settled and not is_demo:
                return None, (409, "settlement_pending_reconcile",
                              "实际费用超出预留，已标记待对账，未计入余额；请勿重复提交")
        layers = [] if is_demo else jload(
            (DB.one("SELECT layers FROM reservations WHERE id=?", (reserve_id,)) or {}).get("layers"), [])
        dur_ms = max(1, int((time.time() - now) * 1000))
        client = str(body.get("client") or h.headers.get("X-Client-Name") or proto)[:40]
        stream_flag = 1 if body.get("stream") else 0
        # 计量元数据：来源(real/mock)、是否真实 usage、alias 前后模型、价格/费率版本、币种、上游请求号
        usage_source = "real" if spec else "mock"
        usage_confirmed = 1 if (spec and isinstance(raw_usage, dict) and raw_usage.get("_usage_confirmed")) else 0
        upstream_model = upstream_model_id(used_spec, model_id) if (spec and used_spec) else ""
        provider_rid = str((raw_usage or {}).get("_provider_request_id") or "")[:80] if isinstance(raw_usage, dict) else ""
        DB.execute("""INSERT INTO usage(id,ts,user_id,key_tail,model,in_tok,out_tok,cost,ok,
                      key_id,group_id,cache_read,cache_write,list_cost,discount,charged,
                      layers,breakdown,client,dur_ms,stream,request_id,err,payer_id,member_email,
                      upstream_cost,via_upstream,upstream_usage,
                      request_model,upstream_model,usage_source,usage_confirmed,
                      price_version,rate_version,currency,provider_request_id)
                      VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,'',?,?,?,?,?,
                      ?,?,?,?,?,?,?,?)""",
                   (uuid.uuid4().hex, now, key["user_id"], key["tail"], model_id,
                    in_tok, out_tok, actual, key["id"], gid,
                    cache_read, cache_write, calc["list_cost"], calc["pct"], actual,
                    jdump(layers), jdump(calc["breakdown"]), client, dur_ms,
                    stream_flag, rid, payer["id"], member["email"] if member else None,
                    up_cost, 1 if spec else 0,
                    jdump({"usage": raw_usage, "provider": used_provider, "attempts": attempts})
                    if (raw_usage or attempts) else None,
                    model_id, upstream_model, usage_source, usage_confirmed,
                    PRICE_VERSION, RATE_VERSION, CURRENCY, provider_rid))
    return {
        "rid": rid, "now": now, "model": model, "model_id": model_id, "gid": gid,
        "reply": reply, "in_tok": in_tok, "out_tok": out_tok,
        "cache_read": cache_read, "cache_write": cache_write,
        "calc": {**calc, "charged": actual}, "layers": layers, "proto": proto, "key": key,
        "via_upstream": bool(spec), "is_demo": is_demo, "upstream_cost": up_cost,
        "raw_usage": raw_usage, "used_provider": used_provider, "attempts": attempts,
        "usage_source": "real" if spec else "mock",
        "usage_confirmed": bool(spec and isinstance(raw_usage, dict) and raw_usage.get("_usage_confirmed")),
        "upstream_model": upstream_model, "price_version": PRICE_VERSION,
        "rate_version": RATE_VERSION, "currency": CURRENCY, "provider_request_id": provider_rid,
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


# ---------------------------------------------------------------- 管理后台数据聚合（只读，管理员令牌保护）
# 原则：只查询、不写库；密钥不进 URL/日志/响应；用户邮箱脱敏展示；口径与用户侧一致。
def admin_auth(h):
    """管理员鉴权：缺配置 fail-closed；只认 X-Admin-Token 头。返回 error 或 None。"""
    if not ADMIN_TOKEN:
        return (503, "ADMIN_DISABLED", "管理员凭据未配置")
    tok = (h.headers.get("X-Admin-Token", "") or "").strip()
    if not tok or tok != ADMIN_TOKEN:
        return (401, "BAD_ADMIN_TOKEN", "管理员口令错误")
    return None


def admin_overview():
    """全站 KPI 概览。"""
    with LOCK:
        n_users = DB.one("SELECT COUNT(*) n FROM users")["n"]
        n_keys = DB.one("SELECT COUNT(*) n FROM api_keys WHERE revoked=0 AND COALESCE(enabled,1)=1")["n"]
        today = cst_today()
        # 今日调用：按北京时间日期过滤（ts 是 epoch，先在 Python 侧算）
        rows = DB.query("SELECT ts, charged, ok, usage_source, usage_confirmed, upstream_cost FROM usage")
        today_rows = [r for r in rows if cst_date_of(r["ts"]) == today]
        ok_rows = [r for r in today_rows if r["ok"]]
        pending_orders = DB.one("SELECT COUNT(*) n FROM orders WHERE status='pending'")["n"]
        pending_recon = DB.one("SELECT COUNT(*) n FROM reservations WHERE status='pending_reconcile'")["n"]
        today_charged = money(sum(float(r.get("charged") or 0) for r in ok_rows))
        today_rate_cost = money(sum(float(r.get("upstream_cost") or 0)
                                    for r in ok_rows if r.get("usage_source") == "real" and r.get("usage_confirmed")))
        n_unconfirmed = sum(1 for r in today_rows if r.get("usage_source") == "real" and not r.get("usage_confirmed"))
    return {"users": n_users, "active_keys": n_keys, "today_calls": len(ok_rows),
            "today_charged": today_charged,
            "today_rate_cost": {"amount": today_rate_cost, "label": "费率计算成本（非上游实扣）"},
            "today_unconfirmed_usage": n_unconfirmed,
            "pending_orders": pending_orders, "pending_reconcile": pending_recon,
            "currency": CURRENCY}


def cst_date_of(ts):
    import datetime
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")


def admin_orders(status=None, limit=200):
    with LOCK:
        if status:
            rows = DB.query("SELECT * FROM orders WHERE status=? ORDER BY created DESC LIMIT ?", (status, limit))
        else:
            rows = DB.query("SELECT * FROM orders ORDER BY created DESC LIMIT ?", (limit,))
        emails = {r["id"]: None for r in rows}
        for r in rows:
            u = DB.one("SELECT email FROM users WHERE id=?", (r["user_id"],))
            emails[r["id"]] = mask_email(u["email"]) if u else None
    return {"orders": [{**r, "user_email": emails.get(r["id"])} for r in rows],
            "count": len(rows),
            "audits": admin_verify_audits(limit)}


def admin_verify_audits(limit=100):
    with LOCK:
        rows = DB.query("SELECT * FROM verify_audits ORDER BY created DESC LIMIT ?", (limit,))
    return rows


def admin_users(email=None, status=None, affiliate=None, limit=200):
    with LOCK:
        rows = DB.query("SELECT * FROM users ORDER BY created DESC LIMIT 500")
    out = []
    for u in rows:
        em = u.get("email") or ""
        if email and email.lower() not in em.lower(): continue
        if status and (u.get("status") or "active") != status: continue
        if affiliate == "partner" and not u.get("partner"): continue
        if affiliate == "referred" and not u.get("referred_by"): continue
        with LOCK:
            bal_rmb = DB.one("SELECT balance FROM rmb_wallet WHERE user_id=?", (u["id"],))
            nkeys = DB.one("SELECT COUNT(*) n FROM api_keys WHERE user_id=?", (u["id"],))["n"]
            paid = DB.one("SELECT COUNT(*) n, COALESCE(SUM(pay),0) amt FROM orders WHERE user_id=? AND status='paid'", (u["id"],))
            spent = DB.one("SELECT COALESCE(SUM(charged),0) amt FROM usage WHERE user_id=? AND ok=1", (u["id"],))
            ref = DB.one("SELECT email FROM users WHERE id=?", (u.get("referred_by") or "",))
        out.append({"id": u["id"], "email": mask_email(em), "status": u.get("status") or "active",
                    "created": u.get("created"), "is_sub": bool(u.get("parent_id")),
                    "partner": bool(u.get("partner")),
                    "balance": money(u.get("balance")), "rmb_balance": money((bal_rmb or {}).get("balance")),
                    "active_keys": nkeys, "paid_orders": paid["n"], "paid_amount": money(paid["amt"]),
                    "api_spent": money(spent["amt"]),
                    "referred_by": mask_email(ref["email"]) if ref else None,
                    "commission_balance": money(u.get("commission_balance")),
                    "total_commission": money(u.get("total_commission"))})
        if len(out) >= limit: break
    return {"users": out, "count": len(out)}


def admin_user_detail(uid):
    with LOCK:
        u = DB.one("SELECT * FROM users WHERE id=?", (uid,))
        if not u: return None
        keys = DB.query("SELECT id,name,tail,group_id,spent,quota,revoked FROM api_keys WHERE user_id=?", (uid,))
        orders = DB.query("SELECT id,kind,name,pay,credit,status,created FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 50", (uid,))
        plans = DB.query("SELECT id,kind,name,remaining,total_credit,valid_until,active FROM plans WHERE user_id=?", (uid,))
        usage = DB.query("SELECT ts,model,charged,upstream_cost,ok,usage_source,usage_confirmed FROM usage WHERE user_id=? ORDER BY ts DESC LIMIT 50", (uid,))
        comms = DB.query("SELECT id,order_id,order_pay,rate,amount,created FROM commissions WHERE partner_id=? ORDER BY created DESC LIMIT 50", (uid,))
        payouts = DB.query("SELECT id,kind,amount,status,created FROM payouts WHERE user_id=? ORDER BY created DESC LIMIT 50", (uid,))
        bal_rmb = DB.one("SELECT balance,frozen FROM rmb_wallet WHERE user_id=?", (uid,))
        ref = DB.one("SELECT email FROM users WHERE id=?", (u.get("referred_by") or "",))
    return {"user": {"id": u["id"], "email": mask_email(u["email"]), "status": u.get("status") or "active",
                     "created": u.get("created"), "partner": bool(u.get("partner")),
                     "balance": money(u.get("balance")), "rmb_balance": money((bal_rmb or {}).get("balance")),
                     "rmb_frozen": money((bal_rmb or {}).get("frozen")),
                     "referred_by": mask_email(ref["email"]) if ref else None},
            "keys": keys, "orders": orders, "plans": plans, "usage": usage,
            "commissions": comms, "payouts": payouts}


def admin_affiliates():
    """全站分销汇总：每个推广者的链接数/有效付费/带来付费/分成/提现。
    链接数 = sub_invites(该 owner 发出的邀请) + 推广码链接(referral_code 存在即1)。"""
    with LOCK:
        partners = DB.query("SELECT id,email,referral_code,commission_balance,total_commission,created FROM users WHERE partner=1")
        rows = []
        for p in partners:
            pid = p["id"]
            valid_paid = DB.one("""SELECT COUNT(DISTINCT b.id) c FROM users b WHERE b.referred_by=?
                                   AND EXISTS(SELECT 1 FROM orders o WHERE o.user_id=b.id AND o.status='paid' AND o.pay>0)""", (pid,))["c"]
            refs = DB.one("SELECT COUNT(*) c FROM users WHERE referred_by=?", (pid,))["c"]
            paid = DB.one("""SELECT COUNT(*) c, COALESCE(SUM(o.pay),0) amt FROM orders o
                             JOIN users b ON b.id=o.user_id WHERE b.referred_by=? AND o.status='paid'""", (pid,))
            invites = DB.one("SELECT COUNT(*) c FROM sub_invites WHERE owner_id=?", (pid,))["c"]
            withdrawn = DB.one("SELECT COALESCE(SUM(amount),0) amt FROM payouts WHERE user_id=? AND status='paid'", (pid,))
            comm = DB.one("SELECT COALESCE(SUM(amount),0) amt FROM commissions WHERE partner_id=?", (pid,))
            lv = level_for(valid_paid)
            rows.append({"id": pid, "email": mask_email(p["email"]), "code": p.get("referral_code"),
                         "level": lv["code"], "level_name": lv["name"], "rate": lv["rate"],
                         "valid_paid_users": valid_paid, "referred_users": refs,
                         "invite_links": invites, "referral_link": bool(p.get("referral_code")),
                         "paid_orders": paid["c"], "brought_revenue": money(paid["amt"]),
                         "commission_total": money(comm["amt"]),
                         "commission_balance": money(p.get("commission_balance")),
                         "withdrawn": money(withdrawn["amt"]),
                         "expected_commission": money(float(paid["amt"]) * lv["rate"]),
                         "created": p.get("created")})
    total = {"partners": len(rows), "total_referred": sum(r["referred_users"] for r in rows),
             "total_brought_revenue": money(sum(r["brought_revenue"] for r in rows)),
             "total_commission": money(sum(r["commission_total"] for r in rows)),
             "total_withdrawn": money(sum(r["withdrawn"] for r in rows))}
    return {"affiliates": rows, "total": total}


def admin_affiliate_chain(pid):
    """单个推广者的链路明细 + 分成核对。"""
    with LOCK:
        u = DB.one("SELECT * FROM users WHERE id=?", (pid,))
        if not u: return None
        refs = DB.query("SELECT id,email,created FROM users WHERE referred_by=? ORDER BY created DESC", (pid,))
        chain = []
        for b in refs:
            paid = DB.query("SELECT id,pay,created FROM orders WHERE user_id=? AND status='paid'", (b["id"],))
            comm = DB.one("SELECT COALESCE(SUM(amount),0) amt FROM commissions WHERE partner_id=? AND buyer_id=?", (pid, b["id"]))
            chain.append({"user_id": b["id"], "email": mask_email(b["email"]), "created": b["created"],
                          "paid_orders": paid, "paid_amount": money(sum(float(o["pay"]) for o in paid)),
                          "commission": money(comm["amt"])})
        comms = DB.query("SELECT * FROM commissions WHERE partner_id=? ORDER BY created DESC", (pid,))
    return {"affiliate": {"id": pid, "email": mask_email(u["email"]), "code": u.get("referral_code"),
                          "level": level_for(sum(1 for c in chain if c["paid_orders"]))},
            "chain": chain, "commissions": comms,
            "check": {"commission_sum": money(sum(float(c["amount"]) for c in comms)),
                      "expected_sum": money(sum(c["paid_amount"] for c in chain) * (level_for(sum(1 for c in chain if c["paid_orders"]))["rate"]))}}


def admin_commissions(limit=200):
    with LOCK:
        rows = DB.query("SELECT * FROM commissions ORDER BY created DESC LIMIT ?", (limit,))
        names = {}
        for r in rows:
            for key, uid in (("partner", r.get("partner_id")), ("buyer", r.get("buyer_id"))):
                if uid and (key, uid) not in names:
                    u = DB.one("SELECT email FROM users WHERE id=?", (uid,))
                    names[(key, uid)] = mask_email(u["email"]) if u else None
    return {"commissions": [{**r, "partner_email": names.get(("partner", r.get("partner_id"))),
                             "buyer_email": names.get(("buyer", r.get("buyer_id")))} for r in rows],
            "sum_amount": money(sum(float(r["amount"]) for r in rows)),
            "count": len(rows)}


def admin_payouts(limit=200):
    with LOCK:
        rows = DB.query("SELECT * FROM payouts ORDER BY created DESC LIMIT ?", (limit,))
        names = {}
        for r in rows:
            if r["user_id"] not in names:
                u = DB.one("SELECT email FROM users WHERE id=?", (r["user_id"],))
                names[r["user_id"]] = mask_email(u["email"]) if u else None
    return {"payouts": [{**r, "user_email": names.get(r["user_id"])} for r in rows],
            "pending": sum(1 for r in rows if r["status"] == "pending"),
            "readonly": True}  # 提现确认先不做，只展示队列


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
    valid = {m["id"] for m in available_raw_models() if m["group_id"] == gid}
    picked = [x for x in v if x in valid]
    return jdump(picked) if picked else None


# ---------------------------------------------------------------- 账户 / 余额业务
def grant_signup(uid, now=None):
    """注册赠送：¥8 新人体验券（仅标准分组，30 天有效）。生产模式不发可用于上游的额度。"""
    if VOUCHER_BONUS <= 0:
        return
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


VERIFY_CODE_TTL = 24 * 3600          # 邮箱验证码有效期
VERIFY_MAX_ATTEMPTS = 5              # 单个验证码最大尝试次数


def create_email_verification(email, now=None):
    """为邮箱创建新的验证码（先清旧码，防堆积）。返回 6 位数字码。"""
    now = now or now_ts()
    code = "%06d" % (uuid.uuid4().int % 1000000)
    DB.execute("DELETE FROM email_verifications WHERE email=?", (email,))
    DB.execute("""INSERT INTO email_verifications(email,code,expires,used,attempts,created)
                  VALUES(?,?,?,0,0,?)""", (email, code, now + VERIFY_CODE_TTL, now))
    return code


def send_verification_mail(email, code, link=""):
    """发送邮箱验证邮件（验证码 + 一键验证链接）。返回 (ok, msg)。"""
    body = (
        "欢迎注册模型网关！\n\n"
        "你的邮箱验证码：%s\n"
        "有效期 24 小时；请勿转发给他人。\n\n"
    ) % code
    if link:
        body += "也可以直接点击链接完成验证：\n%s\n\n" % link
    body += "验证后即可使用签到、兑换等功能；充值到账后即可调用全部可用模型。\n\n—— 模型网关"
    if not mailer or not mailer.enabled():
        return False, "未配置邮箱授权码"
    return mailer.send_text(email, "【模型网关】邮箱验证", body)


def _order_params(product, amount):
    """解析商品参数，返回 (kind, name, pay, credit, days, daily)。"""
    if product == "wallet":
        try:
            amt = round(float(amount), 2)
        except (TypeError, ValueError):
            raise ValueError("充值金额不正确")
        if amt < 1 or amt > 100000:
            raise ValueError("充值金额需在 1 ~ 100000 元之间")
        return "wallet", "钱包充值", amt, amt, 0, None
    if PRODUCTION:
        raise ValueError("生产环境暂未开通套餐购买，请选择钱包充值")
    p = PRODUCTS.get(product)
    if not p:
        raise ValueError("未知商品")
    return p["kind"], p["name"], p["price"], p["credit"], p["days"], p["daily"]


def create_pending_order(uid, product, amount=None, method="alipay", ledger="users"):
    """扫码下单只创建待核订单，零余额变化 / 零开票 / 零佣金。
    真实到账必须走管理员核销（verify_order），且款项与收款流水核对一致。
    ledger='users' 入用户钱包余额；ledger='rmb' 入人民币钱包账本（互不混淆）。
    子账户禁止充值/买套餐。"""
    ensure_not_sub(uid)
    if method not in TOPUP_METHODS:
        raise ValueError("不支持的支付方式")
    if ledger not in ("users", "rmb"):
        raise ValueError("账本类型无效")
    kind, name, pay, credit, days, daily = _order_params(product, amount)
    now = now_ts()
    oid = "ORD" + str(DB.next_seq()).zfill(4)
    # 待核订单：status=pending，paid_at=NULL，invoiced=0；套餐天数/日额度随单保存供核销入账
    DB.execute("""INSERT INTO orders(id,user_id,kind,name,pay,credit,method,status,created,paid_at,invoiced,
                  plan_days,plan_daily,ledger) VALUES(?,?,?,?,?,?,?,'pending',?,NULL,0,?,?,?)""",
               (oid, uid, kind, name, pay, credit, method, now, days, daily, ledger))
    u = DB.one("SELECT balance FROM users WHERE id=?", (uid,))
    return {"ok": True, "status": "pending",
            "order": {"id": oid, "name": name, "pay": pay, "credit": credit,
                      "method": method, "status": "pending", "created": now},
            "balance": round(u["balance"] or 0, 4),
            "notice": "订单已创建，待管理员核对收款流水后入账；未核销前余额不变、不可开票。"}


def verify_order(oid, operator, expected_pay=None, payment_ref=None):
    """管理员核销唯一入口。只有原子把订单从 pending 翻到 paid 且 rowcount==1 的请求
    才入账/发套餐/计佣金；其余并发请求一律判为已核销，绝不再入账第二次。
    账本按订单 ledger 区分：users=用户钱包余额，rmb=人民币钱包账本。
    入账 + 订单状态 + 佣金 + 审计在同一事务，失败整体回滚。
    payment_ref=交易凭据引用（流水号），operator=操作人，now=时间，全部落审计。
    返回 (result, code)：code in (None,'not_found','already_verified','bad_status','pay_mismatch')。"""
    with DB.transaction():
        o = DB.one("SELECT * FROM orders WHERE id=?", (oid,))
        if not o:
            return None, "not_found"
        if o["status"] == "paid":
            return {"ok": True, "already_verified": True, "order": oid}, "already_verified"
        if o["status"] != "pending":
            return None, "bad_status"
        if expected_pay is not None and abs(float(o["pay"]) - float(expected_pay)) > 1e-6:
            return None, "pay_mismatch"
        now = now_ts()
        # 原子 CAS：仅当仍为 pending 才翻转；rowcount 必须为 1，否则并发下已被他人核销
        cur = DB.execute("""UPDATE orders SET status='paid', paid_at=?, verified_by=?, verify_ref=?
                            WHERE id=? AND status='pending'""",
                         (now, operator, str(payment_ref or "")[:120], oid))
        if getattr(cur, "rowcount", 0) != 1:
            # 并发：另一请求已抢先翻转，本请求不得入账
            return {"ok": True, "already_verified": True, "order": oid,
                    "note": "并发核销，订单已被其他请求处理"}, "already_verified"
        # 入账：按账本分流（users 钱包 / rmb 人民币钱包）
        ledger = o.get("ledger") or "users"
        if o["kind"] == "wallet":
            if ledger == "rmb":
                DB.execute("""INSERT INTO rmb_wallet(user_id,balance,frozen,updated) VALUES(?,?,0,?)
                              ON CONFLICT(user_id) DO UPDATE SET
                              balance=rmb_wallet.balance+excluded.balance, updated=excluded.updated""",
                           (o["user_id"], o["credit"], now))
            else:
                DB.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE id=?",
                           (o["credit"], o["user_id"]))
        else:
            DB.execute("""INSERT INTO plans(id,user_id,kind,name,total_credit,remaining,daily_allowance,
                          daily_used,daily_date,scope_group,valid_from,valid_until,active,created)
                          VALUES(?,?,?,?,?,?,?,0,NULL,NULL,?,?,1,?)""",
                       ("pl_" + uuid.uuid4().hex[:10], o["user_id"], o["kind"], o["name"],
                        o["credit"], o["credit"], o.get("plan_daily"), now,
                        now + (o.get("plan_days") or 30) * 86400, fmt_ts(now)))
        # 佣金同事务（仅首次成功核销调用）
        pay_commission(o["user_id"], oid, o["pay"], now)
        # 审计：凭据引用 + 操作人 + 时间 + 账本
        DB.execute("""INSERT INTO verify_audits(id,order_id,user_id,operator,payment_ref,amount,created)
                      VALUES(?,?,?,?,?,?,?)""",
                   ("va_" + uuid.uuid4().hex[:12], oid, o["user_id"], operator,
                    str(payment_ref or "")[:120], o["pay"], now))
        return {"ok": True, "already_verified": False, "order": oid, "ledger": ledger,
                "operator": operator, "payment_ref": payment_ref, "credit": o["credit"],
                "paid_at": now}, None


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
        visible = models_with_capability(ms)
        gs = [g for g in groups_all() if any(m["group_id"] == g["id"] for m in visible)]
        dash = dashboard_payload(uid, u, sub, rows, ms, groups_all())
    ok_rows = [r for r in rows if r["ok"]]
    total_cost = sum(r["charged"] or 0 for r in ok_rows)
    list_total = sum(r["list_cost"] or 0 for r in ok_rows)
    return {
        "balance": round(payer["balance"] or 0, 8),
        "deduct_order": u["deduct_order"] or "benefits_first",
        "sub": ({"parent_email": payer.get("email"),
                 "spend_cap": u.get("spend_cap"), "spent": mspent} if sub else None),
        "is_sub": sub,
        "email_verified": int(u.get("email_verified") or 0),
        "sub_enabled": bool(u.get("sub_enabled")),
        "total_calls": len(rows), "ok_calls": len(ok_rows),
        "total_cost": round(total_cost, 8),
        "list_cost": round(list_total, 8),
        "savings": round(list_total - total_cost, 8),
        "cache_tokens": sum(r["cache_read"] or 0 for r in ok_rows),
        "active_keys": nkeys,
        "paid_orders": norders,
        "plans": plans,
        "groups": gs,
        "models": visible,
        "production": PRODUCTION,
        "products": public_products(),
        "dash": {**dash, "models_count": len(visible), "groups_count": len(gs)},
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
        if path in ("/clients", "/clients.html"):
            return serve_file(self, "clients.html")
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
        if path == "/api/public/config":
            # 公开站点配置：客户端接入文档据此生成 Base URL，本地/公网自动适配。
            # 只返回非敏感信息，绝不含密钥/数据库连接串。
            return send(self, 200, {"base_url": PUBLIC_BASE_URL,
                                    "api_base": PUBLIC_BASE_URL + "/v1",
                                    "console_url": PUBLIC_BASE_URL + "/console",
                                    "currency": CURRENCY,
                                    "production": PRODUCTION,
                                    "signup_bonus": SIGNUP_BONUS,
                                    "voucher_bonus": VOUCHER_BONUS,
                                    "products": public_products(),
                                    "models_url": PUBLIC_BASE_URL + "/v1/models"})

        # ---- 备份导出（P0-2：独立凭据、无默认值、只走授权头、缺配置拒绝）
        if path == "/api/backup/export":
            if not BACKUP_TOKEN:
                return send(self, 503, {"error": {"message": "备份凭据未配置", "code": "BACKUP_DISABLED"}})
            got = self.headers.get("X-Backup-Token", "").strip()
            # 不再接受 URL query 凭据（防日志/浏览器历史泄露）
            if not got or got != BACKUP_TOKEN:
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
                for pub in models_with_capability(models_for_key(key)):
                    data.append({"id": pub["id"], "object": "model", "owned_by": pub["vendor"],
                                 "group": pub["group_id"], "price_in": pub["price_in"],
                                 "price_out": pub["price_out"], "list_in": pub["list_in"],
                                 "list_out": pub["list_out"], "capability": pub["capability"],
                                 "streaming": pub["streaming"]})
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
            return send(self, 200, {"groups": public_pricing_groups() if PRODUCTION else PRICING_GROUPS,
                                    "currency": "CNY", "unit": "元 / 百万 token",
                                    "production": PRODUCTION,
                                    "source": "live_catalog" if PRODUCTION else "reference_prototype"})

        # 落地页公开拉价目（无登录）
        if path == "/api/overview" and not auth_user(self):
            with LOCK:
                return send(self, 200, {"public": True,
                                        "production": PRODUCTION,
                                        "models": models_with_capability(models_all())})

        # ---- 邮箱验证（公开：邮件链接与注册后表单共用）
        if path == "/api/auth/verify":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
            from urllib.parse import unquote as _unquote
            email = _unquote(q.get("email", [""])[0]).strip().lower()
            code = str(q.get("code", [""])[0]).strip()
            with DB.transaction():
                u = DB.one("SELECT id,status,email_verified FROM users WHERE email=?", (email,))
                if not u:
                    return send(self, 400, api_error("验证链接无效或已过期", "BAD_VERIFY"))
                if u["status"] != "active":
                    return send(self, 403, api_error("账号已被冻结", "FROZEN"))
                if u["email_verified"]:
                    DB.execute("DELETE FROM email_verifications WHERE email=?", (email,))
                    return send(self, 200, {"ok": True, "already": True,
                                            "notice": "该邮箱已完成验证，无需重复操作"})
                row = DB.one("""SELECT code,expires,used,attempts FROM email_verifications
                                WHERE email=? ORDER BY created DESC LIMIT 1""", (email,))
                if not row or row["used"] or row["expires"] < now_ts():
                    return send(self, 400, api_error("验证码无效或已过期，请在控制台重新获取", "BAD_VERIFY"))
                if int(row.get("attempts") or 0) >= VERIFY_MAX_ATTEMPTS:
                    DB.execute("UPDATE email_verifications SET used=1 WHERE email=?", (email,))
                    return send(self, 400, api_error("尝试次数过多，验证码已作废，请重新获取", "TOO_MANY_ATTEMPTS"))
                if row["code"] != code:
                    DB.execute("UPDATE email_verifications SET attempts=COALESCE(attempts,0)+1 WHERE email=?", (email,))
                    return send(self, 400, api_error("验证码不正确", "BAD_VERIFY"))
                DB.execute("UPDATE email_verifications SET used=1 WHERE email=?", (email,))
                DB.execute("UPDATE users SET email_verified=1 WHERE id=?", (u["id"],))
            return send(self, 200, {"ok": True, "already": False,
                                    "notice": "邮箱验证成功！签到、兑换等功能已可用。"})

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

        # ===== 管理后台（只读，X-Admin-Token；用户管理/提现只读，禁用账户/调额/确认提现未开放）
        # 必须放在 auth_user 之前：admin 用独立令牌，不依赖用户登录态。
        _admin_get = ("/api/admin/overview", "/api/admin/orders", "/api/admin/users",
                      "/api/admin/commissions", "/api/admin/payouts", "/api/admin/affiliates")
        if path in _admin_get or path.startswith("/api/admin/user/") or path.startswith("/api/admin/affiliate/"):
            err = admin_auth(self)
            if err:
                return send(self, err[0], api_error(err[2], err[1]))
            try:
                if path == "/api/admin/overview":
                    return send(self, 200, {"ok": True, **admin_overview()})
                if path == "/api/admin/orders":
                    return send(self, 200, {"ok": True, **admin_orders(q.get("status", [None])[0])})
                if path == "/api/admin/users":
                    return send(self, 200, {"ok": True, **admin_users(
                        email=q.get("email", [None])[0], status=q.get("status", [None])[0],
                        affiliate=q.get("affiliate", [None])[0])})
                if path.startswith("/api/admin/user/"):
                    uid = path[len("/api/admin/user/"):]
                    detail = admin_user_detail(uid)
                    return send(self, 200, {"ok": True, **detail}) if detail else send(self, 404, api_error("用户不存在", "USER_NOT_FOUND"))
                if path == "/api/admin/affiliates":
                    return send(self, 200, {"ok": True, **admin_affiliates()})
                if path.startswith("/api/admin/affiliate/"):
                    pid = path[len("/api/admin/affiliate/"):]
                    if pid.endswith("/chain"):
                        pid = pid[:-6]
                    detail = admin_affiliate_chain(pid)
                    return send(self, 200, {"ok": True, **detail}) if detail else send(self, 404, api_error("推广者不存在", "AFFILIATE_NOT_FOUND"))
                if path == "/api/admin/commissions":
                    return send(self, 200, {"ok": True, **admin_commissions()})
                if path == "/api/admin/payouts":
                    return send(self, 200, {"ok": True, **admin_payouts()})
            except Exception as e:
                return send(self, 500, api_error("后台数据查询失败：%s" % str(e)[:120], "ADMIN_QUERY_ERROR"))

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
                                             "email_verified": int(user.get("email_verified") or 0),
                                             "parent_email": (payer or {}).get("email") if member else None}})

        # ---- P7 企业版 / 运营层通用记录
        if path in ("/api/enterprise/customers", "/api/enterprise/credits", "/api/enterprise/logs",
                    "/api/enterprise/usage", "/api/enterprise/bills", "/api/enterprise/quote",
                    "/api/analytics", "/api/marketing/dashboard", "/api/agent-ops",
                    "/api/deployment", "/api/edge-pool", "/api/service-status",
                    "/api/support/admin/conversations"):
            if PRODUCTION:
                return send(self, 503, api_error("原型运营记录未接入生产服务，当前不可用", "PROTOTYPE_ONLY"))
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
            if PRODUCTION:
                return send(self, 503, api_error("原型渠道配置未接入生产路由，当前不可用", "PROTOTYPE_ONLY"))
            with LOCK:
                rows = DB.query("SELECT id,name,match_model,upstream_id,enabled,priority,created FROM channel_routes WHERE user_id=? ORDER BY priority DESC,created DESC",(uid,))
            return send(self, 200, {"routes": [dict(r) for r in rows]})
        if path == "/api/channel/upstream":
            if PRODUCTION:
                return send(self, 503, api_error("原型渠道配置未接入生产路由，当前不可用", "PROTOTYPE_ONLY"))
            with LOCK:
                rows = DB.query("SELECT id,name,base_url,group_id,status,latency_ms,created FROM upstreams WHERE user_id=? ORDER BY created DESC",(uid,))
            return send(self, 200, {"upstreams": [dict(r) for r in rows]})
        if path == "/api/channel/key-pools":
            if PRODUCTION:
                return send(self, 503, api_error("原型渠道配置未接入生产路由，当前不可用", "PROTOTYPE_ONLY"))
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
                                    "models": models_with_capability(models_all()),
                                    "mode": "production" if PRODUCTION else "prototype"})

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
                                    "week_bonus": CHECKIN_WEEK_BONUS, "is_sub": is_sub,
                                    "email_verified": int(user.get("email_verified") or 0)})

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
                                    "expires_in": 300, "notice": "请计算题目答案后继续；验证码 5 分钟内有效。"})

        if path == "/api/registration-captcha/verify":
            cid = str(body.get("challenge_id") or "")
            ans = str(body.get("answer") or "").strip()
            with LOCK:
                row = DB.one("SELECT * FROM captchas WHERE id=?", (cid,))
                if not row or row["expires"] < now_ts() or row["used"]:
                    return send(self, 400, api_error("验证码错误或已过期", "CAPTCHA_INVALID"))
                if row["answer"] != ans:
                    return send(self, 400, api_error("验证码错误或已过期", "CAPTCHA_INVALID"))
                # 答对才签发服务端随机 token；注册时须匹配，无法靠猜 cid 绕过
                vtok = uuid.uuid4().hex
                DB.execute("UPDATE captchas SET verify_token=? WHERE id=?", (vtok, cid))
            return send(self, 200, {"ok": True, "captcha_token": "ok:%s:%s" % (cid, vtok)})

        # ---------------- 注册（无需登录）
        if path == "/api/auth/register":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
            email = str(body.get("email", "")).strip().lower()
            pw = str(body.get("password", ""))
            pw2 = str(body.get("password2", ""))
            if "@" not in email or len(email) > 120:
                return send(self, 400, {"error": {"message": "邮箱格式不正确", "code": "BAD_EMAIL"}})
            if len(pw) < 6:
                return send(self, 400, {"error": {"message": "密码至少 6 位", "code": "BAD_PASSWORD"}})
            if pw2 and pw != pw2:
                return send(self, 400, {"error": {"message": "两次输入的密码不一致", "code": "PASSWORD_MISMATCH"}})
            invite_tok = str(body.get("invite") or "").strip()
            ref_code = str(body.get("ref") or "").strip().upper()
            username = str(body.get("username") or "").strip().lower()[:32]
            cap_tok = str(body.get("captcha_token") or "").strip()
            # 验证码改为可选：带 token 才校验（防滥用交给邮箱验证 + 接口限流）
            if cap_tok.startswith("ok:"):
                parts = cap_tok.split(":", 2)
                cid = parts[1] if len(parts) >= 2 else ""
                vtok = parts[2] if len(parts) >= 3 else ""
                with LOCK:
                    crow = DB.one("SELECT * FROM captchas WHERE id=?", (cid,))
                    if (not crow or crow["used"] or crow["expires"] < now_ts()
                            or not vtok or crow.get("verify_token") != vtok):
                        return send(self, 400, api_error("验证码无效、已使用或已过期", "CAPTCHA_INVALID"))
                    # 原子消费：仅 used=0 且未过期才能翻到 1，防重放
                    cur = DB.execute("UPDATE captchas SET used=1 WHERE id=? AND used=0 AND expires>?",
                                     (cid, now_ts()))
                    if getattr(cur, "rowcount", 0) != 1:
                        return send(self, 400, api_error("验证码无效、已使用或已过期", "CAPTCHA_INVALID"))
            now = now_ts()
            with LOCK:
                if DB.one("SELECT id FROM users WHERE email=?", (email,)):
                    return send(self, 409, {"error": {"message": "该邮箱已注册", "code": "DUPLICATE"}})
                if username and DB.one("SELECT id FROM users WHERE lower(username)=?", (username,)):
                    return send(self, 409, api_error("用户名已被占用", "USERNAME_TAKEN"))
                parent_id = None
                referred_by = None
                notice = ("账号已开通。邮箱验证前不发放可用于付费调用的额度。"
                          if PRODUCTION else SIGNUP_NOTICE)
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
                vcode = None
                if not parent_id and PRODUCTION:
                    vcode = create_email_verification(email)
                    welcome = ("你的账号已开通。验证邮件已发送到你的邮箱（24 小时内有效），"
                               "验证后即可使用签到、兑换等功能；充值到账后即可调用全部可用模型。")
                else:
                    welcome = ("你的账号已开通，赠送 ¥88 体验金和 ¥8 新人体验券（演示，不连真实付费上游）。"
                               "创建 API Key 即可开始调用。")
                DB.execute("""INSERT INTO inbox(id,user_id,kind,title,body,read,created)
                              VALUES(?,?,?,?,?,0,?)""",
                           ("in_" + uuid.uuid4().hex[:12], uid, "welcome", "欢迎使用模型网关", welcome, now))
            mail_sent = False
            if vcode:
                host = self.headers.get("Host") or ""
                from urllib.parse import quote as _urlquote
                link = (("https://" if ON_CLOUD else "http://") + host
                        + "/login?verify=" + vcode + "&email=" + _urlquote(email, safe=""))
                mail_sent, _mmsg = send_verification_mail(email, vcode, link)
                if not mail_sent:
                    # 邮件没发出去就不留可用凭据（与找回密码同一 fail-closed 口径）
                    with LOCK:
                        DB.execute("DELETE FROM email_verifications WHERE email=?", (email,))
            if not parent_id and PRODUCTION:
                notice = ("注册成功！验证邮件已发送到你的邮箱（24 小时内有效），验证后即可使用签到、兑换等功能。"
                          if mail_sent else
                          "注册成功！但验证邮件发送失败，请登录后在「账户设置」重新发送。")
            return send(self, 200, {"ok": True, "token": token,
                "user": {"id": uid, "email": email, "balance": 0.0 if parent_id else SIGNUP_BONUS,
                         "is_sub": bool(parent_id), "email_verified": 0},
                "verify": None if parent_id else {"email": email, "sent": bool(mail_sent)},
                "notice": notice})

        # ---------------- 登录（无需登录）
        if path == "/api/auth/login":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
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

        # ---------------- 找回密码·第1步：申请重置码（P0-2）
        # 响应恒定：不区分邮箱是否存在；验证码永不回显浏览器；邮件失败即销毁凭据。
        if path == "/api/auth/forgot":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
            email = str(body.get("email", "")).strip().lower()
            UNIFIED_FORGOT = {"ok": True,
                "notice": "若该邮箱已注册且邮件服务可用，重置码已发送，请查收（15分钟内有效）"}
            with LOCK:
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                # 先清旧码（防堆积/防枚举时间差）
                DB.execute("DELETE FROM reset_codes WHERE email=?", (email,))
                if not u or not email:
                    return send(self, 200, UNIFIED_FORGOT)
                # 邮件不可用：直接拒绝，不生成任何可用凭据
                if not mailer or not mailer.enabled():
                    return send(self, 200, UNIFIED_FORGOT)
                code = "%06d" % (uuid.uuid4().int % 1000000)
                sent, _msg = mailer.send_code(email, code, "找回密码")
                if not sent:
                    # 发送失败：不落库，杜绝"邮件没发但码可用"
                    DB.execute("DELETE FROM reset_codes WHERE email=?", (email,))
                    return send(self, 200, UNIFIED_FORGOT)
                DB.execute("INSERT INTO reset_codes(email,code,expires,used,attempts,request_ip) VALUES(?,?,?,0,0,?)",
                           (email, code, now_ts() + 900, client_ip(self)))
            return send(self, 200, UNIFIED_FORGOT)

        # ---------------- 找回密码·第2步：用重置码设新密码
        if path == "/api/auth/reset":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
            email = str(body.get("email", "")).strip().lower()
            code = str(body.get("code", "")).strip()
            pw = str(body.get("password", ""))
            pw2 = str(body.get("password2", ""))
            if len(pw) < 6:
                return send(self, 400, {"error": {"message": "新密码至少 6 位", "code": "BAD_PASSWORD"}})
            if pw != pw2:
                return send(self, 400, {"error": {"message": "两次输入的密码不一致", "code": "PASSWORD_MISMATCH"}})
            MAX_RESET_ATTEMPTS = 5
            with DB.transaction():
                row = DB.one("""SELECT code,expires,used,attempts FROM reset_codes
                                WHERE email=? ORDER BY expires DESC LIMIT 1""", (email,))
                if not row or row["used"] or row["expires"] < now_ts():
                    return send(self, 400, {"error": {"message": "重置码无效或已过期", "code": "BAD_CODE"}})
                if int(row.get("attempts") or 0) >= MAX_RESET_ATTEMPTS:
                    DB.execute("UPDATE reset_codes SET used=1 WHERE email=?", (email,))
                    return send(self, 400, {"error": {"message": "尝试次数过多，重置码已作废，请重新申请", "code": "TOO_MANY_ATTEMPTS"}})
                if row["code"] != code:
                    DB.execute("UPDATE reset_codes SET attempts=COALESCE(attempts,0)+1 WHERE email=?", (email,))
                    return send(self, 400, {"error": {"message": "重置码无效或已过期", "code": "BAD_CODE"}})
                u = DB.one("SELECT id FROM users WHERE email=?", (email,))
                if not u:
                    return send(self, 400, {"error": {"message": "重置码无效或已过期", "code": "BAD_CODE"}})
                salt, ph = hash_pw(pw)
                DB.execute("UPDATE users SET pw_hash=?,salt=? WHERE id=?", (ph, salt, u["id"]))
                DB.execute("UPDATE reset_codes SET used=1 WHERE email=?", (email,))
                # 改密/重置撤销该用户所有会话（含子账号主账号关联由前端重新登录）
                DB.execute("DELETE FROM sessions WHERE user_id=?", (u["id"],))
            return send(self, 200, {"ok": True, "notice": "密码已重置，请用新密码登录"})

        # ---------------- 网关核心：聊天补全（API Key 鉴权）
        if path == "/v1/chat/completions":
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
                "_notice": ("上游总闸真实转发 | " if ctx.get("via_upstream") else
                            ("演示模式·不扣费·未连接真实模型 | " if ctx.get("is_demo") else "本地响应 | "))
                           + "本次实扣 ¥%.6f（标价 ¥%.6f × 分组折扣 %.0f%%）"
                           % (calc["charged"], calc["list_cost"], calc["pct"] * 100),
            })

        # ================= P3 多协议端点（共用 gateway_call 计费内核）=================
        # OpenAI Responses API：/v1/responses
        if path in ("/v1/responses", "/v1/responses/"):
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
                # P0-4：count_tokens 只计数，不生成、不扣费、不调上游、不落 usage
                with LOCK:
                    key, err = check_key(bearer(self), client_ip(self))
                    if err:
                        return send_err(self, err)
                    msgs = _extract_messages(body, "messages")
                    txt = " ".join(str(m.get("content") or "") for m in msgs)
                    in_tok = max(1, len(txt) // 4)   # 保守近似：4 字符≈1 token
                return send(self, 200, {"input_tokens": in_tok,
                                        "_notice": "仅计数，不生成、不扣费"})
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
            ctx, err = gateway_call(self, body, "stream")
            if err:
                return send_err(self, err)
            return send(self, 200, sse_chunks(ctx), "text/event-stream; charset=utf-8")

        # ---------------- 管理员：核销待核订单（P0-1 唯一入账入口）
        # 核销人必须已独立核对收款流水，expected_pay 与订单金额一致才入账。
        if path == "/api/admin/order/verify":
            if not ADMIN_TOKEN:
                return send(self, 503, api_error("管理员凭据未配置，核销功能不可用", "ADMIN_DISABLED"))
            tok = self.headers.get("X-Admin-Token", "").strip()
            if not tok or tok != ADMIN_TOKEN:
                return send(self, 401, api_error("管理员口令错误", "BAD_ADMIN_TOKEN"))
            oid = str(body.get("order_id") or "").strip()
            if not oid:
                return send(self, 400, api_error("缺少订单号", "ORDER_ID_REQUIRED"))
            exp = body.get("expected_pay")
            try:
                exp = None if exp in (None, "") else round(float(exp), 2)
            except (TypeError, ValueError):
                return send(self, 400, api_error("核对金额格式错误", "BAD_PAY"))
            operator = str(body.get("operator") or "admin")[:60]
            payment_ref = str(body.get("payment_ref") or "")[:120]
            res, code = verify_order(oid, operator=operator, expected_pay=exp, payment_ref=payment_ref)
            if code == "not_found":
                return send(self, 404, api_error("订单不存在", "ORDER_NOT_FOUND"))
            if code == "pay_mismatch":
                return send(self, 409, api_error("核对金额与订单不符，拒绝入账", "PAY_MISMATCH"))
            if code == "bad_status":
                return send(self, 409, api_error("订单状态不可核销", "BAD_ORDER_STATUS"))
            return send(self, 200, {"ok": True, **res})

        # ---------------- 管理员：成本对账汇总（只读，明确区分费率估算 vs 账单实扣）
        # 从本地 usage 表按请求时间/费率版本汇总"费率计算成本"——这是【计算值，非上游实扣】。
        # 真实账单由 reconcile.py 工具导入账单文件后核对，本端点不接账单、不冒充实扣。
        if path == "/api/admin/recon/summary":
            if not ADMIN_TOKEN:
                return send(self, 503, api_error("管理员凭据未配置", "ADMIN_DISABLED"))
            tok = self.headers.get("X-Admin-Token", "").strip()
            if not tok or tok != ADMIN_TOKEN:
                return send(self, 401, api_error("管理员口令错误", "BAD_ADMIN_TOKEN"))
            start = str(body.get("start") or "")[:10]
            end = str(body.get("end") or "")[:10]
            where, params = ["usage_source='real'", "usage_confirmed=1"], []
            # 日期过滤按北京时间在 Python 侧做（ts 是 epoch，不能与 YYYY-MM-DD 字符串直接比较）
            rows = DB.query("SELECT * FROM usage WHERE " + " AND ".join(where) + " ORDER BY ts", params)
            import datetime
            def cst_date(ts):
                return datetime.datetime.fromtimestamp(float(ts), datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")
            sel = [r for r in rows if (not start or cst_date(r["ts"]) >= start) and (not end or cst_date(r["ts"]) <= end)]
            rate_cost = money(sum(float(r.get("upstream_cost") or 0) for r in sel))
            charged = money(sum(float(r.get("charged") or 0) for r in sel))
            confirmed_n = len(sel)
            unconfirmed_n = DB.one("SELECT COUNT(*) n FROM usage WHERE usage_source='real' AND usage_confirmed=0")["n"]
            return send(self, 200, {
                "ok": True,
                "rate_estimate": {"label": "费率计算成本（非上游实扣）", "amount": rate_cost,
                                  "currency": CURRENCY, "call_count": confirmed_n},
                "customer_charged": {"amount": charged, "currency": CURRENCY},
                "bill_actual": None, "diff": None, "status": "unverified",
                "unconfirmed_usage": unconfirmed_n,
                "rate_versions": sorted({r.get("rate_version") for r in sel if r.get("rate_version")}),
                "price_versions": sorted({r.get("price_version") for r in sel if r.get("price_version")}),
                "note": "费率为按 usage token × 生效费率的计算值，非移动云实扣；导入账单后由 reconcile.py 核对差额。",
                "start": start, "end": end,
            })

        # ---------------- 管理员：上游模型探测（验证真实 model id 是否生效）
        # 用服务端已配的上游 Key 直连移动云，返回原始响应里的 model 字段，
        # 用来一锤定音确认「我们发 1017，移动云认不认 1017」。
        if path == "/api/admin/upstream/probe":
            if not ADMIN_TOKEN:
                return send(self, 503, api_error("管理员凭据未配置", "ADMIN_DISABLED"))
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

        # ---------------- 管理员：批量生成兑换码（X-Admin-Token = ADMIN_TOKEN）
        if path == "/api/admin/redeem/gen":
            if not ADMIN_TOKEN:
                return send(self, 503, api_error("管理员凭据未配置", "ADMIN_DISABLED"))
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
            if PRODUCTION:
                return send(self, 503, api_error("原型运营记录未接入生产服务，当前不可用", "PROTOTYPE_ONLY"))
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
            if PRODUCTION:
                return send(self, 503, api_error("原型渠道配置未接入生产路由，当前不可用", "PROTOTYPE_ONLY"))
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

        # ---- P6 人民币钱包充值（P0-1：只建待核订单，不直接入账）/ 应收 / 授信
        if path == "/api/rmb-wallet/topup":
            if is_sub: return send(self,403,api_error("子账户不能充值","SUB_ACCOUNT_FORBIDDEN"))
            try: amt=round(float(body.get("amount")),2)
            except (TypeError,ValueError): return send(self,400,api_error("金额无效","BAD_PARAM"))
            if amt<=0 or amt>100000: return send(self,400,api_error("金额需在 1 ~ 100000 之间","BAD_PARAM"))
            with LOCK:
                r = create_pending_order(uid, "wallet", amt, "rmb", ledger="rmb")
                w = DB.one("SELECT balance FROM rmb_wallet WHERE user_id=?",(uid,))
            return send(self,200,{"ok":True,"status":"pending","order":r["order"],
                                  "balance":round((w["balance"] if w else 0),2),
                                  "notice":"已建待核订单，核对收款流水后由管理员入账；未核销前余额不变。"})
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
            # P0-2：普通主账号不得发放/消费授信；仅管理员令牌可发，且需配置 ADMIN_TOKEN
            if is_sub: return send(self,403,api_error("子账户不能发放授信","SUB_ACCOUNT_FORBIDDEN"))
            if not ADMIN_TOKEN or self.headers.get("X-Admin-Token", "").strip() != ADMIN_TOKEN:
                return send(self, 403, api_error("授信发放仅限管理员，普通账号不可用", "CREDIT_FORBIDDEN"))
            email=str(body.get("email") or "").strip().lower()
            try: amt=round(float(body.get("amount")),2)
            except (TypeError,ValueError): return send(self,400,api_error("金额无效","BAD_PARAM"))
            if amt<=0: return send(self,400,api_error("金额必须为正","BAD_PARAM"))
            with DB.transaction():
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
            if PRODUCTION:
                return send(self, 503, api_error("原型批量建 Key 暂未开放，请在控制台逐枚创建", "PROTOTYPE_ONLY"))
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
            if PRODUCTION and not any(m["group_id"] == gid for m in available_raw_models()):
                return send(self, 400, api_error("当前分组暂无可调用的上游模型", "GROUP_UNAVAILABLE"))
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
                if PRODUCTION and not any(m["group_id"] == gid for m in available_raw_models()):
                    return send(self, 400, api_error("当前分组暂无可调用的上游模型", "GROUP_UNAVAILABLE"))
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

        # ---- 充值（P0-1：只建待核订单，不自动入账）
        if path in ("/api/topup", "/api/recharge"):
            try:
                with LOCK:
                    if path == "/api/recharge":
                        r = create_pending_order(uid, "wallet", body.get("amount"),
                                                 str(body.get("method") or "alipay"))
                    else:
                        r = create_pending_order(uid, str(body.get("product") or "wallet"),
                                                 body.get("amount"), str(body.get("method") or "alipay"))
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            except ValueError as e:
                return send(self, 400, api_error(str(e), "BAD_TOPUP"))
            return send(self, 200, r)

        # ---- 发票（原型：提交即开票，返回票据记录供打印）
        if path == "/api/invoice":
            if PRODUCTION:
                return send(self, 503, api_error("生产暂未接入真实开票服务", "INVOICE_UNAVAILABLE"))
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
                if o.get("status") != "paid":
                    return send(self, 409, api_error("订单尚未核销到账，不能开票（当前状态：%s）" % o.get("status"),
                                                     "ORDER_NOT_PAID"))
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

        # ---- 重发邮箱验证邮件（登录后）
        if path == "/api/auth/resend-verification":
            if not rate_limit(self, path):
                return send(self, 429, api_error("请求过于频繁，请稍后再试", "RATE_LIMITED"))
            with LOCK:
                u = DB.one("SELECT email, email_verified, status FROM users WHERE id=?", (uid,))
                if not u or u["status"] != "active":
                    return send(self, 403, api_error("账号不可用", "FROZEN"))
                if u["email_verified"]:
                    return send(self, 200, {"ok": True, "already": True,
                                            "notice": "该邮箱已完成验证，无需重复发送"})
                if is_sub:
                    return send(self, 403, api_error("子账户由主账号统一管理，无需邮箱验证", "SUB_ACCOUNT"))
                vcode = create_email_verification(u["email"])
            host = self.headers.get("Host") or ""
            from urllib.parse import quote as _urlquote
            link = (("https://" if ON_CLOUD else "http://") + host
                    + "/login?verify=" + vcode + "&email=" + _urlquote(u["email"], safe=""))
            sent, mmsg = send_verification_mail(u["email"], vcode, link)
            if not sent:
                with LOCK:
                    DB.execute("DELETE FROM email_verifications WHERE email=?", (u["email"],))
                return send(self, 503, api_error("验证邮件发送失败：%s 请稍后再试或联系管理员" % mmsg, "MAIL_FAILED"))
            return send(self, 200, {"ok": True, "notice": "验证邮件已发送，请查收（24 小时内有效）"})

        # ---- 每日签到
        if path == "/api/checkin":
            try:
                ensure_not_sub(uid)
            except SubBlocked as e:
                return send(self, 403, api_error(str(e), "SUB_ACCOUNT_FORBIDDEN"))
            if PRODUCTION and not user.get("email_verified"):
                return send(self, 403, api_error("请先完成邮箱验证后再签到（验证邮件可能被归入垃圾箱）", "EMAIL_NOT_VERIFIED"))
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
            # P0-2：生产环境彻底关闭演示重置（会删流水并重发体验金）
            if PRODUCTION:
                return send(self, 404, api_error("演示重置在生产环境不可用", "DEMO_DISABLED"))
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
    # 云端判定只看 RENDER/IS_RENDER（Render 会注入），PORT 仅表示端口选择，不代表云端
    ON_CLOUD = bool(os.environ.get("RENDER") or os.environ.get("IS_RENDER"))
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
