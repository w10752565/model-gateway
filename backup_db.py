# -*- coding: utf-8 -*-
"""
网关数据库 · 每日自动备份脚本
================================================================
作用：把 Neon（或本地 SQLite）里的全部数据导出成一个带时间戳的备份文件，
      并生成一个可双击打开的查看页 backups/index.html。

数据源优先级：
  1. 环境变量 DATABASE_URL（Neon Postgres 连接串）
  2. 同目录 db_config.json 里的 {"DATABASE_URL": "postgresql://..."}
  3. 都没有 → 用本地 data/gateway.db（SQLite，方便测试）

用法：
  python backup_db.py                 # 立即备份一次
  python backup_db.py --keep 60       # 保留最近 60 份（默认 30）
本地测 SQLite：
  python backup_db.py --sqlite        # 强制用本地 SQLite

作者：Claw  日期：2026-12-17
"""
import os
import sys
import json
import time
import argparse
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(BASE, "backups")
LOCAL_DB = os.path.join(BASE, "data", "gateway.db")
CONFIG_FILE = os.path.join(BASE, "db_config.json")
LOG_FILE = os.path.join(BACKUP_DIR, "backup.log")

TABLES = ["users", "sessions", "api_keys", "usage", "tickets", "ticket_messages", "reset_codes", "sysmeta",
          "groups", "models", "plans", "orders", "invoices", "sub_invites", "commissions",
          "payouts", "redeem_codes", "redeem_logs", "checkins",
          "inbox", "captchas", "notify_prefs",
          "channel_routes", "upstreams", "key_pools", "receivables", "credit_grants", "rmb_wallet", "ops_records",
          "reservations", "verify_audits"]


def log(msg):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def get_dsn(force_sqlite=False):
    if force_sqlite:
        return None
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn and os.path.exists(CONFIG_FILE):
        try:
            dsn = json.load(open(CONFIG_FILE, encoding="utf-8")).get("DATABASE_URL", "").strip()
        except Exception:
            pass
    return dsn or None


def connect(dsn):
    """返回 (conn, mode, query_fn)，query_fn(sql)->list[dict]"""
    if dsn:
        import psycopg
        from psycopg.rows import dict_row
        conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
        return conn, "postgres", lambda c, sql: [dict(r) for r in c.execute(sql).fetchall()]
    else:
        import sqlite3
        if not os.path.exists(LOCAL_DB):
            raise FileNotFoundError("本地数据库不存在：%s（先启动一次 server.py）" % LOCAL_DB)
        conn = sqlite3.connect(LOCAL_DB)
        conn.row_factory = sqlite3.Row
        return conn, "sqlite", lambda c, sql: [dict(r) for r in c.execute(sql).fetchall()]


def dump_all(dsn, force_sqlite=False):
    conn, mode, query = connect(dsn)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    data = {"_meta": {}, "tables": {}}
    try:
        data["_meta"] = {
            "backup_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "source": dsn.split("@")[-1] if dsn else "本地 SQLite",
            "generator": "backup_db.py",
        }
        for t in TABLES:
            try:
                rows = query(conn, "SELECT * FROM %s" % t)
                data["tables"][t] = rows
                log("  导出表 %-10s %d 行" % (t, len(rows)))
            except Exception as e:
                # 表不存在不算致命（老库可能缺表）
                log("  ⚠ 表 %s 跳过：%s" % (t, e))
                data["tables"][t] = []
        total = sum(len(v) for v in data["tables"].values())
        data["_meta"]["total_rows"] = total
    finally:
        conn.close()
    return data


def save_backup(data):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(BACKUP_DIR, "backup_%s.json" % ts)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    size = os.path.getsize(path)
    log("✓ 备份完成：%s（%.1f KB，共 %d 行）" %
        (os.path.basename(path), size / 1024, data["_meta"]["total_rows"]))
    return path


def cleanup(keep):
    files = sorted([f for f in os.listdir(BACKUP_DIR)
                    if f.startswith("backup_") and f.endswith(".json")])
    removed = 0
    while len(files) > keep:
        old = files.pop(0)
        try:
            os.remove(os.path.join(BACKUP_DIR, old))
            removed += 1
        except Exception:
            pass
    if removed:
        log("清理旧备份 %d 份，保留最近 %d 份" % (removed, keep))


def html_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def gen_index():
    """生成可双击打开的备份查看页"""
    items = []
    for f in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if not (f.startswith("backup_") and f.endswith(".json")):
            continue
        p = os.path.join(BACKUP_DIR, f)
        try:
            d = json.load(open(p, encoding="utf-8"))
            m = d.get("_meta", {})
            counts = ", ".join("%s %d" % (t, len(r)) for t, r in d.get("tables", {}).items())
            items.append({"file": f, "time": m.get("backup_time", "?"),
                          "mode": m.get("mode", "?"), "rows": m.get("total_rows", 0),
                          "size": os.path.getsize(p) / 1024, "counts": counts})
        except Exception:
            pass
    rows = "".join(
        "<tr><td class='mono'>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%.1f KB</td>"
        "<td class='dim'>%s</td></tr>" %
        (html_escape(i["file"]), html_escape(i["time"]), html_escape(i["mode"]),
         i["rows"], i["size"], html_escape(i["counts"]))
        for i in items)
    if not rows:
        rows = "<tr><td colspan='6' class='dim' style='text-align:center;padding:30px'>还没有备份，先运行 python backup_db.py</td></tr>"

    html = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>数据库备份中心 · 模型网关</title><style>
:root{--bg:#0a0e1a;--card:#141b2d;--line:#26304a;--ink:#e8edf7;--sub:#93a0bd;--dim:#64708c;--ok:#22c55e;--brand:#4f7cff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.6;padding:32px}
.wrap{max-width:1100px;margin:0 auto}h1{font-size:24px;margin:0 0 6px}.sub{color:var(--sub);margin:0 0 24px}
.stat{display:flex;gap:14px;margin-bottom:24px}.box{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 20px;flex:1}
.box .n{font-size:26px;font-weight:800;color:var(--ok)}.box .l{color:var(--sub);font-size:12.5px}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:12px;overflow:hidden}
th,td{padding:12px 14px;text-align:left;border-bottom:1px solid var(--line)}th{color:var(--sub);font-size:12.5px;background:#0f1524}
tr:last-child td{border-bottom:none}.mono{font-family:Consolas,monospace;color:var(--brand)}.dim{color:var(--dim);font-size:12px}
.tip{background:rgba(79,124,255,.1);border:1px solid rgba(79,124,255,.3);border-radius:10px;padding:14px 18px;margin-bottom:24px;font-size:13px;color:var(--sub)}
</style></head><body><div class="wrap">
<h1>🗄️ 数据库备份中心</h1>
<p class="sub">自动备份存放目录 · 每次运行 backup_db.py 会新增一份并刷新本页</p>
<div class="tip">💡 备份文件就在这个文件夹里（backups/），拷到U盘/网盘即可异地保存。恢复方法见《每日数据备份手册.md》。</div>
<div class="stat">
  <div class="box"><div class="n">__COUNT__</div><div class="l">备份份数</div></div>
  <div class="box"><div class="n">__LATEST__</div><div class="l">最近备份时间</div></div>
</div>
<table><thead><tr><th>备份文件</th><th>时间</th><th>数据源</th><th>总行数</th><th>大小</th><th>各表行数</th></tr></thead>
<tbody>__ROWS__</tbody></table>
</div></body></html>"""
    latest = items[0]["time"] if items else "—"
    html = (html.replace("__COUNT__", str(len(items)))
                .replace("__LATEST__", html_escape(latest))
                .replace("__ROWS__", rows))
    idx = os.path.join(BACKUP_DIR, "index.html")
    with open(idx, "w", encoding="utf-8") as f:
        f.write(html)
    return idx


SITE_URL = os.environ.get("BACKUP_SITE_URL", "https://huige-model-gateway.onrender.com").rstrip("/")
# N5：凭据只从环境变量读，无默认值；绝不写进源码/URL/日志/报告
BACKUP_TOKEN = os.environ.get("BACKUP_TOKEN", "").strip()


def dump_online():
    """从线上站点的受保护接口拉取全库数据。凭据走 X-Backup-Token 请求头，不放 URL。"""
    import urllib.request
    if not BACKUP_TOKEN:
        raise RuntimeError("缺少环境变量 BACKUP_TOKEN（在线备份需要授权凭据）")
    url = "%s/api/backup/export" % SITE_URL
    req = urllib.request.Request(url, headers={
        "User-Agent": "gw-backup/1.0", "X-Backup-Token": BACKUP_TOKEN})
    with urllib.request.urlopen(req, timeout=60) as r:
        payload = json.loads(r.read().decode())
    if not payload.get("ok"):
        raise RuntimeError("线上导出失败：%s" % payload.get("error"))
    meta = dict(payload["meta"])
    meta["generator"] = "backup_db.py (online)"
    meta["total_rows"] = sum(len(rows) for rows in payload["tables"].values())
    return {"_meta": meta, "tables": payload["tables"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=int, default=30, help="保留最近多少份备份（默认30）")
    ap.add_argument("--sqlite", action="store_true", help="备份本地 SQLite（本地测试用）")
    ap.add_argument("--online", action="store_true", help="从线上站点拉取备份（默认推荐）")
    ap.add_argument("--local-db", action="store_true", help="从本地/Neon 数据库直连备份（需配 DATABASE_URL）")
    args = ap.parse_args()

    # 默认走在线备份（最省事，不需要任何数据库凭证）
    mode_online = args.online or not (args.sqlite or args.local_db)
    try:
        if mode_online:
            log("=== 开始备份（数据源：线上站点 API）===")
            data = dump_online()
        elif args.sqlite:
            log("=== 开始备份（数据源：本地 SQLite）===")
            data = dump_all(None, True)
        else:
            dsn = get_dsn()
            log("=== 开始备份（数据源：%s）===" % ("Neon Postgres" if dsn else "本地 SQLite"))
            data = dump_all(dsn, False)
        for t, rows in data.get("tables", {}).items():
            log("  导出表 %-10s %d 行" % (t, len(rows)))
        save_backup(data)
        cleanup(args.keep)
        idx = gen_index()
        log("查看页已生成：%s" % idx)
        log("=== 备份成功 ===")
    except Exception as e:
        log("✗ 备份失败：%s" % e)
        sys.exit(1)


if __name__ == "__main__":
    main()
