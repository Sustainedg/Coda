import os
if os.environ.get('CODA_REVIEW_TMP') != os.getcwd():
    raise SystemExit('请使用同目录下的 run.py 在隔离目录中运行')
import asyncio
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
import test_mcp_routing_special as t
from app.agents.builtin.mcp_wire import RawSseSession
from app.agents import AgentContext, get_agent
from app.agents.mcp import McpMount, McpServerSpec
from app.runtime import mcp as service, mcp_execution as ex
from app.models import McpServer

async def mount_none():
    class Def(t._TransportDefinition):
        def mcp_mount(self,ctx):
            if len(ctx.mcp_servers)==2:
                return McpMount(home_name='h',files={'mcp.json':'keep'}, mounted_names={'keep':'keep'})
            return None
    async def get(*a,**kw):
        return [McpServerSpec(name=k,slug=k,transport='stdio',command='echo') for k in ('keep','omit')]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service,'mcp_servers_for_agent',get)
        home=Path.cwd()/'old'
        home.mkdir(exist_ok=True)
        (home/'mcp.json').write_text('old')
        ctx=AgentContext('a','n',home_dir=str(home))
        try:
            warnings=await service.prepare_mcp_home(None,Def({'stdio'}),None,None,ctx,include_memory=False)
        except service.McpError:
            print('R3b 已阻止启动')
            return
        print('R3b 上下文', [s.slug for s in ctx.mcp_servers], '磁盘', (home/'mcp.json').read_text() if (home/'mcp.json').exists() else '已删除', warnings)

async def slow_headers():
    accepted=asyncio.Event()
    async def slow(reader,writer):
        await reader.readuntil(b'\r\n\r\n')
        accepted.set()
        await reader.read()
        writer.close()
        await writer.wait_closed()
    async with await asyncio.start_server(slow,'127.0.0.1',0) as s, httpx.AsyncClient(trust_env=False) as c:
        raw=RawSseSession('http://127.0.0.1:%d/sse'%s.sockets[0].getsockname()[1],client=c)
        task=asyncio.create_task(raw.connect(.1))
        await asyncio.wait_for(accepted.wait(),1)
        await asyncio.sleep(.55)
        print('R8 建连超时设为 0.1 秒，已收 GET 并等 0.55 秒，任务是否结束',task.done())
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        await raw.close()

async def disabled():
    profile=t._memory_profile()
    profile.owner_id='u1'
    scope=ex.build_scope(owner_id=profile.owner_id,profile_id=profile.id,scenario=ex.McpScenario.CHAT)
    server=McpServer(id='s1',owner_id='u1',name='共享',slug='off',source_kind='manual',transport='http',auth_mode='shared',enabled=False,available=True)
    results=iter([[SimpleNamespace(mcp_server_id='s1',identity_id=None)], [server]])
    async def execute(*args):
        vals=next(results)
        return SimpleNamespace(scalars=lambda:SimpleNamespace(all=lambda:vals))
    got=await ex.resolve_bindings(SimpleNamespace(execute=execute),scope,profile)
    kept,warnings,_=ex._route_selections(get_agent('openai-harness'),got)
    print('补充检查 停用共享项经过 resolve_bindings 后的选择数',len(got),'保留数',len(kept),'告警',warnings)

async def main():
    await slow_headers()
    await mount_none()
    await disabled()

asyncio.run(main())
