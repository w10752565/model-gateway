#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""N5 备份凭据验收：header 认证 / 旧 query 拒绝 / 缺错密钥 / 本地脚本成功（隔离环境）。"""
import os, sys, json, tempfile, shutil, subprocess, socket, urllib.request, urllib.error
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def req(url, headers=None):
    r = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}
    except Exception as e:
        return -1, {"error": str(e)}

def start_local_service(port, backup_token):
    tmp = tempfile.mkdtemp(prefix="bk_srv_")
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    env = dict(os.environ)
    for k in list(env.keys()):
        if k.endswith("_API_KEY") or k in ("PORT", "RENDER", "IS_RENDER", "PRODUCTION", "BACKUP_TOKEN"):
            env.pop(k, None)
    env.update({"PORT": str(port), "BACKUP_TOKEN": backup_token, "PYTHONUNBUFFERED": "1"})
    p = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            if req("http://127.0.0.1:%d/health" % port)[0] == 200:
                return p
        except Exception: pass
        import time; time.sleep(0.15)
    return p

def main():
    print("=== N5 备份凭据 验收 ===")
    port = free_port()
    TOKEN = "backup-secret-for-test"
    srv = start_local_service(port, TOKEN)
    base = "http://127.0.0.1:%d" % port
    try:
        # 缺 header
        st, j = req(base + "/api/backup/export")
        check(st == 401, "备份无授权头 → 401", (st, j))
        # 错误 header
        st, j = req(base + "/api/backup/export", {"X-Backup-Token": "wrong"})
        check(st == 401 and j["error"]["code"] == "BAD_TOKEN", "备份错误密钥 → 401", (st, j))
        # 旧 query 必须拒绝
        st, j = req(base + "/api/backup/export?token=" + TOKEN)
        check(st == 401, "旧 URL query 凭据 → 401（不再生效）", (st, j))
        # 正确 header
        st, j = req(base + "/api/backup/export", {"X-Backup-Token": TOKEN})
        check(st == 200 and "tables" in j, "正确 X-Backup-Token 头 → 200", (st, str(j)[:100]))

        # 备份脚本：凭据从环境变量读 + header
        import backup_db as B
        B.SITE_URL = base
        # 缺环境变量
        os.environ.pop("BACKUP_TOKEN", None)
        B.BACKUP_TOKEN = ""
        try:
            B.dump_online()
            check(False, "脚本缺 BACKUP_TOKEN → 报错")
        except RuntimeError as e:
            check("BACKUP_TOKEN" in str(e), "脚本缺 BACKUP_TOKEN → 报错", str(e))
        # 正确环境变量
        os.environ["BACKUP_TOKEN"] = TOKEN
        B.BACKUP_TOKEN = TOKEN
        data = B.dump_online()
        check(data.get("_meta", {}).get("generator") == "backup_db.py (online)"
              and "tables" in data, "脚本用 header 成功拉到备份", str(data.get("_meta"))[:120])
        # 确认新表在备份清单
        check("reservations" in B.TABLES and "verify_audits" in B.TABLES,
              "备份表清单含 reservations/verify_audits")
        # 确认源码无硬编码默认 token（读文件检查，不打印值）
        src = open(os.path.join(ROOT, "backup_db.py"), encoding="utf-8").read()
        check("gw-backup-2026-claw" not in src, "backup_db.py 无硬编码默认凭据")
        check("?token=" not in src and "/export?token" not in src, "backup_db.py 无 URL query 凭据")
    finally:
        srv.terminate()
        os.environ.pop("BACKUP_TOKEN", None)
    print("\n========== 结果：N5 备份凭据 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
