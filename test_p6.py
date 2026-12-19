# -*- coding: utf-8 -*-
"""P6 自测：渠道路由/上游/Key池 + 人民币钱包/应收/授信。"""
import sys,tempfile
import test_p0p1 as T
from test_p0p1 import check

def reg(cl,e,**kw):
    b={"email":e,"password":"pass123","password2":"pass123"};b.update(kw)
    st,js,_=cl.post("/api/auth/register",b)
    return st,js

def main():
    tmp=tempfile.mkdtemp(prefix="gw_p6_");port=T.free_port()
    proc,log,code=None,None,0
    try:
        proc,cl,log=T.start_server(tmp,port)
        st,r=reg(cl,"p6a@t.com");tok=r["token"]
        print("== 1. 上游线路 ==")
        st,u,_=cl.post("/api/channel/upstream",{"name":"主线路","base_url":"https://api.example.com/v1","api_key":"sk-secret-123","group_id":"standard"},token=tok)
        check(st==200 and u.get("id","").startswith("up_"),"创建上游",(st,u))
        up=u["id"]
        st,d,_=cl.get("/api/channel/upstream",token=tok)
        check(len(d.get("upstreams",[]))==1 and "api_key" not in d["upstreams"][0],
              "上游列表不回显 Key 明文",d)
        st,bad,_=cl.post("/api/channel/upstream",{"name":"x","base_url":"ftp://bad"},token=tok)
        check(st==400 and bad["error"]["code"]=="BAD_URL","非法 base_url 拒绝")
        print("== 2. 渠道路由 ==")
        st,r,_=cl.post("/api/channel/routing",{"name":"GPT走主线路","match_model":"gpt-*","upstream_id":up,"priority":10},token=tok)
        check(st==200 and r.get("id","").startswith("rt_"),"创建路由",(st,r))
        rt=r["id"]
        st,d,_=cl.get("/api/channel/routing",token=tok)
        check(len(d.get("routes",[]))==1 and d["routes"][0]["upstream_id"]==up,"路由列表正确")
        st,_,_=cl.post("/api/channel/routing",{"action":"toggle","id":rt},token=tok)
        st,d,_=cl.get("/api/channel/routing",token=tok)
        check(d["routes"][0]["enabled"]==0,"路由启停切换生效")
        print("== 3. Key 池 ==")
        st,p,_=cl.post("/api/channel/key-pools",{"name":"池A","group_id":"standard","total":50},token=tok)
        check(st==200 and p.get("id","").startswith("kp_"),"创建 Key 池",(st,p))
        st,d,_=cl.get("/api/channel/key-pools",token=tok)
        check(d["pools"][0]["total"]==50 and d["pools"][0]["used"]==0,"Key 池数据正确")
        st,_,_=cl.post("/api/channel/key-pools",{"action":"delete","id":p["id"]},token=tok)
        st,d,_=cl.get("/api/channel/key-pools",token=tok)
        check(len(d["pools"])==0,"删除 Key 池")
        print("== 4. 人民币钱包 ==")
        st,w,_=cl.get("/api/rmb-wallet",token=tok)
        check(st==200 and w["wallet"]["balance"]==0,"初始余额 0")
        st,w,_=cl.post("/api/rmb-wallet/topup",{"amount":100},token=tok)
        check(st==200 and w["status"]=="pending" and w["balance"]==0,"P0-1 人民币充值只建待核订单，零入账",(st,w))
        st,w2,_=cl.get("/api/rmb-wallet",token=tok)
        check(w2["wallet"]["balance"]==0,"待核订单后钱包余额仍 0")
        st,w,_=cl.post("/api/rmb-wallet/topup",{"amount":50.5},token=tok)
        check(st==200 and w["status"]=="pending","第二笔也只建待核单")
        st,bad,_=cl.post("/api/rmb-wallet/topup",{"amount":-5},token=tok)
        check(st==400,"负数充值拒绝")
        print("== 5. 应收账款 ==")
        st,rc,_=cl.post("/api/receivables",{"customer":"企业客户A","amount":800},token=tok)
        check(st==200 and rc.get("id","").startswith("rc_"),"创建应收",(st,rc))
        st,d,_=cl.get("/api/receivables",token=tok)
        check(d["receivables"][0]["status"]=="pending","应收初始 pending")
        st,_,_=cl.post("/api/receivables",{"action":"settle","id":rc["id"]},token=tok)
        st,d,_=cl.get("/api/receivables",token=tok)
        check(d["receivables"][0]["status"]=="paid","应收结清")
        print("== 6. 授信发放 ==")
        st,r2=reg(cl,"p6b@t.com");tok2=r2["token"]
        ADMIN={"X-Admin-Token":"test-admin-token"}
        st,no,_=cl.post("/api/credit-grants",{"email":"p6b@t.com","amount":20},token=tok)
        check(st==403 and no["error"]["code"]=="CREDIT_FORBIDDEN","P0-2 普通账号发授信被拒",(st,no))
        st,cg,_=cl.post("/api/credit-grants",{"email":"p6b@t.com","amount":20,"note":"测试授信"},token=tok,headers=ADMIN)
        check(st==200 and cg.get("amount")==20,"管理员发放授信 ¥20",(st,cg))
        st,ov,_=cl.get("/api/auth/me",token=tok2)
        check(abs(ov["user"]["balance"]-108.0)<1e-6,"接收方余额 88+20=108",ov["user"]["balance"])
        st,ib,_=cl.get("/api/inbox",token=tok2)
        check(any(m["kind"]=="credit" for m in ib["messages"]),"接收方收到授信站内信")
        st,d,_=cl.get("/api/credit-grants",token=tok)
        check(len(d["granted"])==1 and len(d["received"])==0,"授信发放/接收列表正确")
        st,bad,_=cl.post("/api/credit-grants",{"email":"p6a@t.com","amount":5},token=tok,headers=ADMIN)
        check(st==400 and bad["error"]["code"]=="NO_TARGET","不能给自己发放")
        print("== 7. 子账户权限 ==")
        st,_,_=cl.post("/api/sub/toggle",{"enabled":True},token=tok)
        st,iv,_=cl.post("/api/sub/invite/create",{"name":"t"},token=tok)
        st,r3=reg(cl,"p6sub@t.com",invite=iv["invite"]["token"]);tok3=r3["token"]
        st,bad,_=cl.post("/api/credit-grants",{"email":"p6b@t.com","amount":5},token=tok3)
        check(st==403 and bad["error"]["code"]=="SUB_ACCOUNT_FORBIDDEN","子账户不能发放授信")
        st,bad,_=cl.post("/api/rmb-wallet/topup",{"amount":10},token=tok3)
        check(st==403,"子账户不能充值人民币钱包")
        print("\n================ 结果：P6 PASS %d / FAIL %d ================"%(T.PASS,T.FAIL))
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
