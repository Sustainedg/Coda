import os
if os.environ.get('CODA_REVIEW_TMP') != os.getcwd():
    raise SystemExit('请使用同目录下的 run.py 在隔离目录中运行')
import asyncio,os,json,shutil,pathlib,secrets
from app.agents import get_agent,AgentContext
from app.agents.mcp import McpServerSpec,plan_required_http_env
from app.runtime import mcp_bridge_protocol as p
from app.runtime.mcp_bridge import BridgeManager
from test_mcp_bridge_protocol import _FakeRaw,_FakeLease
from verify_mcp_transports import MockServers
async def main():
    mgr=BridgeManager()
    raw=_FakeRaw()
    raw.tools_pages=[{'tools':[{'name':'echo','description':'echo','inputSchema':{'type':'object','properties':{}}}]}]
    ticket=p.TICKET_PREFIX+secrets.token_urlsafe(32)
    mgr._leases_by_ticket[ticket]=_FakeLease(ticket,raw)
    seen=[]
    orig=p._handle_post
    async def observe(req,*args):
        data=await req.json()
        response=await orig(req,*args)
        seen.append((data.get('method'),(data.get('params') or {}).get('protocolVersion'),response.status_code,json.loads(response.body or '{}').get('error',{}).get('message')))
        return response
    p._handle_post=observe
    url=await mgr.ensure_started()
    with MockServers() as srv:
        specs=[McpServerSpec(name='direct',slug='direct',transport='http',url=srv.base_url+'/mcp/json'),McpServerSpec(name='bridge',slug='bridge',transport='http',url=url+'/mcp',headers={'Authorization':'Bearer '+ticket},managed_bridge=True)]
        ctx=AgentContext('a','test',mcp_servers=specs,home_dir=os.environ['HOME'])
        cfg=get_agent('codex').mcp_mount(ctx).files['config.toml']
        assert ticket not in cfg
        pathlib.Path('config.toml').write_text(cfg)
        env={k:os.environ[k] for k in ['PATH','HOME','CODEX_HOME']}
        env.update(plan_required_http_env(specs).env_values)
        env.update(HTTP_PROXY='http://127.0.0.1:1',HTTPS_PROXY='http://127.0.0.1:1',NO_PROXY='localhost,127.0.0.1')
        proc=await asyncio.create_subprocess_exec(shutil.which('codex'),'app-server','--listen','stdio://',stdin=-1,stdout=-1,stderr=-3,env=env)
        async def ask(i,m,params):
            msg={'jsonrpc':'2.0','method':m,'params':params}
            if i:msg['id']=i
            proc.stdin.write(json.dumps(msg).encode()+b'\n')
            await proc.stdin.drain()
            if i:
                while line:=await asyncio.wait_for(proc.stdout.readline(),20):
                    v=json.loads(line)
                    if v.get('id')==i:return v
        try:
            await ask(1,'initialize',{'clientInfo':{'name':'probe','version':'1.0.0'}})
            await ask(None,'initialized',{})
            result=await ask(2,'mcpServerStatus/list',{})
            print('tools:',[(i['name'],list(i['tools'])) for i in result['result']['data'] if i['name'] in ['bridge','direct']])
            print('bridge:',seen)
            print('mock upstream calls:',[r[0] for r in raw.calls])
        finally:
            proc.terminate()
            await proc.wait()
            await mgr.shutdown()
asyncio.run(main())
