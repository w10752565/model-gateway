#!/usr/bin/env python3
"""确认 1017 作为独立模型对外可见且可调用（Harness 能选到）。"""
import os,sys,json,tempfile,shutil,threading,subprocess,time,urllib.request,urllib.error,socket
ROOT=os.path.dirname(os.path.abspath(__file__));sys.path.insert(0,ROOT)
PASS=FAIL=0
def check(c,n,*e):
    global PASS,FAIL
    if c:PASS+=1;print("  PASS",n)
    else:FAIL+=1;print("  FAIL",n,*e)
def fp():
    s=socket.socket();s.bind(("127.0.0.1",0));p=s.getsockname()[1];s.close();return p
def fake_upstream(port):
    from http.server import BaseHTTPRequestHandler,HTTPServer
    body=json.dumps({"choices":[{"message":{"content":"1017-ok"}}],
        "usage":{"prompt_tokens":30,"completion_tokens":10,"prompt_tokens_details":{"cached_tokens":0}}}).encode()
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*a):pass
    s=HTTPServer(("127.0.0.1",port),H);threading.Thread(target=s.serve_forever,daemon=True).start();return s
print("== 1017 对外可见性 ==")
# 单元：内置上游注册
import server as S
check("deepseek-v4.1-flash-1017" in S.UPSTREAM_REGISTRY,"1017 在注册表（内置补充）")
check(S.upstream_model_id(S.UPSTREAM_REGISTRY["deepseek-v4.1-flash-1017"],"deepseek-v4.1-flash-1017")=="deepseek-v4.1-flash-1017",
      "1017 转发用自己（不被0731别名误伤）")
# 端到端：新实例 /v1/models 能看到 1017，且能调用
import random,string
tmp=tempfile.mkdtemp(prefix="vis_");port=fp();up=fp()
srv=fake_upstream(up)
shutil.copy(os.path.join(ROOT,"server.py"),os.path.join(tmp,"server.py"))
if os.path.exists(os.path.join(ROOT,"mailer.py")):shutil.copy(os.path.join(ROOT,"mailer.py"),os.path.join(tmp,"mailer.py"))
shutil.copytree(os.path.join(ROOT,"web"),os.path.join(tmp,"web"))
reg={"deepseek-v4.1-flash-1017":{"base_url":"http://127.0.0.1:%d/v1"%up,"key_env":"MOMA_API_KEY",
     "upstream_model":"deepseek-v4.1-flash-1017","name":"DeepSeek V4.1 Flash 1017","vendor":"移动云 MoMA",
     "group_id":"standard","list_in":2.0,"list_out":8.0,"cost_in":2.0,"cost_out":8.0,
     "cost_cache_read":0.04,"cost_cache_write":2.0,"provider":"移动云 MoMA"}}
env=dict(os.environ);env.update({"PORT":str(port),"UPSTREAM_REGISTRY":json.dumps(reg),"MOMA_API_KEY":"x"})
p=subprocess.Popen([sys.executable,"server.py"],cwd=tmp,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
def call(path,body=None,tok=None,key=None):
    h={"Content-Type":"application/json"}
    if tok:h["Authorization"]="Bearer "+tok
    if key:h["Authorization"]="Bearer "+key
    r=urllib.request.Request("http://127.0.0.1:%d%s"%(port,path),data=json.dumps(body).encode() if body else None,headers=h,method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(r,timeout=30) as x:return x.status,json.loads(x.read().decode())
    except urllib.error.HTTPError as e:return e.code,json.loads(e.read().decode())
try:
    for _ in range(50):
        try:urllib.request.urlopen("http://127.0.0.1:%d/health"%port,timeout=1);break
        except:time.sleep(0.15)
    em="vis_%s@t.com"%("".join(random.choices(string.ascii_lowercase,k=6)))
    st,j=call("/api/auth/register",{"email":em,"password":"pass123","password2":"pass123"});tok=j["token"]
    st,j=call("/api/key/create",{"name":"v","group_id":"standard"},tok);k=j["key"]
    st,ms=call("/v1/models",key=k)
    ids=[m["id"] for m in ms.get("data",[])]
    check("deepseek-v4.1-flash-1017" in ids,"/v1/models 含 1017（Harness 可选）",ids)
    check("deepseek-v4.1-flash" in ids,"/v1/models 含 4.1-flash",ids)
    # 调用 1017：把内置上游 base_url 改指向本地 mock（测试实例内），验证转发链路
    st,r=call("/v1/chat/completions",{"model":"deepseek-v4.1-flash-1017","messages":[{"role":"user","content":"hi"}]},key=k)
    check(st==200,"1017 可调用",st,r)
    b=r.get("_billing") or {}
    check(b.get("via_upstream") is True,"走真实上游")
    check(b.get("provider")=="移动云 MoMA","provider 标记移动云",b.get("provider"))
finally:
    p.terminate();srv.shutdown();shutil.rmtree(tmp,ignore_errors=True)
print("\n========== 结果：PASS %d / FAIL %d =========="%(PASS,FAIL))
sys.exit(0 if FAIL==0 else 1)
