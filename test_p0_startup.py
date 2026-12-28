#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""N4 启动强校验：生产缺密钥失败 / 云端未显式PRODUCTION失败 / 演示禁真实上游 / 不输出密钥值。"""
import os, sys, tempfile, shutil, subprocess
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def try_start(extra_env, expect_ok, name, timeout=3):
    """起服务，返回 (是否按预期, 输出)。不输出密钥值本身。"""
    tmp = tempfile.mkdtemp(prefix="startup_")
    shutil.copy(os.path.join(ROOT, "server.py"), os.path.join(tmp, "server.py"))
    if os.path.exists(os.path.join(ROOT, "mailer.py")):
        shutil.copy(os.path.join(ROOT, "mailer.py"), os.path.join(tmp, "mailer.py"))
    env = dict(os.environ)
    for k in list(env.keys()):
        if k.endswith("_API_KEY") or k in ("PORT", "RENDER", "IS_RENDER", "PRODUCTION",
                "DATABASE_URL", "ADMIN_TOKEN", "BACKUP_TOKEN", "ALLOW_MOCK_BILLING", "UPSTREAM_REGISTRY"):
            env.pop(k, None)
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); valid_port = s.getsockname()[1]; s.close()
    env["PORT"] = str(valid_port)
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra_env)
    p = subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill(); out, _ = p.communicate()
    if expect_ok:
        # 演示模式是长驻服务，超时被 kill 属正常；以"打印了监听信息"判定启动成功
        ok = ("监听" in out or "控制台" in out)
    else:
        ok = (p.returncode != 0)
    return ok, out

def main():
    print("=== N4 启动强校验 验收 ===")
    # 1) 云端未显式 PRODUCTION=1 → 启动失败
    ok, out = try_start({"RENDER": "1", "DATABASE_URL": "postgresql://x",
                         "ADMIN_TOKEN": "a", "BACKUP_TOKEN": "b"}, False, "cloud no prod")
    check(ok and "PRODUCTION=1" in out, "云端未显式 PRODUCTION=1 → 启动失败", out[:120])

    # 2) 生产缺 DATABASE_URL → 启动失败，且提到缺失项
    ok, out = try_start({"PRODUCTION": "1", "RENDER": "1",
                         "ADMIN_TOKEN": "adm", "BACKUP_TOKEN": "bak"}, False, "prod no db")
    check(ok and "DATABASE_URL" in out, "生产缺 DATABASE_URL → 启动失败", out[:120])

    # 3) 生产缺 ADMIN_TOKEN/BACKUP_TOKEN → 启动失败
    ok, out = try_start({"PRODUCTION": "1", "RENDER": "1",
                         "DATABASE_URL": "postgresql://x", "BACKUP_TOKEN": "bak"}, False, "prod no admin")
    check(ok and "ADMIN_TOKEN" in out, "生产缺 ADMIN_TOKEN → 启动失败", out[:120])
    ok, out = try_start({"PRODUCTION": "1", "RENDER": "1",
                         "DATABASE_URL": "postgresql://x", "ADMIN_TOKEN": "adm"}, False, "prod no backup")
    check(ok and "BACKUP_TOKEN" in out, "生产缺 BACKUP_TOKEN → 启动失败", out[:120])

    # 4) PRODUCTION + ALLOW_MOCK_BILLING 冲突 → 启动失败
    ok, out = try_start({"PRODUCTION": "1", "RENDER": "1", "DATABASE_URL": "postgresql://x",
                         "ADMIN_TOKEN": "adm", "BACKUP_TOKEN": "bak",
                         "ALLOW_MOCK_BILLING": "1"}, False, "prod+mock")
    check(ok and "ALLOW_MOCK_BILLING" in out, "生产禁止 mock 计费 → 启动失败", out[:120])

    # 5) 启动输出不泄露密钥值（用哨兵值检测）
    sentinel = "SENTINEL_SECRET_SHOULD_NOT_APPEAR"
    ok, out = try_start({"PRODUCTION": "1", "RENDER": "1", "DATABASE_URL": "postgresql://x",
                         "BACKUP_TOKEN": sentinel}, False, "no leak")  # 缺 ADMIN_TOKEN → 必失败
    check(sentinel not in out, "启动输出不输出密钥值", out[:160])
    check("缺失" in out or "失败" in out, "启动失败有明确提示但不带值", out[:160])

    # 6) 演示模式（本地，无 RENDER）可启动
    ok, out = try_start({}, True, "demo start", timeout=4)
    check(ok, "演示模式本地可启动（无云端强制）", out[:120])

    print("\n========== 结果：N4 启动校验 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
