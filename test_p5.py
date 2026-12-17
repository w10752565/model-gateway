# -*- coding: utf-8 -*-
"""P5 自测：站内消息 / 注册验证码 / 用户名查重 / 通知分类 / 批量建 Key。"""
import sys, tempfile
import test_p0p1 as T
from test_p0p1 import check

def reg(cl, email, **kw):
    b={"email":email,"password":"pass123","password2":"pass123"}; b.update(kw)
    return cl.post("/api/auth/register", b)

def main():
    tmp=tempfile.mkdtemp(prefix="gw_p5_"); port=T.free_port()
    proc,log,code=None,None,0
    try:
        proc,cl,log=T.start_server(tmp,port)
        print("== 1. 注册验证码挑战 / 校验 ==")
        st,ch,_=cl.post("/api/registration-captcha/challenge",{})
        check(st==200 and ch.get("challenge_id") and "+" in ch.get("question",""),
              "生成验证码挑战",(st,ch))
        cid=ch["challenge_id"]; q=ch["question"]
        import re
        nums=re.findall(r'\d+',q)
        ans=int(nums[0])+int(nums[1])
        st,v,_=cl.post("/api/registration-captcha/verify",{"challenge_id":cid,"answer":str(ans)})
        check(st==200 and v.get("captcha_token","").startswith("ok:"),"验证码校验通过",(st,v))
        cap=v["captcha_token"]
        st,v3,_=cl.post("/api/registration-captcha/verify",{"challenge_id":cid,"answer":"999"})
        check(st==400,"错误答案拒绝")

        print("== 2. 用户名查重 ==")
        st,u,_=cl.get("/api/user/check_username?username=claw_demo")
        check(st==200 and u.get("available") is True,"未占用用户名可用",(st,u))
        st,r,_=reg(cl,"p5a@t.com",username="claw_demo",captcha_token=cap)
        check(st==200,"带用户名+验证码注册成功",(st,str(r)[:200]))
        tok=r["token"]
        st,rx,_=reg(cl,"p5reuse@t.com",captcha_token=cap)
        check(st==400 and rx["error"]["code"]=="CAPTCHA_INVALID","验证码用过后注册被拒")
        st,u2,_=cl.get("/api/user/check_username?username=claw_demo")
        check(st==200 and u2.get("available") is False,"已占用用户名不可用",(st,u2))
        st,r2,_=reg(cl,"p5b@t.com",username="claw_demo")
        check(st==409 and r2["error"]["code"]=="USERNAME_TAKEN","重复用户名注册 409")

        print("== 3. 站内消息 ==")
        st,ib,_=cl.get("/api/inbox",token=tok)
        check(st==200 and len(ib.get("messages",[]))>=1 and ib.get("unread",0)>=1,
              "注册后收到欢迎站内信",(st,ib))
        mid=ib["messages"][0]["id"]
        st,cnt,_=cl.get("/api/inbox/unread-count",token=tok)
        check(cnt.get("unread",0)>=1,"未读数接口")
        st,_,_=cl.post("/api/user/inbox/read",{"id":mid},token=tok)
        st,ib2,_=cl.get("/api/inbox",token=tok)
        check(next(m for m in ib2["messages"] if m["id"]==mid)["read"]==1,"单条已读生效")
        st,_,_=cl.post("/api/user/inbox/read-all",{},token=tok)
        st,cnt2,_=cl.get("/api/inbox/unread-count",token=tok)
        check(cnt2.get("unread",0)==0,"全部已读生效",cnt2)

        print("== 4. 邮件通知分类 ==")
        st,p,_=cl.get("/api/user/self/notify-email-categories",token=tok)
        check(st==200 and len(p.get("categories",[]))>=5,"通知分类列表",(st,p))
        st,_,_=cl.post("/api/user/self/notify-email-categories",
                       {"prefs":{"计费与余额":False,"工单进度":True}},token=tok)
        st,p2,_=cl.get("/api/user/self/notify-email-categories",token=tok)
        check(p2["prefs"]["计费与余额"] is False and p2["prefs"]["工单进度"] is True,
              "通知偏好保存生效",p2["prefs"])

        print("== 5. 批量建 Key ==")
        st,bk,_=cl.post("/api/token/batch/keys",{"count":3,"prefix":"ci","group_id":"standard"},token=tok)
        check(st==200 and len(bk.get("keys",[]))==3,"批量创建 3 把 Key",(st,str(bk)[:200]))
        check(all(k["key"].startswith("sk-gw-") and k["tail"] for k in bk["keys"]),"批量 Key 结构正确")
        st,keys,_=cl.get("/api/keys",token=tok)
        check(len(keys.get("keys",[]))==3,"Key 列表可见 3 把",len(keys.get("keys",[])))
        st,ch2,_=cl.post("/v1/chat/completions",{"model":"deepseek-chat",
            "messages":[{"role":"user","content":"批量key测试"}]},key=bk["keys"][0]["key"])
        check(st==200,"批量 Key 可正常调用",st)

        print("== 6. 子账户权限 ==")
        st,sr,_=reg(cl,"p5sub@t.com",invite="INVALID")
        check(st==400,"无效邀请注册拒绝")
        print("\n================ 结果：P5 PASS %d / FAIL %d ================"%(T.PASS,T.FAIL))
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
