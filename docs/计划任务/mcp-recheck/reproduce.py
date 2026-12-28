import os
if os.environ.get('CODA_REVIEW_TMP') != os.getcwd():
    raise SystemExit('请使用同目录下的 run.py 在隔离目录中运行')
from pathlib import Path
import asyncio,pytest
from app.runtime import mcp_execution,agent_memory
from app import knowledge_base
import test_mcp_routing_special as mem
import test_mcp_bridge_protocol as t
async def main():
    with pytest.MonkeyPatch.context() as mp:
        d=mem._TransportDefinition({'http'})
        prof=mem._memory_profile()
        async def ensure(_):return 'agent-shared'
        async def down():return None
        mp.setattr(agent_memory,'ensure_project',ensure)
        mp.setattr(agent_memory.memory_http,'shared_url',down)
        turn=mcp_execution.memory_turn_from_selections(prof,[],definition=d)
        notice=knowledge_base.turn_notice(prof,turn)
        ctx,w=await mem._prepare_with_memory(d,prof,Path.cwd()/'memory',mp)
        print('instructs bm_search:', 'bm_search' in (notice or ''),'mounted:',len(ctx.mcp_servers),'warnings',w)
    state=t.protocol.BridgeProtocolState()
    raw=t._FakeRaw()
    lease=t._FakeLease('brg_local_demo',raw)
    started=asyncio.Event()
    finish=asyncio.Event()
    async def connect(timeout):
        started.set()
        await finish.wait()
    raw.connect=connect
    app=t.protocol.create_bridge_app(t._Resolver(lease),state)
    async with t._client(app) as client:
        init=asyncio.create_task(t._initialize(client,lease.ticket))
        await started.wait()
        lease.valid=False
        await state.close_lease(lease.lease_id)
        finish.set()
        r=await init
        print('after release during init',r.status_code,'left sessions:',len(state.sessions),'closed:',raw.closed)
        await state.close_all()
asyncio.run(main())
