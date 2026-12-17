# -*- coding: utf-8 -*-
"""P4 自测：公开页面 + 定价接口。复用临时实例夹具。"""
import sys, tempfile
import test_p0p1 as T
from test_p0p1 import check

def main():
    tmp=tempfile.mkdtemp(prefix="gw_p4_"); port=T.free_port()
    proc,log,code=None,None,0
    try:
        proc,cl,log=T.start_server(tmp,port)
        print("== 定价接口 ==")
        st,d,_=cl.get("/api/pricing")
        check(st==200 and len(d.get("groups",[]))==7,"定价接口返回 7 分组",len(d.get("groups",[])))
        g={x["id"]:x for x in d.get("groups",[])}
        check(abs(g["codex"]["pct"]-0.045)<1e-9 and abs(g["grok"]["pct"]-0.035)<1e-9,
              "分组折扣正确（Codex 4.5% / Grok 3.5%）")
        check(sum(len(x["models"]) for x in d["groups"])>=35,"模型总数 >= 35",
              sum(len(x["models"]) for x in d["groups"]))
        m=g["codex"]["models"][0]
        check(m["price_in"]<m["list_in"] and m["price_out"]<m["list_out"],
              "本站价低于官方标价（双价）",m)
        print("== 公开页面 ==")
        pages={"/pricing":"模型价格","/docs":"帮助文档","/speedtest":"线路测速",
               "/privacy-policy":"隐私政策","/refund-policy":"退款政策","/user-agreement":"用户协议"}
        for p,title in pages.items():
            st,html,_=cl.get(p)
            check(st==200 and isinstance(html,str) and title in html, "页面 %s 可访问且标题正确"%p,st)
        st,html,_=cl.get("/pricing")
        check("api/pricing" in html and "tabs" in html,"定价页从接口动态渲染")
        st,html,_=cl.get("/docs")
        check("getting-started" in html or "API 参考" in html,"文档页含分类结构")
        st,html,_=cl.get("/")
        check("/pricing" in html and "/docs" in html and "/speedtest" in html,"落地页导航补齐新入口")
        print("\n================ 结果：P4 PASS %d / FAIL %d ================"%(T.PASS,T.FAIL))
        code=0 if T.FAIL==0 else 1
    finally:
        try:
            if proc: proc.terminate();proc.wait(timeout=5)
        except Exception: pass
        try: log.close()
        except Exception: pass
        import shutil; shutil.rmtree(tmp,ignore_errors=True)
    sys.exit(code)

if __name__=="__main__": main()
