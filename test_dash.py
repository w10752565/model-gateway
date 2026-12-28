# -*- coding: utf-8 -*-
"""
数据看板（dash）端到端自测
====================================================================
复用 test_p0p1.py 的临时实例夹具（独立 SQLite，跑完清理），不碰正式数据。
覆盖：/api/overview.dash 各项指标（陪伴天数/连续活跃/7天用量成本/缓存价值/
      使用类型/模型分布/成功率/活跃度排名/子账户口径）+ 控制台页面新元素。
用法：python test_dash.py
"""
import os
import sys
import tempfile
import time

import test_p0p1 as T
from test_p0p1 import check, call_chat


def reg(cl, email, **kw):
    body = {"email": email, "password": "pass123", "password2": "pass123"}
    body.update(kw)
    return cl.post("/api/auth/register", body)


def overview(cl, tok):
    st, js, _ = cl.get("/api/overview", token=tok)
    return st, js, js.get("dash") or {}


def main():
    tmp = tempfile.mkdtemp(prefix="gw_dash_")
    port = T.free_port()
    proc, log, code = None, None, 0
    try:
        proc, cl, log = T.start_server(tmp, port)

        print("== 1. 空账号：看板初始值 ==")
        st, js, _ = reg(cl, "d@t.com")
        tok_a, uid_a = js["token"], js["user"]["id"]
        st, ov, D = overview(cl, tok_a)
        check(st == 200 and isinstance(D, dict) and D, "overview 返回 dash 数据块")
        check(D.get("req_total") == 0 and D.get("attempts") == 0, "新账号请求数 0")
        check((D.get("persona") or {}).get("key") == "new", "新账号使用类型 = 新手上路")
        check(D.get("streak") == 0 and D.get("active_7d") == 0, "连续活跃 0 天 / 7 天活跃 0 天")
        check(D.get("days_with_us") == 1, "陪伴天数从第 1 天起算", D.get("days_with_us"))
        check(len(D.get("activity") or []) == 7, "activity 返回近 7 天桶")
        check(D.get("success_rate") is None, "无调用时成功率 None")
        check(D.get("percentile") is None, "无调用时不做排名")
        check([m["days"] for m in D.get("milestones", [])] == [5, 10, 15]
              and not any(m["done"] for m in D["milestones"]), "连续活跃里程碑 5/10/15 均未达成")
        check(D.get("models_count") == len(ov.get("models", [])) and D.get("groups_count") == len(ov.get("groups", [])), "看板模型数/分组数与实际展示一致")

        print("== 2. 两次成功调用 + 一次失败：KPI / 成本 / 精度 ==")
        st, js, _ = cl.post("/api/key/create", {"name": "k1"}, token=tok_a)
        k1 = js["key"]
        content = "a" * 100
        st, r1, _ = call_chat(cl, k1, "deepseek-chat", content)
        check(st == 200, "第 1 次调用成功")
        msgs = [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "b" * 80}]
        st, r2, _ = cl.post("/v1/chat/completions", {"model": "deepseek-chat", "messages": msgs}, key=k1)
        check(st == 200, "第 2 次多轮调用成功（命中缓存读）")
        st, r3, _ = call_chat(cl, k1, "no-such-model", "x")
        check(st == 404 and r3["error"]["code"] == "model_not_found", "第 3 次失败（模型不存在）")

        t1 = r1["usage"]["prompt_tokens"] + r1["usage"]["completion_tokens"]
        t2 = r2["usage"]["prompt_tokens"] + r2["usage"]["completion_tokens"]
        cr = r2["usage"]["prompt_tokens_details"]["cached_tokens"]
        exp_cache_val = round(cr * (2.0 - 0.2) * 0.5 / 1e6, 8)

        st, ov, D = overview(cl, tok_a)
        check(D.get("req_total") == 2 and D.get("attempts") == 3, "请求总数 2 / 尝试 3", (D.get("req_total"), D.get("attempts")))
        check(abs((D.get("success_rate") or 0) - 2 / 3) < 1e-4, "成功率 = 2/3", D.get("success_rate"))
        check(D.get("err_7d") == 1, "近 7 天失败调用 1 次（提示条用）")
        check(D.get("tok_total") == t1 + t2, "Token 用量 = 两次成功调用 in+out 之和", (D.get("tok_total"), t1 + t2))
        check(D.get("req_7d") == 2, "近 7 天请求 2 次")
        check(abs(D.get("cost_7d") - ov["total_cost"]) < 1e-9, "近 7 天实付 = total_cost")
        check(abs(D.get("list_7d") - ov["list_cost"]) < 1e-9, "近 7 天官网价 = list_cost")
        check(abs(D.get("savings_7d") - ov["savings"]) < 1e-9 and D.get("savings_7d") > 0, "近 7 天节省 = list - charged 且 > 0")
        check(abs(D.get("cache_value_7d") - exp_cache_val) < 1e-9, "缓存价值 = 命中 tokens×(输入价−缓存价)×折扣/1M",
              (D.get("cache_value_7d"), exp_cache_val))
        check(D.get("cache_value_7d") > 0, "缓存价值 > 0")
        today = D["activity"][-1]
        check(today["calls"] == 2, "activity 今日 = 2 次", today)
        check(D.get("active_7d") == 1 and D.get("streak") == 1, "7 天活跃 1 天 / 连续 1 天")
        check((D.get("model_top") or [{}])[0].get("id") == "deepseek-chat"
              and D["model_top"][0]["calls"] == 2 and abs(D["model_top"][0]["share"] - 1.0) < 1e-9,
              "模型分布 Top1 = deepseek-chat 2 次 100%")
        check((D.get("persona") or {}).get("key") == "light", "短请求画像 = 轻量问答者", D.get("persona"))
        check(D.get("percentile") == 100 and D.get("active_accounts") == 1, "仅 1 个活跃账号 → 前 100%", (D.get("percentile"), D.get("active_accounts")))
        check(ov.get("ok_calls") == 2 and "total_cost" in ov, "原 overview 字段保持兼容")

        print("== 3. 第二名用户 + 长上下文：画像切换 / 活跃度排名 ==")
        st, js, _ = reg(cl, "e@t.com")
        tok_b = js["token"]
        st, js, _ = cl.post("/api/key/create", {"name": "kb"}, token=tok_b)
        kb = js["key"]
        t0 = time.time()
        st, rb, _ = call_chat(cl, kb, "deepseek-chat", "长" * 12000)
        check(st == 200, "长上下文调用成功")
        st, ov_b, DB = overview(cl, tok_b)
        check((DB.get("persona") or {}).get("key") == "deep", "长上下文画像 = 深度推理者", DB.get("persona"))
        check(rb["usage"]["prompt_tokens"] >= 6000, "长上下文 prompt_tokens ≥ 6000", rb["usage"]["prompt_tokens"])
        st, ov_a2, DA = overview(cl, tok_a)
        check(DA.get("active_accounts") == 2, "活跃账号数 = 2")
        check(DA.get("percentile") == 50 and DB.get("percentile") == 100,
              "排名：A 2 次前 50% / B 1 次前 100%", (DA.get("percentile"), DB.get("percentile")))
        check(DB.get("percentile") is not None, "排名有值")

        print("== 4. 子账户口径：只看自己的用量 ==")
        st, js, _ = cl.post("/api/sub/toggle", {"enabled": True}, token=tok_a)
        st, js, _ = cl.post("/api/sub/invite/create", {"name": "组", "max_uses": 3}, token=tok_a)
        inv = js["invite"]["token"]
        st, js, _ = reg(cl, "sub@t.com", invite=inv)
        tok_s, uid_s = js["token"], js["user"]["id"]
        st, ov_s, DS = overview(cl, tok_s)
        check(st == 200 and ov_s.get("is_sub"), "子账户 overview 正常")
        check(DS.get("req_total") == 0 and (DS.get("persona") or {}).get("key") == "new", "子账户看板只统计自己（0 次）")
        check(ov_s.get("balance") == ov_a2.get("balance"), "子账户看板余额仍显示主账号余额")
        st, js, _ = cl.post("/api/key/create", {"name": "ks"}, token=tok_s)
        st, rs, _ = call_chat(cl, js["key"], "deepseek-chat", "hi")
        st, ov_s2, DS2 = overview(cl, tok_s)
        check(DS2.get("req_total") == 1 and DS2.get("err_7d") == 0, "子账户调用后看板 = 1 次")
        st, ov_a3, DA3 = overview(cl, tok_a)
        check(DA3.get("req_total") == 3, "主账号看板汇总自己 + 成员（2+1）", DA3.get("req_total"))

        print("== 5. 控制台页面：新布局元素存在 ==")
        st, html, _ = cl.get("/console")
        check(st == 200 and isinstance(html, str), "GET /console 返回页面")
        for token in ('id="p-overview"', 'class="tipbar"', 'class="hero"', 'id="heroSpark"', 'id="heroTitle"',
                      'id="k-req"', 'id="k-tok"', 'id="k-save"', 'id="k-bal"', 'id="d-persona"',
                      'id="d-miles"', 'id="d-minis"', 'id="d-mbars"', 'id="d-save7"', 'id="d-costrows"',
                      'id="p-models"', 'class="mgroup"', 'id="planCards"'):
            check(token in html, "控制台含元素 %s" % token)
        check('已陪伴你使用 AI 处理工作' in html, "问候语模板已内置在脚本中")
        check('/v1/chat/completions' in html, "模型页保留快速开始 curl 示例")

        print("\n================ 结果：dash PASS %d / FAIL %d ================" % (T.PASS, T.FAIL))
        code = 0 if T.FAIL == 0 else 1
    finally:
        try:
            if proc:
                proc.terminate()
                proc.wait(timeout=5)
        except Exception:
            pass
        try:
            log.close()
        except Exception:
            pass
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
