# -*- coding: utf-8 -*-
"""
P3 端到端自测：多协议 API 层
====================================================================
覆盖：Responses API / Anthropic Messages / count_tokens / Gemini 原生 /
      图片 / 视频 / 余额查询(3种) / SSE 流式 / 统一计费与错误码。
复用 test_p0p1.py 的临时实例夹具，不碰生产数据。
用法：python test_p3.py
"""
import json
import os
import sys
import tempfile

import test_p0p1 as T
from test_p0p1 import check, call_chat


def reg(cl, email):
    return cl.post("/api/auth/register", {"email": email, "password": "pass123", "password2": "pass123"})


def main():
    tmp = tempfile.mkdtemp(prefix="gw_p3_")
    port = T.free_port()
    proc, log, code = None, None, 0
    try:
        proc, cl, log = T.start_server(tmp, port)
        print("== 1. 准备账号与 Key ==")
        st, js, _ = reg(cl, "p3@t.com")
        tok, uid = js["token"], js["user"]["id"]
        st, js, _ = cl.post("/api/key/create", {"name": "p3key"}, token=tok)
        key, gid = js["key"], js["id"]
        check(st == 200 and key.startswith("sk-gw-"), "创建 Key 成功")

        print("== 2. OpenAI Responses API ==")
        st, r, hdr = cl.post("/v1/responses", {"model": "deepseek-chat", "input": "用 responses 接口问好"}, key=key)
        check(st == 200 and r.get("object") == "response" and r.get("status") == "completed",
              "Responses API 200 + completed", (st, str(r)[:200]))
        check(r["output"][0]["content"][0]["type"] == "output_text" and "模拟" in r["output"][0]["content"][0]["text"],
              "Responses 输出结构正确（output_text）")
        check(r["usage"]["input_tokens"] > 0 and r["usage"]["output_tokens"] > 0, "Responses usage 有 token")
        b = r.get("_billing") or {}
        check(b.get("protocol") == "responses" and b.get("charged", 0) > 0 and b.get("list_cost", 0) >= b["charged"],
              "Responses 计费：charged>0 且 <= list_cost", b)
        check("X-Request-Id" in hdr, "Responses 带 X-Request-Id")

        print("== 3. Anthropic Messages API ==")
        st, r, hdr = cl.post("/v1/messages", {"model": "deepseek-chat", "max_tokens": 64,
            "messages": [{"role": "user", "content": "用 messages 接口问好"}]},
            key=None, headers={"X-API-Key": key, "Content-Type": "application/json"})
        check(st == 200 and r.get("type") == "message" and r.get("role") == "assistant",
              "Messages API 200（x-api-key 鉴权）", (st, str(r)[:200]))
        check(r["content"][0]["type"] == "text" and r.get("stop_reason") == "end_turn", "Messages 输出结构正确")
        check("cache_creation_input_tokens" in r["usage"] and "cache_read_input_tokens" in r["usage"],
              "Messages usage 含缓存分项")
        check((r.get("_billing") or {}).get("protocol") == "messages", "Messages 计费协议标记")

        st, r2, _ = cl.post("/v1/messages/count_tokens", {"model": "deepseek-chat",
            "messages": [{"role": "user", "content": "计数测试"}]}, key=key)
        check(st == 200 and r2.get("input_tokens", 0) > 0, "count_tokens 返回 input_tokens", (st, r2))

        print("== 4. Gemini 原生 API ==")
        st, r, _ = cl.post("/v1beta/models/deepseek-chat:generateContent", {
            "contents": [{"role": "user", "parts": [{"text": "用 gemini 原生接口问好"}]}]}, key=key)
        check(st == 200 and r.get("candidates") and r["candidates"][0]["content"]["parts"][0].get("text"),
              "Gemini generateContent 200", (st, str(r)[:200]))
        check(r["usageMetadata"]["promptTokenCount"] > 0 and "cachedContentTokenCount" in r["usageMetadata"],
              "Gemini usageMetadata 含缓存 token")
        check((r.get("_billing") or {}).get("protocol") == "gemini", "Gemini 计费协议标记")

        print("== 5. 图片 / 视频 ==")
        st, r, _ = cl.post("/v1/images/generations", {"model": "deepseek-chat", "prompt": "一只猫", "n": 2}, key=key)
        check(st == 200 and len(r.get("data", [])) == 2 and r["data"][0].get("b64_json"),
              "图片生成 200 且返回 2 张 b64_json", (st, str(r)[:200]))
        check((r.get("_billing") or {}).get("charged", 0) > 0, "图片调用已扣费")

        st, r, _ = cl.post("/v1/videos/generations", {"model": "deepseek-chat", "prompt": "海浪"}, key=key)
        check(st == 200 and r.get("status") == "completed" and r.get("data"), "视频生成 200", (st, str(r)[:200]))

        print("== 6. 余额查询 API ==")
        st, sub, _ = cl.get("/v1/dashboard/billing/subscription", token=key)
        check(st == 200 and sub.get("object") == "billing_subscription" and sub.get("hard_limit_usd", 0) > 0,
              "OpenAI subscription 余额接口", (st, str(sub)[:200]))
        st, usage, _ = cl.get("/v1/dashboard/billing/usage", token=key)
        check(st == 200 and usage.get("object") == "list" and usage.get("total_usage", 0) > 0,
              "OpenAI usage 接口（total_usage>0）", (st, str(usage)[:200]))
        st, nt, _ = cl.get("/api/usage/token/", token=key)
        check(st == 200 and nt.get("success") and nt["data"].get("total_usage", 0) > 0,
              "New-API 风格 /api/usage/token/", (st, str(nt)[:200]))
        check(nt["data"]["balance"] == sub["hard_limit_usd"], "两种余额接口金额一致")

        print("== 7. SSE 流式 ==")
        st, raw, hdr = cl.post("/v1/stream/chat/completions",
            {"model": "deepseek-chat", "messages": [{"role": "user", "content": "流式测试"}], "stream": True}, key=key)
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        check(st == 200 and "text/event-stream" in hdr.get("Content-Type", ""), "SSE Content-Type 正确", (st, hdr.get("Content-Type")))
        check("data: " in text and "[DONE]" in text, "SSE 含 data 块与 [DONE]", text[:200])
        check('"delta"' in text and "chat.completion.chunk" in text, "SSE chunk 结构正确")

        print("== 8. 错误码与隔离 ==")
        st, r, _ = cl.post("/v1/responses", {"model": "no-such", "input": "x"}, key=key)
        check(st == 404 and r["error"]["code"] == "model_not_found", "Responses 未知模型 404")
        st, r, _ = cl.post("/v1/messages", {"model": "deepseek-chat", "messages": []}, key="sk-gw-bad")
        check(st == 401 and r["error"]["code"] == "invalid_api_key", "Messages 无效 Key 401")
        st, r, _ = cl.get("/v1/dashboard/billing/subscription", token="bad")
        check(st in (401, 404), "余额接口未授权拒绝", st)

        st, ov, _ = cl.get("/api/overview", token=tok)
        d = ov.get("dash") or {}
        # P0-4：count_tokens 只计数不落账，故 7 次调用里只有 6 次计入用量
        check(d.get("req_total", 0) >= 6, "看板统计所有协议调用（count_tokens 不计）", d.get("req_total"))
        st, logs, _ = cl.get("/api/logs?type=consume", token=tok)
        clients = {x.get("client") for x in logs.get("logs", [])}
        check({"responses", "messages", "gemini", "images", "videos", "stream"} <= clients,
              "日志按协议记录 client", clients)

        print("\n================ 结果：P3 PASS %d / FAIL %d ================" % (T.PASS, T.FAIL))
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
