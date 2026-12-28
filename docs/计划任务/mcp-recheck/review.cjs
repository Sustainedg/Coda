const fs=require('node:fs'),path=require('node:path');
const src=path.resolve('frontend/src'), req=require('node:module').createRequire(path.resolve('frontend/package.json'))
const dom=new (require('jsdom').JSDOM)('<body><main></main></body>',{url:'http://localhost/'})
global.window=dom.window;global.document=window.document;global.IS_REACT_ACT_ENVIRONMENT=true;
const React=req('react'), {act}=React, {createRoot}=req('react-dom/client'), es=req('esbuild');
const root=createRoot(document.querySelector('main'))
class ApiError extends Error {status=409}
const profile=(ids,r=1)=>({id:'p1',type_id:'codex',mcp_revision:r,mcp_ids:ids,mcp_servers:ids.map(id=>({id,name:id}))})
const requests=[],pairs=[]
const servers=['A','B','C'].map(id=>({id,name:id,slug:id,available:true,enabled:true,auth_mode:'none',transport:id==='B'?'sse':'http'}))
const api={listMcpServers:async()=>servers,agentTypes:async()=>['codex','claude-code','off'].map(id=>({id,name:id,capabilities:{mcp:id!=='off'}})),
previewMcpRoutes:async ps=>ps.map(p=>{pairs.push(p);return {...p,...(p.type_id==='off'||p.type_id==='codex'&&p.mcp_server_id==='B'?{route:'blocked',reason_code:'no_mcp',can_add:false}:{route:'direct',reason_code:'native_supported',can_add:true})}}),
getAgent:async()=>profile(['A','C'],2),
setAgentMcpBindings:async(...a)=>{requests.push(a);throw new ApiError('conflict')}}
function compile(file) {
const code=es.transformSync(fs.readFileSync(path.join(src,file),'utf8'),{format:'cjs',loader:'tsx',jsx:'automatic'}).code
const target={exports:{}}
Function('module','exports','require',code)(target,target.exports,name=>({'./api':{api,ApiError},'./auth':{getAccessToken:()=>null},'./mcp':helpers,'../lib/mcp':helpers,'../lib/mcpBindings':binding,'./Icons':{McpIcon:()=>null,CloseIcon:()=>null},'./McpPicker':picker}[name]||req(name)))
return target.exports
}
var helpers=compile('lib/mcp.ts'),binding=compile('lib/mcpBindings.ts'),picker=compile('components/McpPicker.tsx'),editor=compile('components/McpBindingEditor.tsx')
let hook
function panel(file){
let part=fs.readFileSync(path.join(src,file),'utf8').split('function AgentMcpPanel(')[1].split(/\n}\n/)[0]
const code=es.transformSync('function AgentMcpPanel('+part+'\n}',{loader:'tsx',jsx:'transform',treeShaking:false}).code
return Function('React','useAgentMcpAssignment','McpBindingPills','McpRoutePreviewNotice','AgentSettingsSection','McpIcon',code+';return AgentMcpPanel')(React,(...args)=>hook=binding.useAgentMcpAssignment(...args),editor.McpBindingPills,picker.McpRoutePreviewNotice,({children})=>children,()=>null)
}
const render=async(file,target)=>{requests.length=0;pairs.length=0; const P=panel(file);await act(async()=>root.render(React.createElement(P,{agent:profile(['A']),draftTypeId:target,onSaved:async()=>{}})))}
const save=()=>[...document.querySelectorAll('button')].find(b=>b.textContent.includes('保存 MCP'))
async function main(){
for(const file of ['pages/AgentEditPage.tsx','mobile/pages/MobileAgentEditPage.tsx']){
await render(file,'off')
const before=!!save()
await act(async()=>document.querySelector('button[aria-label^="移除 MCP"]').click())
console.log('R1',file,{before,after:!!save(),len:hook.draft.length,canSave:hook.canSave})
}
await render('pages/AgentEditPage.tsx','claude-code')
await act(async()=>hook.setDraft(binding.setBinding(hook.draft,'B',null)))
console.log('R2',pairs.at(-1).type_id,hook.targetTypeId,hook.canSave)
await act(async()=>save().click())
console.log('R2 request',JSON.stringify(requests[0]))
await render('pages/AgentEditPage.tsx','codex')
await act(async()=>hook.setDraft([]))
await act(async()=>save().click())
console.log('R5 409',hook.baseline,hook.draft,hook.canSave)
await act(async()=>save().click())
console.log('R5 requests',JSON.stringify(requests))
await act(async()=>root.unmount())
}
main().catch(e=>{console.error(e);process.exitCode=1})
