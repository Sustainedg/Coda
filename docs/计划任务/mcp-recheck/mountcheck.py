import os
if os.environ.get('CODA_REVIEW_TMP') != os.getcwd():
    raise SystemExit('请使用同目录下的 run.py 在隔离目录中运行')
import asyncio,pytest
from pathlib import Path
import test_mcp_routing_special as t
from app.agents.mcp import McpMount,McpServerSpec
from app.runtime import mcp as service
from app.agents import AgentContext
async def main():
    inputs=[]
    class D(t._TransportDefinition):
        def mcp_mount(self,ctx):
            names=[s.slug for s in ctx.mcp_servers]
            inputs.append(names)
            return McpMount(home_name="t",files={"count.txt":str(len(names))}, mounted_names={n:n for n in names if n!='omit'})
    async def get(*a,**kw):return [McpServerSpec(name=k,slug=k,transport='stdio',command='echo') for k in ('keep','omit')]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(service,'mcp_servers_for_agent',get)
        ctx=AgentContext('a','n',home_dir=str(Path.cwd()/'rend'))
        await service.prepare_mcp_home(None,D({'stdio'}),None,None,ctx,include_memory=False)
        print('render inputs',inputs, 'final context', [s.slug for s in ctx.mcp_servers], 'written count',(Path(ctx.home_dir)/'count.txt').read_text())
asyncio.run(main())
