"""Persistent local project results. One atomic directory per publication."""
import json, os, re, shutil, tempfile, threading, uuid
from datetime import datetime, timezone
from pathlib import Path

class ResultStore:
    def __init__(self,data):
        self.lock=threading.RLock()
        self.root=Path(data).resolve()
        for name in ('projects','rongcheng','results'):
            sub=self.root/name
            sub.mkdir(exist_ok=True)
            if sub.is_symlink() or sub.resolve().parent!=self.root:
                raise ValueError('项目目录无效')
            self.root=sub.resolve()

    def folder(self,key):
        if not isinstance(key,str) or str(uuid.UUID(key))!=key:
            raise ValueError('无效成果编号')
        path=self.root/key
        if not path.is_dir() or path.is_symlink() or path.resolve()!=path:
            raise ValueError('成果不存在')
        return path

    def read(self,key):
        path=self.folder(key)/'record.json'
        if path.is_symlink() or not path.is_file(): raise ValueError('成果记录缺失')
        r=json.loads(path.read_text('utf8'))
        if r['id']!=key:raise ValueError('成果记录不匹配')
        return r

    def items(self):
        with self.lock:
            items=[]
            for folder in self.root.iterdir():
                if not re.fullmatch('[a-f0-9-]{36}',folder.name):continue
                try:items.append(self.read(folder.name))
                except (ValueError,OSError,KeyError):continue
            return sorted(items,key=lambda r:r['created'],reverse=True)

    def save(self,folder,r):
        tmp=folder/('record-'+uuid.uuid4().hex+'.tmp')
        with tmp.open('x',encoding='utf8') as f:
            json.dump(r,f,ensure_ascii=False,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(folder/'record.json')

    def update(self,key,action,visible):
        with self.lock:
            r=self.read(key)
            if action=='visibility':
                if r['withdrawn'] or r['kind']=='asset' or type(visible)!=bool:
                    raise ValueError('不可切换此成果的显示状态')
                r['visible']=visible
            elif action in ('withdraw','restore'):
                r['withdrawn']=action=='withdraw'
                r['visible']=not r['withdrawn'] and r['kind']!='asset'
            else:raise ValueError('未知操作')
            self.save(self.folder(key),r)

    def file(self,key,kind=None):
        with self.lock:
            r=self.read(key)
            if r['withdrawn'] or (kind and (r['kind']!=kind or not r['visible'])):
                raise ValueError('成果已撤下或不可见')
            folder=self.folder(key)
            file=folder/r['filename']
            if file.parent!=folder or file.is_symlink() or not file.is_file() or file.resolve().parent!=folder:
                raise ValueError('成果文件不可用')
            return file

    def create(self,q,source):
        title=q.get('title')
        year=q.get('year')
        kind=q.get('kind')
        if not isinstance(title,str) or not title.strip() or len(title)>100 or re.search(r'[\x00-\x1f]',title):
            raise ValueError('请填写 1 至 100 字的成果名称')
        if type(year)!=int or not 1900<=year<=2100:raise ValueError('年份须为 1900 至 2100')
        key=str(uuid.uuid4())
        pending=Path(tempfile.mkdtemp(prefix='.preparing-',dir=self.root))
        try:
            if kind in ('raster','vector'):
                if kind=='raster':from result_raster import prepare
                else:from result_vector import prepare
                item=prepare(source,pending)
            elif kind=='asset':
                if source.name.lower()=='record.json' or source.name.startswith('.'):
                    raise ValueError('无效附件名称')
                shutil.copyfile(source,pending/source.name)
                item=dict(filename=source.name,bounds=None,summary='项目文件 · '+source.name)
            else:raise ValueError('未知成果类型')
            file=pending/item['filename']
            size=file.stat().st_size
            if not size or file.parent!=pending or file.is_symlink():raise ValueError('无效成果文件')
            item.update(id=key,title=title.strip(),year=year,kind=kind,created=datetime.now(timezone.utc).isoformat(),
                        project='rongcheng',size=size,visible=kind!='asset',withdrawn=False)
            self.save(pending,item)
            with self.lock:pending.rename(self.root/key)
            return item
        finally:
            if pending.exists():shutil.rmtree(pending)
