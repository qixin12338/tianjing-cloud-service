"""Independent worker. Database lease protects output ownership after restarts."""
import sys, os, time, tempfile, subprocess, json, logging, threading
from pathlib import Path
from sqlalchemy import select,update,insert
import db as d
from db import jobs, files, engine, one, log, lock, uid
from storage import get_store

storage=get_store()
timeout=int(os.getenv('TJ_JOB_TIMEOUT','1800'))
class Cancelled(Exception):pass

def claim():
    with engine.begin() as c:
        lock(c)
        row=c.execute(select(jobs).where((jobs.c.status=='queued') |
            ((jobs.c.status=='running') & (jobs.c.lease<time.time()))).order_by(jobs.c.created).limit(1)).mappings().first()
        if not row:return
        job=dict(row,ticket=uid(),lease=time.time()+90,status='running')
        c.execute(update(jobs).where(jobs.c.id==row['id']).values(ticket=job['ticket'],lease=job['lease'],status='running'))
        log(c,'worker','开始任务',row['id'])
        return job

def match(job):
    return (jobs.c.id==job['id']) & (jobs.c.ticket==job['ticket']) & (jobs.c.status=='running')

def renew(job,done,stop):
    while not done.wait(2):
        try:
            with engine.begin() as c:
                if c.execute(update(jobs).where(match(job)).values(lease=time.time()+90)).rowcount!=1:
                    stop.set()
                    return
        except Exception:
            logging.exception('lease renewal failed')
            stop.set()
            return

def compute(job,root,stop):
    inputs=[]
    (root/'in').mkdir()
    for key in job['inputs']:
        if stop.is_set():raise Cancelled()
        with engine.connect() as c:
            f=one(c,files,key)
            if not f or f['deleted'] or f['project_id']!=job['project_id'] or not d.valid_name(f['name']):
                raise ValueError('输入文件已不可用')
        storage.fetch(key,root/'in'/f['name'])
        inputs.append(f['name'])
    # Do not pass cloud credentials to the numerical process.
    env={k:v for k,v in os.environ.items() if k.upper() in ('PATH','SYSTEMROOT','SYSTEMDRIVE','WINDIR','LANG','LC_ALL','SSL_CERT_FILE')}
    env.update(TEMP=str(root),TMP=str(root),TMPDIR=str(root),HOME=str(root),USERPROFILE=str(root),
               GDAL_PAM_ENABLED='NO',PROJ_NETWORK='OFF',GDAL_DISABLE_READDIR_ON_OPEN='FALSE',
               GDAL_SKIP='VRT WMS WMTS WCS HTTP',OGR_SKIP='VRT',OMP_NUM_THREADS='1',OPENBLAS_NUM_THREADS='1')
    if job['tool']=='reproject_resample':
        # GDAL uses an in-memory VRT for reprojection. Only admit a physical TIFF.
        with (root/'in'/inputs[0]).open('rb') as stream:
            if stream.read(4) not in (b'II*\0',b'MM\0*',b'II+\0',b'MM\0+'):
                raise ValueError("重投影需要 GeoTIFF 文件")
        env['GDAL_SKIP']='WMS WMTS WCS HTTP'
        env.pop('OGR_SKIP',None)
    start=time.monotonic()
    with (root/'job.json').open('w+b') as spec:
        spec.write(json.dumps(dict(tool=job['tool'],files=inputs,params=job['params'])).encode())
        spec.seek(0)
        with subprocess.Popen([sys.executable,'-B','-X','utf8',str(d.HOME/'registry.py')],cwd=root,
                env=env,stdin=spec,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as child:
            while child.poll() is None:
                if stop.wait(.25) or time.monotonic()-start>timeout:
                    child.kill()
                    child.wait()
                    if stop.is_set():raise Cancelled()
                    raise ValueError('计算超时，请缩小输入范围')
            if child.returncode:
                error=root/'error.txt'
                raise ValueError(error.read_text('utf8') if error.is_file() else '计算进程异常退出')
    return json.loads((root/'manifest.json').read_text('utf8'))

def run(job):
    done=threading.Event()
    stop=threading.Event()
    lease=threading.Thread(target=renew,args=(job,done,stop),daemon=True)
    lease.start()
    pending=[]
    try:
        with tempfile.TemporaryDirectory(dir=d.TEMP) as folder:
            root=Path(folder).resolve()
            names=compute(job,root,stop)
            outputs=[]
            for name in names:
                if not d.valid_name(name):raise ValueError('计算输出名称无效')
                path=root/'out'/name
                if path.is_symlink() or path.resolve().parent!=root/'out':raise ValueError('输出位置错误')
                if stop.is_set():raise Cancelled()
                key=uid()
                pending.append(key)
                storage.put(key,path)
                outputs.append(dict(id=key,owner=job['owner'],project_id=job['project_id'],kind='output',name=name,size=path.stat().st_size))
            with engine.begin() as c:
                lock(c)
                if c.execute(update(jobs).where(match(job)).values(status='succeeded',outputs=pending,ticket=None,lease=None)).rowcount!=1:
                    raise Cancelled()
                c.execute(insert(files),outputs)
                log(c,'worker','任务完成',job['id'])
            pending.clear()
    except Cancelled:pass
    except Exception as exc:
        logging.exception('job failed %s',job['id'])
        message=str(exc)[:260] if isinstance(exc,ValueError) else '处理失败，请检查服务运行日志'
        with engine.begin() as c:
            if c.execute(update(jobs).where(match(job)).values(status='failed',error=message,ticket=None,lease=None)).rowcount:
                log(c,'worker','任务失败',job['id'])
        d.record_error(f"任务 {job['tool']} 失败：{message}")
    finally:
        done.set()
        lease.join(timeout=3)
        for k in pending:
            try:storage.delete(k)
            except Exception:logging.exception('orphan object %s',k)

def _beat(status='idle'):
    try:
        with engine.begin() as c:
            d.set_state(c,'worker_heartbeat',{'time':time.time(),'status':status})
    except Exception:
        pass

def main():
    d.init()
    last_beat=0.0
    while True:
        try:
            now_ts=time.time()
            if now_ts-last_beat>=5.0:
                _beat('idle')
                last_beat=now_ts
            job=claim()
            if job:
                _beat('running')
                last_beat=time.time()
                run(job)
                _beat('idle')
                last_beat=time.time()
            else:
                time.sleep(1.5)
        except Exception as exc:
            logging.exception('worker loop failed')
            d.record_error(f'工作进程异常：{type(exc).__name__}')
            time.sleep(5)
if __name__=='__main__':main()
