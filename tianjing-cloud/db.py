"""Shared relational metadata for the HTTP service and durable workers."""
from datetime import datetime, timezone
from pathlib import Path
import os, uuid
from sqlalchemy import (create_engine, MetaData, Table, Column as C, String, Integer,
                        BigInteger, Float, Boolean, JSON, ForeignKey, select, update, insert, event)

HOME=Path(__file__).resolve().parent
DATA=Path(os.getenv('TJ_DATA_DIR') or HOME/'var').resolve()
DATA.mkdir(parents=True,exist_ok=True)
TEMP=DATA/'scratch'
TEMP.mkdir(exist_ok=True)
PROD=os.getenv('TJ_ENV')=='production'
DSN=os.getenv('TJ_DATABASE_URL') or 'sqlite:///'+(DATA/'cloud.db').as_posix()
if PROD and (not DSN.startswith('postgresql+psycopg://') or os.getenv('TJ_STORAGE')!='s3'):
    raise RuntimeError('生产环境需要配置 PostgreSQL 和 S3，不会回退到本机存储')
engine=create_engine(DSN,pool_pre_ping=True,**({'connect_args':dict(timeout=30,check_same_thread=False)} if DSN.startswith('sqlite') else {}))
if engine.dialect.name=='sqlite':
    @event.listens_for(engine,'connect')
    def sqlite_init(db,record):
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA journal_mode=WAL')

def uid():return str(uuid.uuid4())
def now():return datetime.now(timezone.utc).isoformat()
def pk():return C('id',String(36),primary_key=True,default=uid)
def created():return C('created',String(48),default=now,nullable=False)
def owner():return C('owner',ForeignKey('users.username'),index=True,nullable=False)
meta=MetaData()
users=Table('users',meta,pk(),C('username',String(48),unique=True,nullable=False),C('password',String,nullable=False),
            C('role',String(12),nullable=False),C('active',Boolean,default=True,nullable=False),created())
sessions=Table('sessions',meta,C('digest',String(64),primary_key=True),C('user_id',ForeignKey('users.id'),index=True),
               C('expires',Float,nullable=False))
projects=Table('projects',meta,pk(),C('name',String(120),nullable=False),owner(),created())
files=Table('files',meta,pk(),C('project_id',ForeignKey('projects.id'),index=True,nullable=False),
            C('name',String(200),nullable=False),C('kind',String(12)),C('size',BigInteger,nullable=False),
            C('deleted',Boolean,default=False,nullable=False),owner(),created())
jobs=Table('jobs',meta,pk(),C('project_id',String(36),index=True),C('tool',String(128)),
           C('inputs',JSON),C('outputs',JSON,default=list),C('params',JSON),C('status',String(16),index=True),
           C('error',String,default=''),C('lease',Float),C('ticket',String(36)),owner(),created())
logs=Table('logs',meta,pk(),C('actor',String(48)),C('action',String(100)),C('target',String(400)),created())
system_state=Table('system_state',meta,C('key',String(64),primary_key=True),C('value',JSON,nullable=False),C('updated',Float,nullable=False))
error_logs=Table('error_logs',meta,pk(),C('time',Float,index=True,nullable=False),C('message',String(600),nullable=False))
mutex=Table('mutex',meta,C('id',Integer,primary_key=True))
def init():
    with engine.begin() as c:
        if engine.dialect.name=='postgresql':c.exec_driver_sql('SELECT pg_advisory_xact_lock(517093)')
        meta.create_all(c)
        c.exec_driver_sql('INSERT INTO mutex (id) VALUES (1) ON CONFLICT (id) DO NOTHING')

def lock(c):
    # Serialize ownership, queue and recycle-bin transitions across processes.
    c.execute(update(mutex).where(mutex.c.id==1).values(id=1))

def log(c,actor,action,target):
    c.execute(insert(logs).values(actor=actor,action=action,target=str(target)[:400]))

def one(c,t,key):
    return c.execute(select(t).where(t.c.id==key)).mappings().first()

def get_state(c,key,default=None):
    row=c.execute(select(system_state.c.value).where(system_state.c.key==key)).scalar()
    return row if row is not None else default

def set_state(c,key,value):
    import time as _t
    now_ts=_t.time()
    exists=c.execute(select(system_state.c.key).where(system_state.c.key==key)).first()
    if exists:
        c.execute(update(system_state).where(system_state.c.key==key).values(value=value,updated=now_ts))
    else:
        c.execute(insert(system_state).values(key=key,value=value,updated=now_ts))

def maintenance_state(c):
    raw=get_state(c,'maintenance') or {}
    return {
        'enabled': bool(raw.get('enabled',False)),
        'message': str(raw.get('message') or ''),
        'busy': str(raw.get('busy') or ''),
        'busy_at': float(raw.get('busy_at') or 0.0),
    }

def superadmin_id(c):
    row=c.execute(
        select(users.c.id).where(users.c.role=='admin').order_by(users.c.created.asc(),users.c.id.asc()).limit(1)
    ).first()
    return row[0] if row else None

def record_error(message):
    import time as _t
    from sqlalchemy import delete as _del
    text=str(message or '').strip()[:580]
    if not text:return
    try:
        with engine.begin() as c:
            c.execute(insert(error_logs).values(id=uid(),time=_t.time(),message=text))
            old_ids=c.execute(select(error_logs.c.id).order_by(error_logs.c.time.desc()).offset(100)).scalars().all()
            if old_ids:
                c.execute(_del(error_logs).where(error_logs.c.id.in_(old_ids)))
    except Exception:
        pass

def recent_errors(c,limit=50):
    rows=c.execute(select(error_logs.c.time,error_logs.c.message).order_by(error_logs.c.time.desc()).limit(limit)).mappings().all()
    return [{'time':int(r['time']),'message':r['message']} for r in rows]

def valid_name(name):
    import re
    return (isinstance(name,str) and 0<len(name)<=180 and len(name.encode('utf8'))<=240
            and not name.startswith('.') and name==name.strip(' .')
            and not re.search(r'[<>:"/\\|?*\x00-\x1f]',name)
            and not re.match(r'(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)',name))
