"""Local-only optional studio. All generated data lives below this directory."""
import sys
sys.dont_write_bytecode = True
from pathlib import Path
import os, json, shutil, tempfile, subprocess, uuid, base64, io, threading
from http.server import ThreadingHTTPServer
HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
sys.path.insert(0,str(ROOT/'tools'))
import imagery_server as app
from import_api import create_import_store,_check_local_origin_and_host
from import_layers import _pick_raster_path
from intake_table import _check_zip_safety
from contextlib import contextmanager
import numpy as np
import rasterio as rio
from PIL import Image
from rasterio.windows import Window
from openpyxl import load_workbook
from functools import lru_cache
from urllib.parse import unquote
import time
import re
import html
import publish_tasks
from result_store import ResultStore
IDL=Path(os.environ.get('TJ_ENVI_HOME') or r'D:\Harris\ENVI56')/'IDL88'
EXE=IDL/'bin/bin.x86_64/idlrt.exe'
SAV=IDL/'lib/hook/envi_rt.sav'
jobs=threading.BoundedSemaphore(2)
engine_slot=threading.Lock()

@lru_cache(maxsize=1)
def report_handlers():
    import report_tasks, vector_tasks, series_tasks, workflow_tasks, terrain_tasks, special_tasks
    import fusion_tasks, radar_tasks, push_tasks, weather_tasks, local_tasks, publish_tasks
    handlers={}
    for module in (report_tasks, vector_tasks, series_tasks, workflow_tasks, terrain_tasks, special_tasks, fusion_tasks, radar_tasks, push_tasks, weather_tasks, local_tasks, publish_tasks):
        for item in module.catalog():
            if item['enabled']:
                handlers[item['name']]=(module.execute,item)
    return handlers

def inventory_status():
    inventory=json.loads((HERE/'inventory.json').read_text('utf-8-sig'))
    tasks={t['name']:t for t in tools()['tasks']}
    results={}
    for prefix in ('raster','vector','series','workflow','report','terrain','special','sensor','ui','builtin','fusion','weather','radar','push','local','publish'):
        file=HERE/(prefix+'_live.json')
        if file.is_file():
            try:
                results.update(json.loads(file.read_text('utf-8-sig')))
            except json.JSONDecodeError:
                time.sleep(.1)
                results.update(json.loads(file.read_text('utf-8-sig')))
    scenes=[results.get('OpenChinaRaster_'+year,{}) for year in ('2016','2024')]
    if all(r.get('status')=='passed' for r in scenes):
        results['OpenChinaRaster']=dict(status='passed',detail='2016 GF-1 主影像自动识别与 2024 GF-1 XML 均读取成功，均为四波段',seconds=round(sum(r['seconds'] for r in scenes),2))
    batch='RandomForestClassifyRasterBatch'
    if results.get(batch,{}).get('status')=='blocked' and results.get(batch+'_substitute',{}).get('status')=='passed':
        results[batch]['status']='alternative'
        results[batch]['detail']+=' 工作台改用原版单景任务逐景处理，两景实测通过。'
    for action in inventory['actions']:
        for key in ('label','en','path'):
            action[key]=re.sub(r'&(?=\w)','',html.unescape(action.get(key) or ''))
        leaf=action['id'].rsplit('/',1)[-1]
        if not action.get('task_name') and leaf in tasks:
            action.update(task_name=leaf,note=tasks[leaf].get('description',''))
        task=tasks.get(action.get('task_name'))
        if task:
            action.update(enabled=task['enabled'],mode=task['mode'])
            if task['name'] in publish_tasks.NAMES:
                action.update(label=task['display'],en=task['en'],note=task['description'],path='田镜 / 成果发布')
            if not task['enabled']:action['note']='需在原版 ENVI 中操作'
        elif results.get(action['id'],{}).get('status')=='passed':
            action.update(enabled=True,mode='ui')
    inventory['results']=results
    enabled=sum(bool(a.get('enabled')) for a in inventory['actions'])
    linked=sum(bool(a.get('task_name')) for a in inventory['actions'])
    inventory['summary'].update(linked=linked,unlinked=len(inventory['actions'])-linked)
    inventory['summary'].update(enabled=enabled,desktop=len(inventory['actions'])-enabled)
    return inventory

@lru_cache(maxsize=1)
def tools():
    import catalog, engine
    result = catalog.build_catalog()
    supported = {t['name']: t for t in engine.catalog() if t['enabled']}
    index = {t['name']: t for t in result['tasks']}
    for name, task in index.items():
        if task['mode'] == 'builtin':
            continue
        if name in report_handlers():
            _, definition=report_handlers()[name]
            if name in publish_tasks.NAMES:
                task.update(display=definition['display'],en='Tianjing · '+definition['display'],
                            category='田镜成果发布',folder_path=['田镜成果发布'])
            fields=[]
            spec=engine._SPECS.get(name,{})
            hidden={p['name'] for p in spec.get('params',[]) if p['hidden']}
            for field in definition['schema']:
                if field['name'] in hidden: continue
                p=dict(field)
                p['type']={'int':'integer','float':'number','bool':'boolean','string':'text'}.get(p['type'],p['type'])
                if p.get('choices') and not p.get('options'):
                    p['options']=[str(v) for v in p['choices']]
                fields.append(p)
            if 'PointCloud' in name and not any(p['type']=='vector_file' for p in fields):
                fields.insert(0,dict(name='vector_file',type='vector_file',label='输入点云 LAS / LAZ',required=True))
            task.update(enabled=True, mode='envi_report', schema=fields, params={},
                        description=definition.get('description') or task['description'],
                        needs_secondary_raster=any(p['type']=='secondary_raster' for p in fields),
                        needs_vector=any(p['type']=='vector_file' for p in fields))
            continue
        if name not in supported:
            task.update(enabled=False, mode='desktop', schema=[], params={})
            continue
        allowed = supported[name]
        schema = allowed['schema']
        if name=='SubsetRaster':
            for p in schema:
                if p['name']=='SUB_RECT':
                    p['type']='subrect'
        if allowed.get('multiple_outputs'):
            task['description']='多栅格任务仅返回首个输出栅格。'+task['description']
        task.update(enabled=True, mode='envi_task', schema=schema, params=allowed['params'],
                    needs_secondary_raster=any(p['type']=='secondary_raster' for p in schema),
                    needs_vector=any(p['type']=='vector_file' for p in schema))
    def sync(nodes):
        for node in nodes:
            if node.get('task_name') in index:
                task = index[node['task_name']]
                node.update(enabled=task['enabled'], mode=task['mode'])
                if task['name'] in publish_tasks.NAMES:
                    node.update(label=task['display'],note=task['description'],en=task['en'])
            sync(node.get('children', []))
    sync(result['tree'])
    for mode in ('envi_task','envi_report','desktop','builtin'):
        result['summary'][mode] = sum(t['mode']==mode for t in result['tasks'])
    result['summary'].update(enabled=sum(t['enabled'] for t in result['tasks']),
                             disabled=result['summary']['desktop'])
    return dict(result, desktop=EXE.is_file() and SAV.is_file())


class AuxStore:
    """Short-lived file groups. Only materialize private snapshots for processing."""
    vectors = {'.shp','.geojson','.json','.xml','.csv','.roi','.txt','.gpkg','.las','.laz',
               '.osm','.sli','.avi','.mp4','.mov','.dsr','.pts','.epo','.hdf','.hdf5','.h5','.nc','.rfc','.efc'}
    allowed = vectors | {'.rpb','.dbf','.prj','.cpg','.shx','.tif','.tiff','.hdr','.dat',
                         '.img','.jp2','.bil','.bip','.bsq',''}

    def __init__(self, data):
        self.tmp = tempfile.TemporaryDirectory(prefix='studio-aux-', dir=data)
        self.root = Path(self.tmp.name)
        self.groups = {}
        self.downloads = {}
        self.lock = threading.Lock()

    def put(self, key, name, source):
        key = str(uuid.UUID(key))
        if (not name or len(name)>180 or name.startswith('.') or name.rstrip(' .')!=name
                or re.search(r'[<>:"/\\|?*\x00-\x1f]',name) or getattr(os.path,'isreserved',lambda n:Path(n).is_reserved())(name)
                or Path(name).suffix.lower() not in self.allowed):
            raise ValueError('不支持的辅助文件名或类型')
        with self.lock:
            now = time.monotonic()
            for old, stamp in list(self.groups.items()):
                if now-stamp>7200:
                    shutil.rmtree(self.root/old)
                    del self.groups[old]
                    self.downloads.pop(old,None)
            folder = self.root/key
            if key not in self.groups:
                folder.mkdir()
                self.groups[key] = now
            dest = folder/name
            if dest.exists() or len(list(folder.iterdir()))>=32:
                raise ValueError('文件重名或每组超过 32 个文件')
            if sum(f.stat().st_size for f in self.root.glob('*/*'))+source.stat().st_size>8*1024**3:
                raise ValueError('工作台暂存已达 8 GiB，请重新启动工作台或稍后重试')
            source.rename(dest)
            self.groups[key] = now
        return key

    def publish(self, output, files):
        artifacts=[]
        for file in files:
            file=Path(file)
            if (file.is_symlink() or not file.is_file() or not file.resolve().is_relative_to(output.resolve())
                    or file.stat().st_size>1024**3):
                raise ValueError('任务附件无效或超过 1 GiB')
            key=self.put(str(uuid.uuid4()),'artifact.dat',file)
            with self.lock:
                self.downloads[key]=file.name
            artifacts.append(dict(name=file.name,auxId=key))
        return artifacts

    def download(self,key):
        key=str(uuid.UUID(str(key)))
        with self.lock:
            if key not in self.downloads:raise ValueError('成果文件不存在或已过期')
            self.groups[key]=time.monotonic()
            return (self.root/key/'artifact.dat').open('rb')

    def snapshot(self, key, folder, vector=False, product=None):
        key = str(uuid.UUID(str(key)))
        with self.lock:
            if key not in self.groups:
                raise ValueError('辅助文件或处理结果已过期，请重新选择')
            self.groups[key] = time.monotonic()
            shutil.copytree(self.root/key, folder)
        files = list(folder.iterdir())
        if product=='NNDiffuseBatchforLandsatDuBatch':
            mtl=[p for p in files if p.name.lower().endswith('_mtl.txt')]
            if len(mtl)!=1 or not any(p.suffix.lower() in {'.tif','.tiff'} for p in files):
                raise ValueError('请一次选择同一景的一个 _MTL.txt 和配套 TIFF 波段（含全色）')
            return mtl[0]
        if product in ('ENVIChinaFY3MERSI','ENVIChinaFY3VIRR','ENVIChinaFY4AGRI'):
            if len(files)!=1 or files[0].suffix.lower() not in {'.nc','.hdf','.hdf5','.h5'}:
                raise ValueError('每次请选择一个风云产品文件（HDF、HDF5、H5 或 NC）')
            return files[0]
        if vector:
            refs = [p for p in files if p.suffix.lower() in self.vectors]
            if len(refs)!=1:
                raise ValueError('请选择一份验证或训练数据及其配套文件')
            return refs[0]
        raster_path = _pick_raster_path(files)
        with rio.open(raster_path) as ds:
            if not ds.count or ds.driver not in {'GTiff','ENVI','HFA','JP2OpenJPEG'}:
                raise ValueError('不支持的辅助栅格格式')
        return raster_path


def process(source, q, folder, aux):
    op = q['op']
    if op not in ('engine','builtin'):
        return raster(source,q,folder), {}
    name = q['name']
    task = next((t for t in tools()['tasks'] if t['name']==name and t['enabled']), None)
    if not task or (op=='builtin') != (task['mode']=='builtin'):
        raise ValueError('当前引擎不支持此工具')
    params = {k:v for k,v in q.get('params',{}).items() if v is not None and v!=''}
    inputs = {}
    for field in task['schema']:
        k = field['name']
        if field['type'] not in ('secondary_raster','vector_file'):
            continue
        key = params.pop(k,None)
        params.pop(k+'_group',None)
        params.pop(k+'_files',None)
        if key:
            vector = field['type']=='vector_file'
            arg = 'vector' if vector else 'secondary'
            inputs[arg] = aux.snapshot(key,folder/arg,vector and k!='DEM',name if k=='PRODUCT' else None)
    output = folder/'processed'
    output.mkdir()
    if op=='builtin':
        import algorithms
        if name in ('subset','ndvi','gain'):
            raise ValueError('请通过对应的分块处理入口运行')
        return algorithms.run_builtin(name,source,output,params,**inputs)
    import engine
    for k,v in params.items():
        if k.lower()=='output_postfix' and not re.fullmatch(r'[\w-]{1,64}(?:\.(?:dat|tiff?|img|bsq|bil|bip))?',str(v),re.I):
            raise ValueError('请提供不含目录的栅格文件后缀')
        if k.lower() in ('expression','bandmath_exp'):
            # Only arithmetic on numbered bands is forwarded to the IDL interpreter.
            if not isinstance(v,str) or not re.fullmatch(r'(?:[bB][1-9]\d{0,2}|[0-9.()+*/^ -])+',v):
                raise ValueError('ENVI 表达式仅支持波段编号、常量和算术运算，复杂公式请使用内置波段运算')
    stage = folder/'source'
    stage.mkdir()
    for file in source.parent.iterdir():
        if file.is_file() and not file.is_symlink():
            shutil.copyfile(file,stage/file.name)
    with engine_slot:
        if task['mode']=='envi_report':
            execute,definition=report_handlers()[name]
            if params.keys()-{p['name'] for p in task['schema']}:
                raise ValueError('存在未知参数')
            def plain(value):
                if isinstance(value,list):
                    return len(value)<=4096 and all(plain(v) for v in value)
                if isinstance(value,str):
                    return len(value)<=4096 and not re.search(r'[/\\]|\.\.|[\x00-\x1f]',value)
                return isinstance(value,(int,float)) and np.isfinite(value)
            if not all(plain(v) for v in params.values()):
                raise ValueError('请使用普通参数，文件通过上传控件指定')
            report=execute(name,stage/source.name,output,params,**inputs)
            files=report.pop('files',[])
            if not files:
                output.mkdir(exist_ok=True)
                artifact=output/'result.json'
                artifact.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                files=[artifact]
            report['artifacts']=aux.publish(output,files)
            return report,{}
        return Path(engine.execute(name,stage/source.name,output,params,**inputs)), {}

def sheets(raw,folder):
    path=folder/'sample.xlsx'
    path.write_bytes(raw)
    with _check_zip_safety(path,'xl/'): pass
    book=load_workbook(path,read_only=True,data_only=True,keep_links=False)
    try:
        result=[]
        remaining=500000
        for page in book.worksheets:
            if (page.max_column or 1)>512 or (page.max_row or 1)>50000:
                raise ValueError('表格过大，请移除空白格式行后重试')
            rows=[]
            for row in page.values:
                remaining-=len(row)
                if remaining<0: raise ValueError('工作簿超过 50 万单元格')
                rows.append([v if isinstance(v,(int,float,str,type(None))) else str(v) for v in row])
            result.append(dict(name=page.title,rows=rows))
        return dict(sheets=result)
    finally: book.close()

@contextmanager
def staged(store,q):
    key=tuple(str(uuid.UUID(q[k])) for k in ('session','batch'))
    with store._lock:
        pre=store._preflights.get(key)
        if not pre or pre['info']['kind']!='imagery' or not pre['options'].get('authorized'):
            raise ValueError('请先完成影像预检')
        root=store.staging_dir.joinpath(*key)
        files=[store._ensure_safe_path(root,root/name) for name in pre['names']]
        if not root.resolve().is_relative_to(store.staging_dir.resolve()) or not all(f.is_file() for f in files):
            raise ValueError('批次已失效')
        with store._readers: store._reading+=1
    try:
        yield _pick_raster_path(files)
    finally:
        with store._readers:
            store._reading-=1
            store._readers.notify_all()

def raster(source,q,folder):
    op=q['op']
    with rio.open(source) as ds:
        w,h=ds.width,ds.height
        if op=='pixel':
            x,y=q['x'],q['y']
            if type(x)!=int or type(y)!=int or not 0<=x<w or not 0<=y<h:
                raise ValueError('像素超出影像范围')
            values=ds.read(window=Window(x,y,1,1),masked=True)[:,0,0]
            return dict(x=x,y=y,coordinates=list(ds.xy(y,x)),crs=str(ds.crs or '未定义'),
                        values=[None if np.ma.is_masked(v) or not np.isfinite(v) else float(v) for v in values])
        if op=='preview':
            scale=min(1,1000/max(w,h))
            size=(max(1,int(h*scale)),max(1,int(w*scale)))
            bands=q.get('rgb') or ([3,2,1] if ds.count>=3 else [1]*3)
            if len(bands)!=3 or not all(type(b)==int and 1<=b<=ds.count for b in bands):raise ValueError('无效波段')
            channels=[]
            stats={}
            for i in bands:
                arr=ds.read(i,out_shape=size,masked=True).astype('float32').filled(np.nan)
                ok=np.isfinite(arr)
                if i not in stats and ok.any():
                    values=arr[ok].astype('float64')
                    stats[i]=dict(band=i,min=float(values.min()),max=float(values.max()),
                                  mean=float(values.mean()),std=float(values.std()))
                stretch=q.get('stretch','p2_98')
                if stretch=='hist' and ok.any():
                    levels,counts=np.unique(arr[ok],return_counts=True)
                    cdf=counts.cumsum()-counts[0]
                    channels.append(np.where(ok,np.interp(arr,levels,255*cdf/max(1,cdf[-1])),0).astype('uint8'))
                    continue
                lo,hi=np.percentile(arr[ok],[0,100] if stretch=='minmax' else [2,98]) if ok.any() else (0,1)
                channels.append(np.where(ok, np.clip((arr-lo)/(hi-lo if hi>lo else 1),0,1)*255,0).astype('uint8'))
            buf=io.BytesIO()
            Image.fromarray(np.stack(channels,axis=-1)).save(buf,format='PNG')
            return dict(image=base64.b64encode(buf.getvalue()).decode(),width=w,height=h,count=ds.count,
                        crs=str(ds.crs or '未定义'),dtype=ds.dtypes[0],bands=bands,name=source.name,
                        stats=list(stats.values()))
        if op not in ('subset','ndvi','gain'):raise ValueError('请选择处理方法')
        bands=q['bands']
        if not isinstance(bands,list) or not 1<=len(bands)<=128 or not all(type(i)==int and 1<=i<=ds.count for i in bands):
            raise ValueError('波段编号超出范围')
        if op=='ndvi' and (len(bands)!=2 or bands[0]==bands[1]):raise ValueError('依次指定近红外和红光两个不同波段')
        x,y,width,height=map(int,q['window'])
        if min(x,y)<0 or min(width,height)<1 or x+width>w or y+height>h:raise ValueError('裁剪范围越界')
        count=1 if op=='ndvi' else len(bands)
        if width*height*count*4>768*1024**2:raise ValueError('输出超过 768 MiB，请缩小范围或减少波段')
        if not ds.crs:raise ValueError('请先在原版 ENVI 中完成空间定位')
        if any(ds.dtypes[i-1].startswith('complex') for i in bands):raise ValueError('复数数据请使用原版 ENVI 处理')
        dest=folder/'result.tif'
        dtype=ds.dtypes[bands[0]-1] if op=='subset' else 'float32'
        nodata=ds.nodata if op=='subset' else np.nan
        with rio.open(dest,'w',driver='GTiff',width=width,height=height,crs=ds.crs,
                      transform=ds.window_transform(Window(x,y,width,height)),count=count,
                      dtype=dtype,nodata=nodata,compress='deflate',tiled=True) as out:
            for _,win in out.block_windows(1):
                a=ds.read(bands,window=Window(x+win.col_off,y+win.row_off,win.width,win.height),masked=True)
                if op=='subset':
                    out.write(a.data,window=win)
                    if nodata is None and np.ma.getmaskarray(a).any():out.write_mask(~np.ma.getmaskarray(a).any(axis=0),window=win)
                else:
                    a=a.astype('float64')
                    if op=='gain':
                        gain,offset=float(q['gain']),float(q['offset'])
                        if not np.isfinite([gain,offset]).all():raise ValueError('无效增益或偏移')
                        result=a*gain+offset
                    else:
                        result=((a[0]-a[1])/(a[0]+a[1]))[None,...]
                    out.write(np.ma.masked_invalid(result.astype('float32')).filled(np.nan),window=win)
        return dest

def publish_result(q,results,aux,store,tmp):
    fields=[k for k in ('artifactId','vectorAuxId','sourceAuxId','fileAuxId') if q.get(k)]
    if len(fields)>1:raise ValueError('请只选择一个发布来源')
    kind=q.get('kind')
    if fields==['fileAuxId']:
        key=str(uuid.UUID(q['fileAuxId']))
        with aux.lock:
            if key not in aux.groups or kind!='asset':raise ValueError('无效附件')
            files=list((aux.root/key).iterdir())
            if len(files)!=1 or files[0].suffix.lower() not in {'.csv','.txt','.json','.geojson','.tif','.tiff','.gpkg'}:
                raise ValueError('请选择单个成果文件')
            aux.groups[key]=time.monotonic()
            file=files[0]
        return results.create(q,file)
    if fields==['artifactId']:
        key=str(uuid.UUID(q['artifactId']))
        with aux.download(key) as stream:
            name=aux.downloads[key]
            if Path(name).name!=name or ':' in name:
                raise ValueError('无效附件名')
            src=tmp/name
            with src.open('xb') as f:shutil.copyfileobj(stream,f)
        if kind=='vector' and src.suffix.lower() not in ('.geojson','.json'):
            raise ValueError('请上传完整矢量文件组或选择 GeoJSON 附件')
        if kind=='raster' and src.suffix.lower() not in ('.tif','.tiff'):
            raise ValueError('请选择独立的 GeoTIFF 附件')
        return results.create(q,src)
    if fields==['vectorAuxId']:
        if kind!='vector':raise ValueError('矢量文件组仅用于矢量图层')
        return results.create(q,aux.snapshot(q['vectorAuxId'],tmp/'vector',True))
    if kind=='vector':raise ValueError('请选择矢量文件')
    if fields:
        return results.create(q,aux.snapshot(q['sourceAuxId'],tmp/'raster'))
    with staged(store,q) as source:
        if kind=='asset' and source.suffix.lower() not in ('.tif','.tiff'):
            # Archive a self-contained raster even for ENVI binary + HDR inputs.
            from rasterio.shutil import copy as raster_copy
            raster_copy(source,tmp/'image.tif',driver='GTiff',compress='deflate')
            source=tmp/'image.tif'
        return results.create(q,source)

def serve(port=4183,folder=None):
    data=folder or HERE/'data'
    data.mkdir(exist_ok=True)
    if folder is None and not (data/'.initialized').exists():
        base=ROOT/'.local-imagery'
        for name in ('monitor.zip','analysis.zip','county.geojson','index.json','gf1-20160508','projects/rongcheng/permanent'):
            src,dst=base/name,data/name
            if not src.exists() or dst.exists():continue
            dst.parent.mkdir(parents=True,exist_ok=True)
            if src.is_dir():shutil.copytree(src,dst)
            else:shutil.copyfile(src,dst)
        (data/'.initialized').touch()
    store=create_import_store(data)
    aux=AuxStore(data)
    results=ResultStore(data)
    tiles=threading.BoundedSemaphore(4)
    class Handler(app.make_handler(HERE/'web',data,store)):
        protocol_version='HTTP/1.0'
        def do_GET(self):
            if not self.path.startswith('/studio/layers/'):return super().do_GET()
            origin=self.headers.get('Origin')
            if (_check_local_origin_and_host(self.headers) or
                (origin and origin!='http://'+self.headers['Host']) or
                self.headers.get('Sec-Fetch-Site') not in (None,'none','same-origin')):
                return self.send_error(403)
            match=re.fullmatch(r'/studio/layers/([a-f0-9-]{36})/(?:layer\.geojson|(\d{1,2})/(\d{1,8})/(\d{1,8})\.png)',self.path.split('?')[0])
            if not match:return self.send_error(404)
            key,z,x,y=match.groups()
            try:
                file=results.file(key,'raster' if z else 'vector')
                if z:
                    from result_raster import tile
                    with tiles:body=tile(file.parent,int(z),int(x),int(y))
                    stream=io.BytesIO(body)
                    size=len(body)
                else:
                    size=file.stat().st_size
                    stream=file.open('rb')
                with stream:
                    self.send_response(200)
                    self.send_header('Content-Type','image/png' if z else 'application/geo+json')
                    self.send_header('Content-Length',str(size))
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Cross-Origin-Resource-Policy','same-origin')
                    self.end_headers()
                    shutil.copyfileobj(stream,self.wfile)
            except ConnectionError:pass
            except (OSError,ValueError):self.send_error(404)

        def handle_results(self,q,tmp):
            action=q.get('action')
            if action=='list':result=dict(items=results.items())
            elif action=='publish':
                with rio.Env(GDAL_PAM_ENABLED='NO'):
                    result=dict(item=publish_result(q,results,aux,store,tmp))
            elif action=='download':
                with results.file(q.get('id')).open('rb') as f:
                    self.send_response(200)
                    self.send_header('Content-Type','application/octet-stream')
                    self.send_header('Content-Disposition','attachment')
                    self.send_header('Cache-Control','no-store')
                    self.send_header('Content-Length',str(os.fstat(f.fileno()).st_size))
                    self.end_headers()
                    shutil.copyfileobj(f,self.wfile)
                return
            else:
                results.update(q.get('id'),action,q.get('visible'))
                result=dict(ok=True)
            return self.send_json(200,result,{'Cache-Control':'no-store'})

        def do_POST(self):
            if not self.path.startswith('/studio/'):return super().do_POST()
            self.close_connection=True
            if (_check_local_origin_and_host(self.headers) or self.headers.get('Origin')!='http://'+self.headers['Host']
                    or self.headers.get('X-Studio')!='1'):
                return self.send_json(403,dict(error='仅限本机工作台'))
            try:
                length=int(self.headers['Content-Length'])
                limit={'/studio/aux':1024**3,'/studio/sheets':16*1024**2,'/studio/evaluation':16*1024**2}
                if not 0<=length<=limit.get(self.path,65536):raise ValueError('文件或请求过大')
                self.connection.settimeout(90)
                with jobs,tempfile.TemporaryDirectory(dir=data) as tmp:
                    path=Path(tmp)
                    if self.path=='/studio/aux':
                        upload=path/'upload'
                        with upload.open('xb') as f:
                            remaining=length
                            while remaining:
                                chunk=self.rfile.read(min(remaining,1024**2))
                                if not chunk:raise ValueError('文件不完整')
                                f.write(chunk)
                                remaining-=len(chunk)
                        name=unquote(self.headers.get('X-Aux-Name',''),errors='strict')
                        key=aux.put(self.headers.get('X-Aux-Group',''),name,upload)
                        return self.send_json(200,dict(auxId=key,name=name))
                    raw=self.rfile.read(length)
                    if self.path=='/studio/results':
                        return self.handle_results(json.loads(raw),path)
                    if self.path=='/studio/inventory':
                        return self.send_json(200,inventory_status(),{'Cache-Control':'no-store'})
                    if self.path=='/studio/download':
                        with aux.download(json.loads(raw)['auxId']) as f:
                            self.send_response(200)
                            self.send_header('Content-Type','application/octet-stream')
                            self.send_header('Content-Disposition','attachment')
                            self.send_header('Cache-Control','no-store')
                            self.send_header('Content-Length',str(os.fstat(f.fileno()).st_size))
                            self.end_headers()
                            shutil.copyfileobj(f,self.wfile)
                        return
                    if self.path=='/studio/sample_accuracy':
                        from algorithms import sample_raster_accuracy
                        q=json.loads(raw)
                        with rio.Env(GDAL_PAM_ENABLED='NO'):
                            src=aux.snapshot(q['rasterAuxId'],path/'classified')
                            ref=aux.snapshot(q['refAuxId'],path/'reference',True)
                            report=sample_raster_accuracy(src,ref,q.get('field',''))
                        if not report['pairs']:raise ValueError('没有有效样本，请核对范围、坐标系和类别字段')
                        labels={str(k):str(n) for k,n in report['labels']}
                        for code in report['ref_codes']+report['raster_codes']:
                            labels.setdefault(str(code),str(code))
                        report['labels']=list(labels.items())
                        return self.send_json(200,report,{'Cache-Control':'no-store'})
                    if self.path=='/studio/evaluation':
                        body=json.loads(raw)
                        saved=data/'evaluations'
                        saved.mkdir(exist_ok=True)
                        if saved.is_symlink() or saved.resolve().parent!=data.resolve():raise ValueError('无效工作目录')
                        action=body.get('action')
                        if action=='save':
                            import datetime
                            pairs,labels=body['pairs'],body['labels']
                            if not isinstance(pairs,list) or not isinstance(labels,list) or not labels:raise ValueError('请先添加类别')
                            if not all(isinstance(pair,list) and len(pair)==2 and all(isinstance(v,str) and v.strip() for v in pair) for rows in (pairs,labels) for pair in rows):raise ValueError('类别或样本错误')
                            codes=dict(labels)
                            if len(codes)!=len(labels) or any(a not in codes or b not in codes for a,b in pairs):raise ValueError('类别与样本不匹配')
                            key=datetime.datetime.now().strftime('%Y%m%d-%H%M%S-')+uuid.uuid4().hex[:8]
                            with (saved/(key+'.json')).open('x',encoding='utf8') as f:json.dump(dict(labels=labels,pairs=pairs),f,ensure_ascii=False)
                            return self.send_json(200,dict(key=key))
                        if action=='list':
                            return self.send_json(200,dict(keys=sorted((p.stem for p in saved.glob('*.json') if not p.is_symlink()),reverse=True)))
                        if action=='open':
                            if not re.fullmatch('[0-9]{8}-[0-9]{6}-[a-f0-9]{8}',body['key']):raise ValueError('无效编号')
                            f=saved/(body['key']+'.json')
                            if f.is_symlink():raise ValueError('无效文件')
                            return self.send_json(200,json.loads(f.read_text('utf8')),{'Cache-Control':'no-store'})
                        raise ValueError('未知操作')
                    if self.path=='/studio/sheets':return self.send_json(200,sheets(raw,path))
                    if self.path=='/studio/tools':
                        info=tools()
                        if folder is not None:info=dict(info,desktop=False)
                        return self.send_json(200,info)
                    if self.path=='/studio/desktop':
                        if folder is not None:return self.send_json(403,dict(error='当前工作区仅支持服务端计算'))
                        if not SAV.is_file():raise ValueError('未找到本机 ENVI 5.6')
                        subprocess.Popen([str(EXE),'-novm',str(SAV)],cwd=HERE)
                        return self.send_json(200,dict(ok=True))
                    if self.path!='/studio/raster':raise ValueError('未知操作')
                    q=json.loads(raw)
                    with staged(store,q) as src, rio.Env(GDAL_PAM_ENABLED='NO',GDAL_TIFF_INTERNAL_MASK=True):
                        if q.get('sourceAuxId'):
                            src=aux.snapshot(q['sourceAuxId'],path/'input')
                        result,meta=process(src,q,path,aux)
                    if isinstance(result,dict):return self.send_json(200,result)
                    if not result.resolve().is_relative_to(path.resolve()) or result.stat().st_size>1024**3:raise ValueError('输出文件不可用或超过 1 GiB')
                    encoded=base64.b64encode(json.dumps(meta,ensure_ascii=False,allow_nan=False).encode()).decode()
                    cached=path/'cached.tif'
                    os.link(result,cached)
                    key=aux.put(str(uuid.uuid4()),'result.tif',cached)
                    with result.open('rb') as f:
                        self.send_response(200)
                        self.send_header('X-Studio-Aux',key)
                        if meta and len(encoded)<8192:self.send_header('X-Studio-Meta',encoded)
                        self.send_header('Content-Type','image/tiff')
                        self.send_header('Cache-Control','no-store')
                        self.send_header('Content-Length',str(result.stat().st_size))
                        self.end_headers()
                        shutil.copyfileobj(f,self.wfile)
            except ConnectionError:pass
            except ValueError as e:self.send_json(400,dict(error=str(e)[:350]))
            except Exception as e:self.send_json(400,dict(error='操作失败，请检查文件格式、本机组件和权限。'+type(e).__name__))
    class LocalServer(ThreadingHTTPServer):
        request_queue_size=128
        def server_close(self):
            super().server_close()
            aux.tmp.cleanup()
    return LocalServer(('127.0.0.1',port),Handler)

if __name__=='__main__':
    with serve(int(os.getenv('TJ_STUDIO_PORT','4183'))) as server:
        print(f'http://127.0.0.1:{server.server_port}',flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
