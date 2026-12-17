# -*- coding: utf-8 -*-
"""
网关数据库 · 备份还原脚本
================================================================
把 backup_db.py 导出的 JSON 备份还原回数据库（Neon 或本地 SQLite）。

⚠️ 警告：还原会【覆盖】目标库现有数据！执行前请先做一次当前备份。

用法：
  python restore_db.py                       # 还原最新一份备份
  python restore_db.py backups/backup_xxx.json   # 还原指定备份
  python restore_db.py --sqlite              # 还原到本地 SQLite（测试用）

数据源优先级同 backup_db.py：环境变量 DATABASE_URL > db_config.json > 本地 SQLite
作者：Claw  日期：2026-12-17
"""
import os
import sys
import json
import argparse
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(BASE, "backups")
LOCAL_DB = os.path.join(BASE, "data", "gateway.db")
CONFIG_FILE = os.path.join(BASE, "db_config.json")
TABLES = ["users", "sessions", "api_keys", "usage", "tickets", "ticket_messages", "reset_codes", "sysmeta",
          "groups", "models", "plans", "orders", "invoices", "sub_invites", "commissions",
          "payouts", "redeem_codes", "redeem_logs", "checkins",
          "inbox", "captchas", "notify_prefs",
          "channel_routes", "upstreams", "key_pools", "receivables", "credit_grants", "rmb_wallet", "ops_records"]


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


def connect(dsn, sqlite_flag):
    if dsn and not sqlite_flag:
        import psycopg
        conn = psycopg.connect(dsn, autocommit=True)
        ph = "%s"
        return conn, "postgres", ph
    else:
        import sqlite3
        os.makedirs(os.path.dirname(LOCAL_DB), exist_ok=True)
        conn = sqlite3.connect(LOCAL_DB)
        ph = "?"
        return conn, "sqlite", ph


def row_to_tuple(row, cols):
    return tuple(row.get(c) for c in cols)


def restore(data, dsn, sqlite_flag):
    conn, mode, ph = connect(dsn, sqlite_flag)
    tables = data.get("tables", {})
    total = 0
    try:
        cur = conn.cursor()
        for t in TABLES:
            rows = tables.get(t, [])
            if not rows:
                continue
            cols = list(rows[0].keys())
            # 清空目标表
            cur.execute("DELETE FROM %s" % t)
            # 批量插入（逐条，数据量小时最稳）
            colsql = ", ".join(cols)
            phs = ", ".join([ph] * len(cols))
            sql = "INSERT INTO %s (%s) VALUES (%s)" % (t, colsql, phs)
            for row in rows:
                cur.execute(sql, row_to_tuple(row, cols))
            total += len(rows)
            print("  ✓ 还原表 %-10s %d 行" % (t, len(rows)))
        if mode == "sqlite":
            conn.commit()
    finally:
        conn.close()
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?", help="备份文件路径，默认用最新一份")
    ap.add_argument("--sqlite", action="store_true", help="还原到本地 SQLite（测试用）")
    ap.add_argument("--yes", action="store_true", help="跳过确认（自动化用）")
    args = ap.parse_args()

    # 找备份文件
    if args.file:
        path = args.file
        if not os.path.isabs(path):
            path = os.path.join(BASE, path)
    else:
        files = sorted([f for f in os.listdir(BACKUP_DIR)
                        if f.startswith("backup_") and f.endswith(".json")], reverse=True)
        if not files:
            print("没有找到任何备份文件"); sys.exit(1)
        path = os.path.join(BACKUP_DIR, files[0])
    if not os.path.exists(path):
        print("备份文件不存在：%s" % path); sys.exit(1)

    data = json.load(open(path, encoding="utf-8"))
    meta = data.get("_meta", {})
    print("=== 备份信息 ===")
    print("  文件：%s" % os.path.basename(path))
    print("  时间：%s" % meta.get("backup_time", "?"))
    print("  行数：%d" % meta.get("total_rows", 0))
    dsn = get_dsn(force_sqlite=args.sqlite)
    print("  目标：%s" % ("Neon Postgres" if dsn and not args.sqlite else "本地 SQLite"))
    print()
    if not args.yes:
        ans = input("⚠️  还原会【覆盖】目标库现有数据，确定继续？输入 yes 确认：")
        if ans.strip().lower() != "yes":
            print("已取消"); sys.exit(0)

    print("=== 开始还原 ===")
    try:
        n = restore(data, dsn, args.sqlite)
        print("=== 还原完成，共 %d 行 ===" % n)
    except Exception as e:
        print("✗ 还原失败：%s" % e); sys.exit(1)


if __name__ == "__main__":
    main()
