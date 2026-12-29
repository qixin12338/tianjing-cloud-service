"""Tianjing Cloud: same-origin API and local assets."""
import hashlib, hmac, os, secrets, time, re, json, tempfile, threading, logging
from pathlib import Path
from contextlib import asynccontextmanager
from collections import defaultdict,deque
from fastapi import FastAPI, Request, HTTPException, Depends, UploadFile, Form
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.background import BackgroundTask
from sqlalchemy import select, update, delete, insert, func
from sqlalchemy.exc import IntegrityError
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
import db as d
from db import users, sessions, projects, files, jobs, logs, engine, uid, one, log, lock
from storage import get_store
from registry import catalog
import bridge
import maintenance
from fastapi.responses import RedirectResponse

store=get_store()
ph=PasswordHasher()
limit=int(os.getenv('TJ_MAX_FILE_MB','1024'))*1024**2
origin=os.getenv('TJ_ORIGIN','').rstrip('/')
cookie='tjcloud'
attempts=defaultdict(deque)
throttle=threading.Lock()
def check(condition,msg='操作不允许',status=400):
    if not condition:raise HTTPException(status,msg)

@asynccontextmanager
async def lifespan(_):
    if d.PROD and (not origin.startswith('https://') or len(os.getenv('TJ_SETUP_TOKEN',''))<24):
        raise RuntimeError('需要 HTTPS 站点地址和独立初始化令牌')
    d.init()
    maintenance.clear_stale_busy()
    yield
    bridge.close()

app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)

@app.middleware('http')
async def boundary(req:Request,next_call):
    host=req.headers.get('host','')
    expected=origin or 'http://'+host
    invalid=(not origin and not re.fullmatch(r'(127\.0\.0\.1|localhost)(:\d+)?',host))
    if origin and host!=origin.split('://')[-1]:invalid=True
    if req.method not in ('HEAD','GET'):
        invalid |= req.headers.get('origin')!=expected or (not bridge.legacy(req.url.path) and req.headers.get('x-tj')!='1')
    if invalid:return JSONResponse({'detail':'仅允许本站操作'},403)
    if req.method in ('POST','PATCH','PUT'):
        length=req.headers.get('content-length','')
        cap=limit+1048576 if req.url.path=='/api/files' or bridge.legacy(req.url.path) else 65536
        if not length.isdigit() or int(length)>cap:return JSONResponse({'detail':'请求体长度无效或过大'},413)
    if req.method not in ('HEAD','GET') and req.url.path not in ('/api/login','/api/logout','/api/setup') and not req.url.path.startswith('/api/admin/maintenance'):
        try:
            with engine.connect() as _c:
                if d.maintenance_state(_c)['busy']:
                    return JSONResponse({'detail':'系统正在执行备份或离线切换准备，暂不允许写入操作'},503)
        except Exception:
            pass
    response=await next_call(req)
    sec_headers={'X-Content-Type-Options':'nosniff',
        'Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"}
    if not (req.url.path.startswith('/api/tdt/') and response.status_code==200 and 'max-age=' in response.headers.get('cache-control','')):
        sec_headers['Cache-Control']='no-store'
    response.headers.update(sec_headers)
    if req.url.path=='/workspace' and bridge.enabled:
        response.headers['Referrer-Policy']='strict-origin-when-cross-origin'
        response.headers['Content-Security-Policy']="default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data: https://*.tianditu.gov.cn; worker-src 'self' blob:; connect-src 'self' blob: data: https://*.tianditu.gov.cn; object-src 'none'; frame-ancestors 'none'"
    return response

@app.exception_handler(RequestValidationError)
async def invalid(req,exc):return JSONResponse({'detail':'请求格式不正确，请检查字段'},422)
@app.exception_handler(IntegrityError)
async def conflict(req,exc):return JSONResponse({'detail':'名称已存在或记录正在使用'},409)

def digest(req):
    return hashlib.sha256(req.cookies.get(cookie,'').encode()).hexdigest()

def public(u,super_id=None):
    data={k:v for k,v in u.items() if k!='password'}
    data['superadmin']=bool(u.get('role')=='admin' and super_id is not None and u.get('id')==super_id)
    return data
def current(req:Request):
    with engine.connect() as c:
        u=c.execute(select(users).join(sessions).where(sessions.c.digest==digest(req),sessions.c.expires>time.time(),users.c.active.is_(True))).mappings().first()
        if u:return public(u,d.superadmin_id(c))
def auth(req:Request):
    u=current(req)
    check(u,'请先登录',401)
    return u
def admin(u=Depends(auth)):
    check(u['role']=='admin','需要管理员权限',403)
    return u
def superadmin(u=Depends(admin)):
    check(u.get('superadmin'),'仅首位超级管理员可执行系统维护操作',403)
    return u

app.include_router(maintenance.make_router(superadmin,store.mode))

def login_response(c,u):
    token=secrets.token_urlsafe(36)
    c.execute(delete(sessions).where(sessions.c.expires<=time.time()))
    c.execute(insert(sessions).values(digest=hashlib.sha256(token.encode()).hexdigest(),user_id=u['id'],expires=time.time()+43200))
    response=JSONResponse(public(u,d.superadmin_id(c)))
    response.set_cookie(cookie,token,httponly=True,secure=origin.startswith('https://'),samesite='strict',max_age=43200)
    return response

def password(body):
    v=body.get('password')
    check(isinstance(v,str) and 12<=len(v)<=256,'密码应为 12 至 256 个字符')
    return ph.hash(v)

def add_user(c,body,role):
    name=body.get('username')
    check(isinstance(name,str) and re.fullmatch(r'[a-zA-Z0-9_\u4e00-\u9fff]{3,32}',name),'用户名需为 3 至 32 位中英文、数字或下划线')
    check(role in ('admin','user'),'角色无效')
    key=uid()
    c.execute(insert(users).values(id=key,username=name,password=password(body),role=role))
    return one(c,users,key)

@app.get('/api/health')
def health():
    return dict(ok=True,storage=store.mode,database=engine.dialect.name)

@app.get('/api/session')
def session(req:Request):
    with engine.connect() as c:
        u=current(req)
        payload=dict(user=u,workspace=bridge.enabled,setup=c.execute(select(users.c.id).limit(1)).first() is None)
        if u:
            ms=d.maintenance_state(c)
            payload['maintenance']={'enabled':ms['enabled'],'message':ms['message']}
        return payload

@app.post('/api/setup')
def setup(body:dict):
    secret=os.getenv('TJ_SETUP_TOKEN','')
    with engine.begin() as c:
        lock(c)
        check(not c.execute(select(users.c.id).limit(1)).first(),'管理员已初始化',409)
        check(not secret or hmac.compare_digest(secret.encode(),str(body.get('setup_token','')).encode()),'初始化令牌错误',403)
        u=add_user(c,body,'admin')
        log(c,u['username'],'初始化管理员',u['username'])
        return login_response(c,u)

@app.post('/api/login')
def login(body:dict,req:Request):
    ip=req.client.host
    with throttle:
        q=attempts[ip]
        while q and q[0]<time.time()-60:q.popleft()
        check(len(q)<12,'登录过于频繁，请稍后再试',429)
        q.append(time.time())
    with engine.begin() as c:
        u=c.execute(select(users).where(users.c.username==str(body.get('username','')))).mappings().first()
        try:valid=u and u['active'] and ph.verify(u['password'],str(body.get('password',''))[:257])
        except VerificationError:valid=False
        check(valid,'账号或密码错误，或账号已停用',401)
        log(c,u['username'],'登录',u['username'])
        return login_response(c,u)

@app.post('/api/logout')
def logout(req:Request):
    with engine.begin() as c:c.execute(delete(sessions).where(sessions.c.digest==digest(req)))
    r=JSONResponse({'ok':True})
    r.delete_cookie(cookie)
    return r

@app.get('/api/admin/users')
def user_list(u=Depends(admin)):
    with engine.connect() as c:
        sid=d.superadmin_id(c)
        return [public(r,sid) for r in c.execute(select(users).order_by(users.c.created.desc())).mappings()]
@app.post('/api/admin/users')
def create_user(body:dict,u=Depends(admin)):
    with engine.begin() as c:
        new=add_user(c,body,body.get('role','user'))
        log(c,u['username'],'创建账号',new['username'])
        return public(new,d.superadmin_id(c))

@app.patch('/api/admin/users/{key}')
def change_user(key:str,body:dict,u=Depends(admin)):
    with engine.begin() as c:
        lock(c)
        row=one(c,users,key)
        check(row,'用户不存在',404)
        sid=d.superadmin_id(c)
        if key==sid and u['id']!=sid:
            raise HTTPException(403,'仅首位超级管理员可停用或重置该账号')
        if 'active' in body:
            check(type(body['active'])==bool and key!=u['id'],'不可更改自己的启用状态')
            change=dict(active=body['active'])
            action='启用账号' if body['active'] else '停用账号'
        elif 'role' in body:
            new_role=body['role']
            check(new_role in ('admin','user'),'角色无效')
            check(key!=u['id'],'不可更改自己的角色')
            check(key!=sid,'不可更改首位超级管理员的角色',403)
            change=dict(role=new_role)
            action='设为管理员' if new_role=='admin' else '设为普通用户'
        else:
            change=dict(password=password(body))
            action='修改密码'
        c.execute(update(users).where(users.c.id==key).values(**change))
        c.execute(delete(sessions).where(sessions.c.user_id==key))
        log(c,u['username'],action,row['username'])
        return public(one(c,users,key),sid)

@app.delete('/api/admin/users/{key}')
def delete_user(key:str,u=Depends(admin)):
    with engine.begin() as c:
        lock(c)
        row=one(c,users,key)
        check(row,'用户不存在',404)
        sid=d.superadmin_id(c)
        check(key!=u['id'],'不可删除当前登录账号')
        check(key!=sid,'不可删除首位超级管理员',403)
        uname=row['username']
        c.execute(delete(sessions).where(sessions.c.user_id==key))
        c.execute(update(projects).where(projects.c.owner==uname).values(owner=u['username']))
        c.execute(update(files).where(files.c.owner==uname).values(owner=u['username']))
        c.execute(update(jobs).where(jobs.c.owner==uname).values(owner=u['username']))
        c.execute(delete(users).where(users.c.id==key))
        log(c,u['username'],'删除账号',uname)
        return {'ok':True,'deleted':uname}

@app.get('/api/admin/logs')
def audit(u=Depends(admin)):
    with engine.connect() as c:return c.execute(select(logs).order_by(logs.c.created.desc()).limit(1000)).mappings().all()

def owned(c,t,key,u):
    obj=one(c,t,key)
    check(obj and (u['role']=='admin' or obj['owner']==u['username']),'记录不存在或无权访问',404)
    return obj

def listing(t,u):
    stmt=select(t).order_by(t.c.created.desc())
    if u['role']!='admin':stmt=stmt.where(t.c.owner==u['username'])
    with engine.connect() as c:
        return [{k:v for k,v in r.items() if k not in ('lease','ticket')} for r in c.execute(stmt).mappings()]

@app.get('/api/projects')
def project_list(u=Depends(auth)):return listing(projects,u)
@app.get('/api/files')
def file_list(u=Depends(auth)):return listing(files,u)
@app.get('/api/jobs')
def job_list(u=Depends(auth)):return listing(jobs,u)
@app.get('/api/tools')
def tools(u=Depends(auth)):return list(catalog().values())

@app.post('/api/projects')
def create_project(body:dict,u=Depends(auth)):
    name=body.get('name')
    check(isinstance(name,str) and 0<len(name.strip())<=100,'请填写项目名称，最多 100 字')
    key=uid()
    with engine.begin() as c:
        c.execute(insert(projects).values(id=key,name=name.strip(),owner=u['username']))
        log(c,u['username'],'新建项目',name)
        return dict(one(c,projects,key))

@app.delete('/api/projects/{key}')
def remove_project(key:str,u=Depends(auth)):
    with engine.begin() as c:
        lock(c)
        row=owned(c,projects,key,u)
        check(not c.execute(select(files.c.id).where(files.c.project_id==key).limit(1)).first(),'请先清空项目文件及回收站',409)
        c.execute(delete(projects).where(projects.c.id==key))
        log(c,u['username'],'删除空项目',row['name'])
    return {'ok':True}

@app.post('/api/files')
def upload(project_id:str=Form(...),file:UploadFile=...,u=Depends(auth)):
    name=file.filename
    check(d.valid_name(name),'文件名无效')
    with engine.connect() as c:owned(c,projects,project_id,u)
    key=uid()
    with tempfile.TemporaryDirectory(dir=d.TEMP) as tmp:
        src=Path(tmp)/'upload'
        size=0
        with src.open('xb') as f:
            while part:=file.file.read(1024**2):
                size+=len(part)
                check(size<=limit,'文件过大',413)
                f.write(part)
        check(size,'文件为空')
        store.put(key,src)
        try:
            with engine.begin() as c:
                lock(c)
                p=owned(c,projects,project_id,u)
                c.execute(insert(files).values(id=key,name=name,project_id=project_id,owner=p['owner'],kind='input',size=size))
                log(c,u['username'],'上传文件',name+' '+key)
                return dict(one(c,files,key))
        except Exception:
            store.delete(key)
            raise

@app.get('/api/files/{key}/download')
def download(key:str,u=Depends(auth)):
    with engine.connect() as c:
        row=owned(c,files,key,u)
        check(not row['deleted'],'请先恢复该文件',409)
    tmp=tempfile.TemporaryDirectory(dir=d.TEMP)
    dest=Path(tmp.name)/'download'
    try:
        store.fetch(key,dest)
        with engine.begin() as c:log(c,u['username'],'下载文件',row['name']+' '+key)
        return FileResponse(dest,filename=row['name'],media_type='application/octet-stream',background=BackgroundTask(tmp.cleanup))
    except Exception:
        tmp.cleanup()
        raise

def idle(c,key):
    pending=c.execute(select(jobs.c.inputs).where(jobs.c.status.in_(['queued','running']))).scalars()
    check(not any(key in inputs for inputs in pending),'文件正在用于计算任务，请先取消或等待完成',409)

@app.post('/api/files/{key}/{action}')
def recycle(key:str,action:str,u=Depends(auth)):
    check(action in ('trash','restore'),'操作无效')
    with engine.begin() as c:
        lock(c)
        row=owned(c,files,key,u)
        if action=='trash':idle(c,key)
        c.execute(update(files).where(files.c.id==key).values(deleted=action=='trash'))
        log(c,u['username'],'移入回收站' if action=='trash' else '恢复文件',row['name']+' '+key)
    return {'ok':True}

@app.delete('/api/files/{key}')
def purge(key:str,u=Depends(admin)):
    with engine.begin() as c:
        lock(c)
        row=owned(c,files,key,u)
        check(row['deleted'],'仅可彻底删除回收站内的文件',409)
        idle(c,key)
        store.delete(key)
        c.execute(delete(files).where(files.c.id==key))
        log(c,u['username'],'彻底删除',row['name']+' '+key)
    return {'ok':True}

def enqueue(c,body,u):
    maintenance.check_jobs_allowed(c)
    project=owned(c,projects,str(body.get('project_id','')),u)
    tool=body.get('tool')
    spec=catalog().get(str(tool))
    check(spec,'未启用此工具')
    inputs=body.get('inputs',[])
    params=body.get('params',{})
    check(isinstance(params,dict) and len(params)<=128,'参数应为 JSON 对象')
    try:json.dumps(params,allow_nan=False)
    except ValueError:raise HTTPException(400,'参数含非有限数值')
    check(isinstance(inputs,list) and spec['min_files']<=len(inputs)<=spec['max_files'],'输入文件数量不符')
    seen=set()
    for key in inputs:
        check(isinstance(key,str),'无效文件编号')
        f=owned(c,files,key,u)
        check(not f['deleted'] and f['project_id']==project['id'],'请选择本项目有效文件')
        check(f['name'].casefold() not in seen,'同一任务内文件名不能重复')
        seen.add(f['name'].casefold())
    key=uid()
    c.execute(insert(jobs).values(id=key,project_id=project['id'],tool=tool,owner=project['owner'],inputs=inputs,params=params,status='queued'))
    log(c,u['username'],'提交计算 '+tool,key)
    return dict(one(c,jobs,key))

@app.post('/api/jobs')
def submit(body:dict,u=Depends(auth)):
    with engine.begin() as c:
        lock(c)
        return enqueue(c,body,u)

@app.post('/api/jobs/{key}/{action}')
def manage(key:str,action:str,u=Depends(auth)):
    with engine.begin() as c:
        lock(c)
        row=owned(c,jobs,key,u)
        if action=='retry':
            check(row['status'] not in ('queued','running'),'任务还未结束',409)
            return enqueue(c,row,u)
        check(action=='cancel' and row['status'] in ('queued','running'),'无法取消此任务',409)
        c.execute(update(jobs).where(jobs.c.id==key).values(status='cancelled',ticket=None,lease=None))
        log(c,u['username'],'取消计算',key)
        return {'ok':True}

@app.api_route('/{route:path}',methods=['GET','POST'])
async def frontend(req:Request,route:str=''):
    if bridge.legacy(req.url.path):
        if req.method!='GET' and req.url.path=='/studio/raster':
            with engine.connect() as c:
                maintenance.check_jobs_allowed(c)
        return await bridge.forward(req,auth(req))
    if req.method!='GET':raise HTTPException(404,'接口不存在')
    if route.startswith('api/'):raise HTTPException(404,'接口不存在')
    if bridge.enabled:
        if not route:return RedirectResponse('/workspace')
        if route=='workspace':
            u=current(req)
            if not u:return RedirectResponse('/login?next=workspace')
            return await bridge.workspace(u)
        if route.startswith('assets/') or route in ('base.jpg','cover.jpg'):
            asset=(bridge.FRONT/route).resolve()
            if not asset.is_relative_to(bridge.FRONT) or not asset.is_file():raise HTTPException(404)
            return FileResponse(asset)
    filename=route.removeprefix('web/')
    return FileResponse(d.HOME/'web'/(filename if filename in ('app.js','style.css') else 'index.html'))

