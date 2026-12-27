"""Portable tool contract. No task templates or ENVI installation are loaded."""
from pathlib import Path
from functools import lru_cache
import json, importlib

@lru_cache
def registry():
    builtin=json.loads(Path(__file__).with_name('builtin.json').read_text('utf8'))
    specs={name:('cloud_algorithms',item) for name,item in builtin.items()}
    for module in ('weather','fusion','portable'):
        plugin=importlib.import_module(module)
        for name,spec in plugin.TOOLS.items():
            if name in specs:raise RuntimeError('重复工具标识 '+name)
            specs[name]=(module,spec)
    return specs

def catalog():
    return {k:dict(v,id=k) for k,(_,v) in registry().items()}

def execute(name,inputs,outdir,params):
    module,spec=registry()[name]
    if not spec['min_files']<=len(inputs)<=spec['max_files']:raise ValueError("输入数量无效")
    plugin=importlib.import_module(module)
    if module!='cloud_algorithms':
        return plugin.run(name,inputs,outdir,params)
    import rasterio
    for p in inputs[:1 if name=='supervised_classify' else 2]:
        with rasterio.open(p) as ds:
            if ds.driver not in ('GTiff','HFA','JP2OpenJPEG','PNG','JPEG'):raise ValueError('请选择独立的 GeoTIFF 等影像文件')
    if name=='supervised_classify' and inputs[1].suffix.lower() not in ('.geojson','.gpkg','.csv','.xml'):
        raise ValueError('请上传 GeoJSON、GPKG、CSV 或 ROI XML 训练样本')
    secondary=inputs[1] if len(inputs)>1 else None
    result,_=plugin.run_builtin(name,inputs[0],outdir,params,
               **({'vector':secondary} if name=='supervised_classify' else {'secondary':secondary}))
    return [result]

if __name__=='__main__':
    import sys
    cfg=json.loads(sys.stdin.buffer.read())
    root=Path.cwd()
    try:
        out=root/'out'
        out.mkdir()
        paths=execute(cfg['tool'],[root/'in'/n for n in cfg['files']],out,cfg['params'])
        if not paths or len(paths)>256:raise ValueError('任务未生成有效文件')
        names=[]
        for p in map(Path,paths):
            if p.is_symlink() or not p.is_file() or p.resolve().parent!=out or not p.stat().st_size:
                raise ValueError('任务输出不符合目录要求')
            names.append(p.name)
        (root/'manifest.json').write_text(json.dumps(names),'utf8')
    except Exception as exc:
        import traceback
        traceback.print_exc()
        message=str(exc).replace(str(root),'[临时目录]')[:260] if isinstance(exc,ValueError) else '输入格式、波段或参数不匹配，请核对后重试'
        (root/'error.txt').write_text(message,'utf8')
        sys.exit(1)
