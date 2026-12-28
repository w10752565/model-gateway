# -*- coding: utf-8 -*-
"""回归测试：/v1/chat/completions 带 stream=true 必须返回标准 OpenAI SSE。
修复前该端点忽略 stream 返回普通 JSON，导致客户端 Stream ended without finish_reason。
"""
import sys, json, tempfile
import test_p0p1 as T
from test_p0p1 import check


def main():
    tmp = tempfile.mkdtemp(prefix="gw_stream_")
    port = T.free_port()
    proc, log, code = None, None, 0
    try:
        proc, cl, log = T.start_server(tmp, port)
        st, r, _ = cl.post("/api/auth/register", {"email": "stream@t.com", "password": "pass123", "password2": "pass123"})
        tok = r["token"]
        st, r, _ = cl.post("/api/key/create", {"name": "stream-test", "group_id": "standard", "quota": None,
                                               "expires": None, "ip_allow": "", "allow_models": []}, token=tok)
        key = r["key"]

        print("== 1. 标准端点 stream=true 返回 SSE ==")
        st, raw, hdr = cl.post("/v1/chat/completions",
                               {"model": "deepseek-chat", "messages": [{"role": "user", "content": "流式测试"}],
                                "stream": True}, key=key)
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        check(st == 200 and "text/event-stream" in hdr.get("Content-Type", ""),
              "stream=true 返回 SSE Content-Type", (st, hdr.get("Content-Type")))
        check("data: " in text and "[DONE]" in text, "SSE 含 data 块与 [DONE]", text[:160])
        check('"delta"' in text and "chat.completion.chunk" in text, "SSE chunk 结构正确")
        check('"finish_reason": "stop"' in text, "SSE 含 finish_reason=stop")

        print("== 2. stream=false 仍返回普通 JSON ==")
        st, r2, hdr2 = cl.post("/v1/chat/completions",
                               {"model": "deepseek-chat", "messages": [{"role": "user", "content": "hi"}],
                                "stream": False}, key=key)
        check(st == 200 and isinstance(r2, dict) and "choices" in r2, "stream=false 返回 JSON", (st, type(r2).__name__))
        check(r2["choices"][0]["message"]["content"], "JSON 有回复内容")

        print("\n=========== 结果：stream PASS %d / FAIL %d ===========" % (T.PASS, T.FAIL))
        code = 0 if T.FAIL == 0 else 1
    finally:
        try:
            if proc: proc.terminate(); proc.wait(timeout=5)
        except Exception: pass
        try: log.close()
        except Exception: pass
        import shutil; shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
