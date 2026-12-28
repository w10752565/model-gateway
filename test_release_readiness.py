"""公开能力、演示文案、测速状态与匿名入口的隔离回归（不访问真实上游）。"""
import json
import os
import shutil
import sys
import tempfile

import test_p0p1 as T


def main():
    tmp = tempfile.mkdtemp(prefix="gw_release_")
    ports = [T.free_port(), T.free_port()]
    procs = []
    try:
        for index, port in enumerate(ports):
            shutil.copy(os.path.join(T.ROOT, "server.py"), os.path.join(tmp, "server.py"))
            shutil.copytree(os.path.join(T.ROOT, "web"), os.path.join(tmp, "web"), dirs_exist_ok=True)
            env = dict(os.environ, PORT=str(port),
                       ADMIN_TOKEN="test-admin-token", BACKUP_TOKEN="test-backup-token",
                       RL_REGISTER="1000", RL_LOGIN="1000", RL_FORGOT="1000", RL_RESET="1000",
                       PRODUCTION="1" if index else "0")
            if index:
                # 仅在隔离目录使用测试 SQLite 和占位 Key，验证生产筛选，不访问任何上游。
                env["DATABASE_URL"] = "sqlite:///" + os.path.join(tmp, "production-test.db")
                env["MOMA_API_KEY"] = "test-only-unused-key"
            else:
                env["ALLOW_MOCK_BILLING"] = "1"
            for key in ("DATABASE_URL", "RENDER", "IS_RENDER", "UPSTREAM_REGISTRY"):
                if index:
                    continue
                env.pop(key, None)
            procs.append(T.subprocess.Popen([sys.executable, "server.py"], cwd=tmp, env=env,
                                            stdout=T.subprocess.DEVNULL, stderr=T.subprocess.DEVNULL))
        clients = [T.Client("http://127.0.0.1:%d" % port) for port in ports]
        for client in clients:
            for _ in range(80):
                try:
                    if client.get("/health")[0] == 200:
                        break
                except Exception:
                    pass
            else:
                raise RuntimeError("隔离实例未启动")
        st, cfg, _ = clients[0].get("/api/public/config")
        T.check(st == 200 and cfg.get("production") is False and cfg.get("signup_bonus") == 88, "本地演示配置不冒充生产")
        st, cfg, _ = clients[1].get("/api/public/config")
        T.check(st == 200 and cfg.get("production") is True and cfg.get("signup_bonus") == 0 and cfg.get("models_url", "").endswith("/v1/models"), "生产不承诺体验金，并公布查模型地址")
        st, pricing, _ = clients[0].get("/api/pricing")
        T.check(st == 200 and pricing.get("source") == "reference_prototype" and sum(len(g["models"]) for g in pricing["groups"]) >= 35, "未配置真实上游的原型仍可查看参考价格")
        st, pricing, _ = clients[1].get("/api/pricing")
        offered = [(g["id"], m["id"]) for g in pricing.get("groups", []) for m in g["models"]]
        T.check(st == 200 and pricing.get("source") == "live_catalog" and len(offered) == 2 and all(mid.startswith("deepseek-v4.1-flash") for _, mid in offered), "生产价目只列真实上游模型", offered)
        st, ov, _ = clients[1].get("/api/overview")
        T.check(st == 200 and len(ov.get("models", [])) == 2 and all(m.get("capability") == "real" for m in ov["models"]) and ov.get("production") is True, "生产公开列表与实际可用能力一致", [m.get("id") for m in ov.get("models", [])])
        st, _, _ = clients[1].get("/v1/models")
        T.check(st == 401, "匿名访问 /v1/models 为未授权，不是正常连通")
        st, cap, _ = clients[1].post("/api/registration-captcha/challenge", {})
        st_v, verified, _ = clients[1].post("/api/registration-captcha/verify", {
            "challenge_id": cap["challenge_id"], "answer": sum(map(int, cap["question"].replace("= ?", "").split(" + ")))})
        st, reg, _ = clients[1].post("/api/auth/register", {"email": "release-check@example.test",
            "password": "safe-test-pass", "password2": "safe-test-pass",
            "captcha_token": verified["captcha_token"]})
        T.check(st == 200 and bool(reg.get("token")) and reg["user"]["balance"] == 0, "生产注册经服务端验证码后可用且余额为 0", [st, reg.get("error")])
        st, reg2, _ = clients[1].post("/api/auth/register", {"email": "release-check2@example.test",
            "password": "safe-test-pass"})
        T.check(st == 200 and bool(reg2.get("token")) and reg2["verify"]["sent"] is False,
                "生产注册无需验证码即可完成；未配置 SMTP 时如实告知邮件未发出", [st, reg2.get("error")])
        tok = reg.get("token", "")
        st, ov, _ = clients[1].get("/api/overview", token=tok)
        T.check(st == 200 and ov.get("production") is True and len(ov.get("models", [])) == 2 and len(ov.get("groups", [])) == 1, "登录后的控制台能识别生产模式且只展示可用模型和分组")
        st, ks, _ = clients[1].post("/api/key/create", {"name": "test", "group_id": "standard"}, token=tok)
        api_key = ks.get("key", "")
        T.check(st == 200 and bool(api_key), "生产可创建可用分组 Key", st)
        st, models, _ = clients[1].get("/v1/models", key=api_key)
        T.check(st == 200 and len(models.get("data", [])) == 2 and all(m.get("capability") == "real" for m in models["data"]), "新 Key 查询 /v1/models 与价目一致", [m.get("id") for m in models.get("data", [])])
        st, blocked, _ = clients[1].post("/api/key/create", {"name": "test", "group_id": "gpt"}, token=tok)
        T.check(st == 400 and blocked.get("error", {}).get("code") == "GROUP_UNAVAILABLE", "生产不能创建没有真实上游的分组 Key", st)
        st, inv, _ = clients[1].post("/api/invoice", {"order_id": "none", "title": "不应开具演示票据"}, token=tok)
        T.check(st == 503 and inv.get("error", {}).get("code") == "INVOICE_UNAVAILABLE", "生产不生成无税务效力的演示发票", st)
        for path in ("/api/channel/upstream", "/api/enterprise/customers"):
            st, data, _ = clients[1].get(path, token=tok)
            T.check(st == 503 and data.get("error", {}).get("code") == "PROTOTYPE_ONLY", "生产关闭未接线原型接口 "+path, st)
        st, products, _ = clients[1].get("/api/public/config")
        T.check(list(products.get("products", {})) == ["wallet"], "生产只开放已接线的钱包充值", list(products.get("products", {})))
        for client in clients:
            st, html, _ = client.get("/")
            T.check(st == 200 and "模拟数据" not in html and "99+" not in html and "所有模型调用为本地模拟" not in html, "首页无硬编码模拟提示或不可靠模型数")
        st, html, _ = clients[1].get("/login")
        T.check(st == 200 and "验证邮件" in html and "新用户注册即送" not in html and "regCaptcha" not in html,
                "登录页按生产配置更新奖励说明并改为邮箱验证（注册不再要求验证码）")
        st, html, _ = clients[1].get("/pricing")
        T.check(st == 200 and "原型演示" not in html and "数据为展示用途" not in html, "价格页不将已上线服务标注为演示报价")
        T.check("免费注册" not in clients[1].get("/clients")[1], "接入页不声称注册奖励")
        print("结果：PASS %d / FAIL %d" % (T.PASS, T.FAIL))
        return int(bool(T.FAIL))
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
