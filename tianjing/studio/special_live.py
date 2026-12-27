"""Read-only project integration checks (never publish externally)."""
from pathlib import Path
import tempfile,time,json,sys,shutil,copy
import xml.etree.ElementTree as ET
import numpy as np
import rasterio as rio
import special_tasks as special, workflow_tasks as w

HERE=Path(__file__).resolve().parent
PROJECT=HERE.parents[1]
DATA=w.engine.BASE/'data'
RESULT=HERE/'special_live.json'

def mini(root):
    src=root/'mini.dat'
    with rio.open(DATA/'qb_boulder_msi') as ds:
        with rio.open(src,'w',driver='ENVI',height=64,width=64,count=ds.count,
                      dtype=ds.dtypes[0],transform=ds.transform,crs=ds.crs) as out:
            out.write(ds.read(window=((0,64),(0,64))))
    doc=ET.parse(DATA/'qb_boulder_roi.xml').getroot()
    rois=ET.Element('RegionsOfInterest',version='1.0')
    for i in range(3):
        reg=copy.deepcopy(doc[0])
        reg.set('name',chr(65+i))
        spatial=reg.find('.//SpatialRef')
        spatial.text=spatial.text.replace('1024,1024','64,64')
        reg.find('.//Coordinates').text=' '.join(f'{5+i*16+x} {10+i*10+y}' for x in range(4) for y in range(4))
        rois.append(reg)
    xml=root/'classes.xml'
    ET.ElementTree(rois).write(xml,encoding='utf-8',xml_declaration=True)
    return src,xml

def check(name,root):
    out=root/'out'
    out.mkdir()
    if name in special.FOREST:
        src,_=mini(root)
        report=special.execute(name,src,out,{},vector=PROJECT/'挑战杯2024/分类/train.rfc')
    elif name=='OpenChinaRaster':
        scene=next((PROJECT/'挑战杯2016').glob('GF1*/*.tiff'))
        report=special.execute(name,scene,out,dict(sensor_type='GF1',dataset_index=1))
    elif name=='CalculateConfusionMatrixFromRaster':
        report=w.execute(name,PROJECT/'挑战杯2024/分类/fenlei',out,{},vector=PROJECT/'挑战杯2024/特征层/fenlei.xml')
    elif name=='ClassifyRaster':
        src,roi=mini(root)
        report=w.execute(name,src,out,{},vector=roi)
    elif name=='ExportRasterToCADRG':
        src=root/'rgb.tif'
        with rio.open(DATA/'qb_boulder_msi') as ds:
            with rio.open(src,'w',driver='GTiff',width=ds.width,height=ds.height,count=3,
                          dtype='uint8',crs=ds.crs,transform=ds.transform) as dst:
                dst.write(np.clip(ds.read([3,2,1])/4,0,255).astype('uint8'))
        report=w.execute(name,src,out,{})
    elif name=='FilterTiePointsByPushbroomModel':
        from rasterio.transform import RPCTransformer
        from rasterio.windows import Window
        import re
        paths=[]
        for year in ('2016','2024'):
            f=next((PROJECT/('挑战杯'+year)).rglob('GF1*.tiff'))
            chip=root/(year+'.tif')
            with rio.Env(GDAL_PAM_ENABLED='NO'),rio.open(f) as ds:
                with RPCTransformer(ds.rpcs) as tr:
                    row,col=tr.rowcol(115.9,39.05,zs=15)
                row,col=int(row)-512,int(col)-512
                pix=ds.read(window=Window(col,row,1024,1024))
                with rio.open(chip,'w',driver='GTiff',width=1024,height=1024,count=4,dtype=ds.dtypes[0]) as dst:
                    dst.write(pix)
                text=f.with_suffix('.rpb').read_text('utf8')
                for field,offset in [('lineOffset',row),('sampOffset',col)]:
                    text=re.sub('('+field+r'\s*=\s*)([-+.\d]+)',lambda m:m[1]+str(float(m[2])-offset),text)
                chip.with_suffix('.rpb').write_text(text,'utf8')
                paths.append(chip)
        report=w.execute(name,paths[0],out,dict(REPROJECTION_ERROR_THRESHOLD=20),secondary=paths[1])
    elif name=='GenerateTiePointsByMutualInformation':
        from terrain_live import _make_rpc_inputs
        src,_,_=_make_rpc_inputs(root,512)
        opts=dict(REQUESTED_NUMBER_OF_TIEPOINTS=9,SEARCH_WINDOW=41,MATCHING_WINDOW=21)
        report=w.execute(name,src,out,opts,secondary=src)
    elif name=='GenerateContourLines':
        src=root/'height.tif'
        with rio.open(src,'w',driver='GTiff',width=128,height=128,count=1,dtype='float32',
                      crs='EPSG:32650',transform=rio.transform.from_origin(400000,4300000,30,30)) as ds:
            y,x=np.mgrid[:128,:128]
            ds.write(np.hypot(x-64,y-64).astype('float32'),1)
        report=w.execute(name,src,out,dict(LEVELS=[15.,30.,45.]))
    else:
        opts={p['name']:p['default'] for t in w.catalog() if t['name']==name for p in t['schema'] if 'default' in p}
        report=w.execute(name,DATA/'qb_boulder_msi',out,opts,secondary=DATA/'qb_boulder_msi',vector=DATA/'qb_boulder_roi.xml')
    return report['summary']+' '+str(report.get('dimensions') or list(report['outputs']))[:180]

def main():
    results=json.loads(RESULT.read_text('utf8')) if RESULT.exists() else {}
    for name,reason in special.UNAVAILABLE.items():
        results[name]=dict(status='blocked',detail=reason,seconds=0)
    for name in special.FY | {special.LANDSAT}:
        results[name]=dict(status='blocked',detail='未找到匹配的风云或 Landsat 原始产品',seconds=0)
    for name in sys.argv[1:] or ['OpenChinaRaster',*sorted(special.FOREST),'CalculateConfusionMatrixFromRaster','ClassifyRaster']:
        start=time.monotonic()
        try:
            with tempfile.TemporaryDirectory(dir=HERE) as d:
                detail=check(name,Path(d))
            status='passed'
        except Exception as exc:
            status='failed'
            detail=type(exc).__name__+' '+str(exc)[:360]
        results[name]=dict(status=status,detail=detail,seconds=round(time.monotonic()-start,2))
        tmp=RESULT.with_suffix('.tmp')
        tmp.write_text(json.dumps(results,ensure_ascii=False,indent=2),'utf8')
        tmp.replace(RESULT)
        print(name,results[name],flush=True)

if __name__=='__main__':main()
