"""Same-origin gateway for the existing Tianjing Workspace, only on the local installation."""
import os,sys,threading,secrets,uuid
from pathlib import Path
from fastapi import Request
from fastapi.responses import JSONResponse,StreamingResponse,HTMLResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
import httpx
import db

FRONT=db.HOME/'workspace'
STUDIO=db.HOME.parent/'tianjing'/'studio'
ADMIN_PORT=int(os.getenv('TJ_STUDIO_PORT','4183'))
COUNTY=db.HOME.parent/'tianjing'/'.local-imagery'/'county.geojson'
enabled=not db.PROD and (FRONT/'index.html').is_file() and STUDIO.is_dir()
servers={}
guard=threading.Lock()
_shared_client=None

def _client():
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client=httpx.AsyncClient(
            timeout=960,
            trust_env=False,
            limits=httpx.Limits(max_connections=128,max_keepalive_connections=48),
        )
    return _shared_client

def legacy(path):
    return path.split('/',2)[1:2]==['studio'] or (path.startswith('/api/') and
        path.split('/',3)[2] in ('imports','boundary','monitor','imagery','tdt','regions'))

def endpoint(user):
    if user['role']=='admin':
        return ADMIN_PORT,None
    # Never give a regular account the administrator's local project directory.
    key=str(uuid.UUID(user['id']))
    with guard:
        if key not in servers:
            if str(STUDIO) not in sys.path:sys.path.insert(0,str(STUDIO))
            import server
            directory=db.DATA/'workspaces'/key
            directory.mkdir(parents=True,exist_ok=True)
            if COUNTY.is_file() and not (directory/'county.geojson').exists():
                import shutil
                shutil.copyfile(COUNTY,directory/'county.geojson')
            srv=server.serve(0,directory)
            token=secrets.token_hex(32)
            class Internal(srv.RequestHandlerClass):
                def parse_request(self):
                    if not super().parse_request():return False
                    if self.headers.get('X-Bridge')!=token:
                        self.send_error(403)
                        return False
                    return True
            srv.RequestHandlerClass=Internal
            threading.Thread(target=srv.serve_forever,daemon=True).start()
            servers[key]=(srv,token)
        srv,token=servers[key]
        return srv.server_port,token

def close():
    for srv,_ in servers.values():
        srv.shutdown()
        srv.server_close()
    servers.clear()

async def forward(req:Request,user):
    path=req.url.path
    if not enabled or not legacy(path) or any(k in path for k in ('..','\\','?','#','%','//')):
        return JSONResponse({'error':'工作台接口不可用'},404)
    if path.startswith('/studio/') and req.method=='POST' and req.headers.get('x-studio')!='1':
        return JSONResponse({'error':'缺少工作台请求标识'},403)
    if path in ('/studio/desktop','/api/imports/pick') and user['role']!='admin':
        return JSONResponse({'error':'请使用浏览器文件选择器'},403)
    port,secret=await run_in_threadpool(endpoint,user)
    base='http://127.0.0.1:'+str(port)
    headers={k:v for k,v in req.headers.items() if k in ('content-type','content-length','range','if-none-match') or k.startswith(('x-studio','x-aux-','x-tianjing','x-import-'))}
    headers.update({'origin':base,'sec-fetch-site':'same-origin','accept-encoding':'identity'})
    if secret:headers['x-bridge']=secret
    client=_client()
    try:
        request=client.build_request(req.method,base+path,params=req.query_params.multi_items(),headers=headers,
                                     content=req.stream() if req.method=='POST' else None)
        upstream=await client.send(request,stream=True)
    except ClientDisconnect:
        return JSONResponse({'ok':True},499)
    except httpx.HTTPError:
        return JSONResponse({'error':f'本机工作台连接失败，请检查 {port} 服务'},503)
    async def chunks():
        try:
            async for chunk in upstream.aiter_raw():yield chunk
        finally:
            await upstream.aclose()
    # Let the ASGI server frame the outgoing stream. HTTPX still validates
    # upstream Content-Length, including on partial downloads.
    keep=('content-type','content-disposition','content-range','content-encoding','etag','cache-control')
    response={k:v for k,v in upstream.headers.items() if k in keep or k.startswith('x-')}
    return StreamingResponse(chunks(),status_code=upstream.status_code,headers=response)

async def workspace(user):
    monitor=False
    if user['role']=='admin':
        try:
            async with httpx.AsyncClient(timeout=3,trust_env=False) as c:
                html=(await c.get(f'http://127.0.0.1:{ADMIN_PORT}/')).text
                monitor='name="tj-monitor"' in html
        except httpx.HTTPError:pass
    tags='<meta name="tj-analysis" content="local">'
    tags+=f'<meta name="tj-account" content="{uuid.UUID(user["id"])}">'
    if monitor:tags+='<meta name="tj-monitor" content="local">'
    return HTMLResponse((FRONT/'index.html').read_text('utf8').replace('<head>','<head>'+tags,1))
