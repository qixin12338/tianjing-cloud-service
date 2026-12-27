"""Build a self-contained local classification snapshot from validated imports."""
import io
import json
import os
import tempfile
import threading
import zipfile
from contextlib import ExitStack

import numpy as np
import rasterio as rio
from rasterio.features import rasterize
from rasterio.warp import reproject, transform_bounds, transform_geom, transform, calculate_default_transform
from rasterio.windows import Window
if __package__:
    from .prepare_monitor import PALETTE, patch_metrics, render
    from .import_layers import _pick_raster_path
    from .intake_vector import read_features
else:
    from prepare_monitor import PALETTE, patch_metrics, render
    from import_layers import _pick_raster_path
    from intake_vector import read_features

CODES = 'GNFWAHCE'
COLORS = PALETTE + ['#307e4b', '#8cbf64', '#66aa44', '#e98631']
LOCK = threading.Lock()


def check_size(h,w):
    if min(h,w)<1 or h*w>16_000_000 or max(h,w)>8192:
        raise ValueError('有效分析范围过大或为空，请裁剪后导入（最长边 8192 像元，最多 1600 万像元）')


def utm(box):
    x,y=(box[0]+box[2])/2,(box[1]+box[3])/2
    if not (-80<y<84 and -180<=x<180 and box[2]-box[0]<8):
        raise ValueError('请按本地投影分区裁剪分类成果')
    return rio.CRS.from_epsg((32600 if y>=0 else 32700)+int((x+180)//6)+1)


def read_grid(files, options, info, lookup, resolution):
    if any(p.suffix.lower() in ('.shp','.geojson','.json') for p in files) and info.get('codeField'):
        from shapely.geometry import shape
        from shapely.ops import unary_union
        fc=read_features(files, options)
        pairs=[]
        for f in fc['features']:
            code=lookup.get(str(f['properties']['code']))
            if code is None:
                raise ValueError('存在未确认的矢量类别')
            if code:
                g=shape(f['geometry'])
                if not g.is_valid or g.geom_type not in ('Polygon','MultiPolygon'):
                    raise ValueError('仅支持有效分类面')
                pairs.append((g,code))
        if not pairs:
            raise ValueError('没有有效分类面')
        union=unary_union([g for g,_ in pairs])
        if sum(g.area for g,_ in pairs)>union.area*1.000001:
            raise ValueError('分类面有重叠，请先消除重叠')
        crs=utm(union.bounds)
        size=float(resolution)
        if not 0.1<=size<=1000:
            raise ValueError('请选择 0.1–1000 米的栅格化分辨率')
        west,south,east,north=transform_bounds(4326,crs,*union.bounds)
        w,h=int(np.ceil((east-west)/size)),int(np.ceil((north-south)/size))
        check_size(h,w)
        tr=rio.transform.from_origin(west,north,size,size)
        a=rasterize([(transform_geom(4326,crs,g.__geo_interface__),v) for g,v in pairs],
                    out_shape=(h,w),transform=tr,dtype='uint8')
        return a,tr,crs,'分类面按像元中心栅格化'
    with rio.open(_pick_raster_path(files)) as src:
        if not src.crs or src.count!=1:
            raise ValueError('需要带坐标系的单波段分类栅格')
        masks=options.get('mask_values') or []
        blocks=[]
        n=0
        for y in range(0,src.height,256):
            win=Window(0,y,src.width,min(256,src.height-y))
            raw=src.read(1,window=win,masked=True)
            valid=~np.ma.getmaskarray(raw)
            if masks:
                valid &= ~np.isin(raw.data,masks)
            if info.get('nodata') is not None:
                valid &= raw.data!=info['nodata']
            if not valid.any():
                continue
            vals,idx=np.unique(raw.data[valid],return_inverse=True)
            if not np.isfinite(vals).all() or not (vals==np.floor(vals)).all():
                raise ValueError('分类值必须是整数')
            codes=[lookup.get(str(int(k))) for k in vals]
            if None in codes:
                raise ValueError('分类编码与已确认的类别不一致，请重新预检')
            tile=np.zeros(raw.shape,'uint8')
            tile[valid]=np.array(codes,'uint8')[idx.ravel()]
            if not tile.any():
                continue
            cols=np.flatnonzero(tile.any(0))
            rows=np.flatnonzero(tile.any(1))
            cropped=tile[rows[0]:rows[-1]+1,cols[0]:cols[-1]+1].copy()
            n+=cropped.size
            if n>16_000_000:
                raise ValueError('请先裁剪有效分类范围')
            blocks.append((int(y+rows[0]),int(cols[0]),cropped))
        if not blocks:
            raise ValueError('没有有效分类像元')
        top=min(y for y,x,t in blocks)
        left=min(x for y,x,t in blocks)
        h=max(y+t.shape[0] for y,x,t in blocks)-top
        w=max(x+t.shape[1] for y,x,t in blocks)-left
        check_size(h,w)
        a=np.zeros((h,w),'uint8')
        for y,x,t in blocks:
            a[y-top:y-top+t.shape[0],x-left:x-left+t.shape[1]]=t
        tr=src.window_transform(Window(left,top,w,h))
        if tr.b or tr.d or tr.a<=0 or tr.e>=0:
            raise ValueError('请先将分类栅格校正为北向上')
        if src.crs.is_projected and src.crs.to_epsg()!=3857 and src.crs.linear_units=='metre' and abs(tr.a+tr.e)<1e-8:
            return a,tr,src.crs,'原始米制分类网格'
        bounds=rio.transform.array_bounds(h,w,tr)
        crs=utm(transform_bounds(src.crs,4326,*bounds))
        target,tw,th=calculate_default_transform(src.crs,crs,w,h,*bounds)
        check_size(th,tw)
        dst=np.zeros((th,tw),'uint8')
        reproject(a,dst,src_transform=tr,src_crs=src.crs,dst_transform=target,dst_crs=crs)
        return dst,target,crs,'最近邻转为 UTM 米制网格'


def stats(old, new, a, b, size=6):
    crs=new['crs']
    tr=rio.Affine(*new['grid'])
    prev=rio.Affine(*old['grid'])
    area=abs(tr.a*tr.e)
    aligned=np.zeros_like(b)
    reproject(a,aligned,src_transform=prev,src_crs=old['crs'],dst_transform=tr,dst_crs=crs)
    mask=(aligned!=0)&(b!=0)
    if not mask.any():
        return None
    flow=(aligned[mask]-1)*size+b[mask]-1
    matrix=np.bincount(flow,minlength=size**2).reshape(size,size)
    bounds=transform_bounds(old['crs'],crs,*rio.transform.array_bounds(*a.shape,prev))
    win=rio.windows.from_bounds(*bounds,tr)
    h,w=int(np.ceil(win.height))+2,int(np.ceil(win.width))+2
    check_size(h,w)
    full=np.zeros((h,w),'uint8')
    reproject(a,full,src_transform=prev,src_crs=old['crs'],dst_transform=tr*rio.Affine.translation(
        np.floor(win.col_off),np.floor(win.row_off)),dst_crs=crs)
    bins=[]
    y,x=np.where(mask&(aligned!=b))
    if len(y):
        ids=((y//32)*1000+x//32)*size**2+(aligned[y,x]-1)*size+b[y,x]-1
        unique,idx,counts=np.unique(ids,return_inverse=True,return_counts=True)
        xx=np.bincount(idx,weights=x)/counts+.5
        yy=np.bincount(idx,weights=y)/counts+.5
        lon,lat=transform(crs,4326,tr.c+xx*tr.a,tr.f+yy*tr.e)
        bins=[[int(k%(size**2)),round(u,6),round(v,6),float(n*area)] for k,u,v,n in zip(unique,lon,lat,counts)]
    common=int(mask.sum())
    return dict(matrix=(matrix*area).tolist(),common=common*area,changed=len(x)*area,bins=bins,
                excluded=[(np.count_nonzero(full)-common)*area,(np.count_nonzero(b)-common)*area])


def restore_monitor(folder):
    """Validate the original before archiving the custom workspace on the same volume."""
    import uuid
    with LOCK:
        current = folder / 'analysis.zip'
        original = folder / 'monitor.zip'
        if not current.is_file() or not original.is_file():
            raise ValueError('当前没有可切换的原始成果')
        try:
            with zipfile.ZipFile(original) as z:
                if z.getinfo('summary.json').file_size > 32 * 1024 * 1024:
                    raise ValueError()
                source = json.loads(z.read('summary.json'))
                years = [p['year'] for p in source['periods']]
                if years != [2016, 2024] or not source.get('comparison') or z.testzip():
                    raise ValueError()
                for y in years:
                    for suffix in ('.png', '-rgb.png', '.npy'):
                        z.getinfo(str(y) + suffix)
        except (KeyError, TypeError, ValueError, zipfile.BadZipFile) as exc:
            raise ValueError('原始成果不完整，已保留当前总览') from exc
        backup = 'analysis.saved-' + uuid.uuid4().hex + '.zip'
        os.replace(current, folder / backup)
        return dict(year=years[-1], backup=backup)


def publish(store, folder, data):
    with LOCK, store.read_resource(data['session'],data.get('id')) as (item,files,options):
        if item['kind']!='classification' or not item['permanent'] or not item['active']:
            raise ValueError('请先永久保存并激活分类数据')
        year=item['year']
        if type(year)!=int or not 1000<=year<=9999:
            raise ValueError('请填写四位年份')
        exportable=data.get('exportable',False)
        if not isinstance(exportable,bool):
            raise ValueError('导出统计表授权参数无效')
        info=item['info']
        mapping=data.get('mapping',{})
        keys={str(c['code']) for c in info['classes']}
        if not isinstance(mapping,dict) or set(mapping)!=keys or not all(v in [*CODES,'skip'] for v in mapping.values()):
            raise ValueError('请逐项确认类别或明确排除')
        lookup={k:CODES.index(v)+1 if v!='skip' else 0 for k,v in mapping.items()}
        a,tr,crs,method=read_grid(files,options,info,lookup,data.get('resolution',16))
        if not a.any():
            raise ValueError('没有可统计的有效分类像元，请检查分辨率与类别')
        target=folder/'analysis.zip'
        src=target if target.exists() else folder/'monitor.zip'
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as f:
            temp=type(folder)(f.name)
        try:
            with ExitStack() as stack:
                z=stack.enter_context(zipfile.ZipFile(temp,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=2))
                inputs=[]
                size=8 if set(mapping.values()) & {'C','E'} else 6
                if src.exists() and not data.get('fresh'):
                    base=stack.enter_context(zipfile.ZipFile(src))
                    summary=json.loads(base.read('summary.json'))
                    size=max(size,len(summary['colors']))
                    for p in summary['periods']:
                        y=p['year']
                        if y==year:
                            if data.get('replace') is not True:
                                raise ValueError('该年份已有成果，请确认替换')
                            continue
                        if str(y)+'.npy' not in base.namelist():
                            raise ValueError('已有成果缺少原始网格，请使用独立分析')
                        for suffix in ['.npy','.png']+(['-rgb.png'] if p.get('rgb') else []):
                            key=str(y)+suffix
                            z.writestr(key,base.read(key))
                        p.setdefault('present',list('GNFW'))
                        p['areas']+= [0]*(size-len(p['areas']))
                        p['exportable']=bool(p.get('method') and p.get('exportable') is True)
                        inputs.append(p)
                colors=np.array([[0,0,0,0]]+[[*bytes.fromhex(c[1:]),255] for c in COLORS],'uint8')
                bounds=render(z,str(year),colors[a].transpose(2,0,1),tr,crs)
                with z.open(str(year)+'.npy','w') as out:
                    np.lib.format.write_array(out,a,allow_pickle=False)
                unit=abs(tr.a*tr.e)
                areas=(np.bincount(a.ravel(),minlength=size+1)[1:]*unit).tolist()
                inputs.append(dict(year=year,source=item['names'][0],sha256=info['digest'],grid=list(tr)[:6],
                    crs=crs.to_string(),pixel=tr.a,areas=areas,total=sum(areas),grain=patch_metrics(a==1,tr.a),
                    facility=patch_metrics(a==3,tr.a),present=[c for c in CODES if c in mapping.values()],
                    mapping=mapping,method=method,exportable=exportable,bounds=bounds,ring=[],rgb=False))
                inputs.sort(key=lambda p:p['year'])
                comparisons={}
                for j,new in enumerate(inputs):
                    for old in inputs[:j]:
                        def grid(p):
                            return a if p['year']==year else np.load(io.BytesIO(base.read(str(p['year'])+'.npy')),allow_pickle=False)
                        key=str(old['year'])+'-'+str(new['year'])
                        if year not in (old['year'],new['year']) and len(summary['colors'])==size and key in summary.get('pairs',{}):
                            comparisons[key]=summary['pairs'][key]
                        else:
                            comparisons[key]=stats(old,new,grid(old),grid(new),size)
                z.writestr('summary.json',json.dumps(dict(periods=inputs,pairs=comparisons,colors=COLORS[:size]),ensure_ascii=False,allow_nan=False))
            if target.exists():
                import shutil
                shutil.copyfile(target,folder/'analysis.previous.zip')
            os.replace(temp,target)
            return dict(year=year,total=sum(areas),areas=areas)
        finally:
            temp.unlink(missing_ok=True)
