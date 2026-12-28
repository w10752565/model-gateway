# -*- coding: utf-8 -*-
"""湖北移动2（goldlok / GLM-5.3-Flash）内置上游接入回归：不访问真实上游。"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
os.environ["HUBEI_MOBILE2_API_KEY"] = "stub-hubei-mobile2-key"
import server as S

PASS = FAIL = 0


def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, extra)


class Stub(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        Stub.hits.append({"path": self.path, "auth": self.headers.get("Authorization"), "model": body.get("model")})
        obj = {"id": "chatcmpl-hb2", "object": "chat.completion", "created": int(time.time()),
               "model": body.get("model"),
               "choices": [{"index": 0, "message": {"role": "assistant", "content": "通了"},
                            "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 17, "completion_tokens": 6, "total_tokens": 23}}
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    print("=== 湖北移动2 上游接入验收 ===")
    reg = S.UPSTREAM_REGISTRY
    for mid in ("GLM-5.3-Flash", "glm-5.3-flash"):
        ck("注册表含 %s" % mid, mid in reg)
        spec = reg.get(mid) or {}
        ck("%s 指向 goldlok 且用专用环境变量" % mid,
           spec.get("base_url") == "https://api.goldlok.net/v1" and spec.get("key_env") == "HUBEI_MOBILE2_API_KEY", spec)
        ck("%s 上游模型名为 GLM-5.3-Flash" % mid,
           S.upstream_model_id(spec, mid) == "GLM-5.3-Flash")
        ck("%s 能力判定为 real" % mid, S.model_capability(mid) == "real")
    spec = reg["GLM-5.3-Flash"]
    ck("Key 从 HUBEI_MOBILE2_API_KEY 读取", S.upstream_key(spec) == "stub-hubei-mobile2-key")
    ck("标准分组、标价与成本字段齐备",
       spec.get("group_id") == "standard" and spec.get("vendor") == "湖北移动2"
       and spec.get("list_in") == 2.0 and spec.get("list_out") == 10.0
       and spec.get("cost_in") is not None and spec.get("cost_out") is not None)

    # 用桩服务验证实际转发路径、鉴权头、上游模型名和 usage 解析
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stub_spec = dict(spec, base_url="http://127.0.0.1:%d/v1" % srv.server_address[1])
    try:
        content, in_tok, out_tok, cr, cw, usage = S.upstream_completion(
            "GLM-5.3-Flash", stub_spec, [{"role": "user", "content": "hi"}], {"stream": False})
        hit = Stub.hits[-1] if Stub.hits else {}
        ck("转发路径 /v1/chat/completions", hit.get("path") == "/v1/chat/completions", hit)
        ck("Bearer 密钥正确下发", hit.get("auth") == "Bearer stub-hubei-mobile2-key", hit)
        ck("发给上游的 model 为 GLM-5.3-Flash", hit.get("model") == "GLM-5.3-Flash", hit)
        ck("回复与 usage 解析正确", content == "通了" and in_tok == 17 and out_tok == 6
           and usage.get("_usage_confirmed") is True, (content, in_tok, out_tok, usage))
        ck("成本按 spec 单价计算", S.upstream_cost(stub_spec, 17, 6) == round((17 * 2.0 + 6 * 10.0) / 1e6, 8))
    finally:
        srv.shutdown()

    os.environ.pop("HUBEI_MOBILE2_API_KEY", None)
    ck("未配密钥时能力判定为 unavailable", S.model_capability("GLM-5.3-Flash") == "unavailable")
    src = open(os.path.join(ROOT, "server.py"), encoding="utf-8").read()
    ck("上架 SQL 兼容 Postgres（无 SQLite 专属 INSERT OR REPLACE）", "INSERT OR REPLACE" not in src)

    print("\n========== 结果：湖北移动2 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
