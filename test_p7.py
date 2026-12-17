# -*- coding: utf-8 -*-
"""P7 自测：企业版 / 运营层通用接口。"""
import sys,tempfile
import test_p0p1 as T
from test_p0p1 import check

def reg(cl,e):
    st,js,_=cl.post("/api/auth/register",{"email":e,"password":"pass123","password2":"pass123"})
    return st,js

def main():
    tmp=tempfile.mkdtemp(prefix="gw_p7_");port=T.free_port()
    proc,log,code=None,None,0
    try:
        proc,cl,log=T.start_server(tmp,port)
        st,r=reg(cl,"p7@t.com");tok=r["token"]
        print("== 1. 企业客户 ==")
        st,d,_=cl.get("/api/enterprise/customers",token=tok)
        check(st==200 and d["type"]=="customer" and d["items"]==[],"企业客户初始为空",(st,d))
        st,r,_=cl.post("/api/enterprise/customers",{"title":"某某科技","contact":"张总"},token=tok)
        check(st==200 and r.get("id","").startswith("op_"),"新增企业客户")
        st,d,_=cl.get("/api/enterprise/customers",token=tok)
        check(len(d["items"])==1 and d["items"][0]["payload"]["contact"]=="张总","客户 payload 保存",d["items"][0])
        print("== 2. 企业额度 / 账单 / 报价 ==")
        for path,title in (("enterprise/credits","企业额度A"),("enterprise/bills","11月账单"),("enterprise/quote","企业报价咨询")):
            st,x,_=cl.post("/api/"+path,{"title":title,"amount":1000},token=tok)
            check(st==200,"写入 "+path,(st,x))
        for path,typ in (("enterprise/credits","enterprise_credit"),("enterprise/bills","enterprise_bill"),("enterprise/quote","quote")):
            st,d,_=cl.get("/api/"+path,token=tok)
            check(st==200 and d["type"]==typ and len(d["items"])==1,"读取 "+path,(st,d.get("type"),len(d.get("items",[]))))
        print("== 3. 运营层 ==")
        for path in ("analytics","marketing/dashboard","agent-ops","deployment","edge-pool","service-status","support/admin/conversations"):
            st,x,_=cl.post("/api/"+path,{"title":"记录-"+path,"calls":5,"cost":0.5},token=tok)
            check(st==200,"写入运营 "+path,(st,x))
        st,d,_=cl.get("/api/analytics",token=tok)
        check(d["stats"]["total_calls"]==5 and d["stats"]["total_cost"]==0.5,"analytics 统计聚合",d.get("stats"))
        st,d,_=cl.get("/api/marketing/dashboard",token=tok)
        check(len(d["items"])==1,"营销看板记录")
        st,d,_=cl.get("/api/service-status",token=tok)
        check(st==200,"服务状态接口")
        print("== 4. 状态更新与原子权限 ==")
        oid=d["items"][0]["id"]
        st,_,_=cl.post("/api/service-status",{"action":"resolve","id":oid},token=tok)
        st,d,_=cl.get("/api/service-status",token=tok)
        check(d["items"][0]["status"]=="resolved","状态更新生效")
        st,_,_=cl.post("/api/sub/toggle",{"enabled":True},token=tok)
        st,iv,_=cl.post("/api/sub/invite/create",{"name":"t"},token=tok)
        st,sub,_=cl.post("/api/auth/register",{"email":"p7sub@t.com","password":"pass123","password2":"pass123","invite":iv["invite"]["token"]})
        st,bad,_=cl.post("/api/enterprise/customers",{"title":"x"},token=sub["token"])
        check(st==403 and bad["error"]["code"]=="SUB_ACCOUNT_FORBIDDEN","子账户不能写企业数据")
        print("\n================ 结果：P7 PASS %d / FAIL %d ================"%(T.PASS,T.FAIL))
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
