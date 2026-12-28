import os
if os.environ.get('CODA_REVIEW_TMP') != os.getcwd():
    raise SystemExit('请使用同目录下的 run.py 在隔离目录中运行')
import asyncio
import httpx
from app.agents.builtin.mcp_wire import RawSseSession
import test_mcp_bridge_protocol as t
from verify_mcp_transports import MockServers

async def main():
    with MockServers() as servers:
        async with httpx.AsyncClient(trust_env=False) as cli:
            upstream=RawSseSession(servers.base_url+'/sse',client=cli)
            lease=t._FakeLease('brg_fixture',upstream)
            state=t.protocol.BridgeProtocolState()
            app=t.protocol.create_bridge_app(t._Resolver(lease),state)
            try:
                async with t._client(app) as client:
                    version='2025-03-26'
                    init=await t._initialize(client,lease.ticket,version=version)
                    print('R6 对照组',init.json())
                    headers={**t._auth(lease.ticket),'Mcp-Session-Id':init.headers['Mcp-Session-Id'],'MCP-Protocol-Version':version}
                    for i,(method,params) in enumerate([('notifications/initialized',{}),('tools/list',{}),('tools/call',{'name':'echo','arguments':{'text':'复审'}})]):
                        body={'jsonrpc':'2.0','method':method,'params':params}
                        if i: body['id']=i+1
                        res=await client.post('/mcp',headers=headers,json=body)
                        print(method,res.status_code,*([res.text[:250]] if res.text else []))
                    print('DELETE',(await client.delete('/mcp',headers=headers)).status_code, '剩余会话',len(state.sessions))
            finally:
                await state.close_all()
                await upstream.close()

asyncio.run(asyncio.wait_for(main(),15))
