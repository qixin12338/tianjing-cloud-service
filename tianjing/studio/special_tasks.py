"""Locally staged sensor and random forest extensions."""
import json,os,subprocess,shutil,tempfile
from pathlib import Path
import engine
import rasterio as rio

FY={'ENVIChinaFY3MERSI','ENVIChinaFY3VIRR','ENVIChinaFY4AGRI'}
FOREST={'RandomForestClassifyRasterBatch','RandomForestClassifyRasterTask'}
LANDSAT='NNDiffuseBatchforLandsatDuBatch'
SELECT='SelectInputRastersDuBatch'
ALLOWED=FY | FOREST | {'OpenChinaRaster',LANDSAT,SELECT}
UNAVAILABLE={
 'RegisterRasterWithGeoServer':'需指定并授权外部 GeoServer，未发布数据',
 'RegisterVectorWithGeoServer':'需指定并授权外部 GeoServer，未发布数据',
 'UploadVectorToArcGISPortal':'需指定并授权 ArcGIS 账户，未上传数据',
 'DownloadOSMVectors':'使用外部服务，需在桌面端确认下载范围与服务条件',
 'RunTask':'仅由工作台调度具体白名单任务，不接收任意任务对象',
 'ExportLayersToTIFFDuBatch':'依赖 ENVI 桌面当前显示图层，需打开原版操作',
}

def catalog():
    result=[]
    for name in sorted(ALLOWED):
        meta=engine._SPECS[name]['meta']
        schema=[]
        if name==SELECT:
            schema.append(dict(name='_SECONDARY_RASTER',type='secondary_raster',label='第二景影像（可选）',required=False))
        elif name in FOREST:
            schema.append(dict(name='MODEL',type='vector_file',label='已训练的 ENVI 随机森林模型 (.rfc)',required=True))
            if name.endswith('Batch'):
                schema.append(dict(name='SECOND',type='secondary_raster',label='第二景影像（可选）',required=False))
        elif name in FY or name==LANDSAT:
            schema.append(dict(name='PRODUCT',type='vector_file',label='一次选择同一景 MTL.txt 和配套波段（含全色）' if name==LANDSAT else '单个风云产品 HDF / H5 / NC',required=True))
        for p in engine._SPECS[name]['params']:
            if p['name'] in ('sensor_type','dataset_index','calibrate','export_dataset_type'):
                item=engine._ui_schema_entry(p)
                if p['name']=='export_dataset_type':item.update(type='string_list')
                schema.append(item)
        result.append(dict(name=name,display=meta.get('displayName',name),category='传感器及模型',
            description=meta.get('description',''),mode='envi_report',enabled=True,schema=schema))
    return result

def execute(name,source,outdir,params,secondary=None,vector=None):
    if name not in ALLOWED:raise ValueError('无效扩展任务')
    with tempfile.TemporaryDirectory(prefix='tj_special_') as temp:
        root=Path(temp)
        src=root/'src'
        src.mkdir()
        dst=root/'out'
        dst.mkdir()
        opts={}
        if name==SELECT:
            scenes=[source]+([secondary] if secondary else [])
            staged=[engine._stage_ascii_raster(f,src,f'scene{i}') for i,f in enumerate(scenes)]
            opts['input_rasters']=[dict(factory='URLRaster',url=f.as_posix()) for f in staged]
        elif name=='OpenChinaRaster':
            for f in source.parent.iterdir():
                if f.is_file() and not f.is_symlink() and f.suffix.lower() in {'.xml','.tif','.tiff','.rpb','.hdr','.dat','.img','.rpc','.gcp','.shp','.dbf','.shx'}:
                    shutil.copyfile(f,src/f.name)
            xml=source.with_suffix('.xml')
            product=src/(xml.name if (src/xml.name).exists() else source.name)
            opts['input_file']=product.as_posix()
        elif name in FOREST:
            if not vector or vector.suffix.lower()!='.rfc':raise ValueError('请提供同波段的 ENVI .rfc 模型')
            file=engine._stage_ascii_raster(source,src,'input')
            model=src/'model.rfc'
            shutil.copyfile(vector,model)
            opts['model_file']=model.as_posix()
            raster=dict(factory='URLRaster',url=file.as_posix())
            if name.endswith('Batch'):
                rasters=[raster]
                if secondary is not None:
                    sec_file=engine._stage_ascii_raster(secondary,src,'input2')
                    rasters.append(dict(factory='URLRaster',url=sec_file.as_posix()))
                opts.update(input_rasters=rasters,output_postfix='_rfc.dat',DISPLAY_RESULT=False)
            else:opts['input_raster']=raster
        elif name in FY:
            if not vector or vector.suffix.lower() not in {'.nc','.hdf','.h5','.hdf5'}:raise ValueError('请选择匹配的风云产品')
            shutil.copyfile(vector,src/vector.name)
            opts['input_file']=(src/vector.name).as_posix()
            if name.endswith('AGRI'):opts['OUTPUT_RASTER_URI']=(dst/'result.dat').as_posix()
            else:opts['output_dir']=dst.as_posix()
        else:
            if not vector or not vector.name.lower().endswith('_mtl.txt'):raise ValueError('请上传 Landsat MTL 和各波段文件')
            for f in vector.parent.iterdir():
                if f.is_file() and not f.is_symlink() and f.suffix.lower() in {'.txt','.tif','.tiff'}:shutil.copyfile(f,src/f.name)
            opts.update(input_files=[(src/vector.name).as_posix()],output_postfix='_nndiffuse.dat',display_result=False,output_dir=dst.as_posix())
        for p in engine._SPECS[name]['params']:
            k=p['name']
            if k not in ('sensor_type','dataset_index','calibrate','export_dataset_type'):continue
            value=params.get(k,p['default'])
            if p.get('required') and value in (None,'',[]):raise ValueError(f'请填写 {k}')
            if k=='export_dataset_type':opts[k]=engine._coerce_array(value,p)
            elif k=='dataset_index':opts[k]=engine._coerce_int(value,p)
            elif k=='calibrate':opts[k]=engine._coerce_bool(value)
            else:opts[k]=engine._coerce_str(value,p)
        inputs=set(src.iterdir())
        def _invoke(task_name, task_opts):
            return subprocess.run([str(engine.ENGINE),'ENVI'],cwd=root,capture_output=True,timeout=180,
                input=json.dumps(dict(taskName=task_name,inputParameters=task_opts)).encode(),
                env=dict(os.environ,TMP=temp,TEMP=temp,IDL_TMPDIR=temp),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        note=None
        substituted_with=None
        original_error=None
        p=_invoke(name,opts)
        if p.returncode and name=='OpenChinaRaster':
            err_txt=(p.stderr or p.stdout).decode('utf8','replace')
            if 'Variable is undefined' in err_txt and (src/source.name).exists():
                fallback_opts=dict(opts,input_file=(src/source.name).as_posix(),sensor_type='Auto Identify')
                p2=_invoke(name,fallback_opts)
                if p2.returncode==0:
                    p=p2
                    note='已改用 Auto Identify 读取原产品主影像'
        if p.returncode and name=='RandomForestClassifyRasterBatch':
            err_txt=(p.stderr or p.stdout).decode('utf8','replace')
            if 'Invalid widget identifier' in err_txt:
                original_error=err_txt.strip()[:240]
                substituted_with='RandomForestClassifyRasterTask'
                note='替代实现：原版批处理依赖桌面 widget，已改用原版 RandomForestClassifyRasterTask 逐景处理'
                rasters=list(opts.get('input_rasters') or [])
                last_p=None
                for idx,r_obj in enumerate(rasters,start=1):
                    single_opts=dict(input_raster=r_obj,model_file=opts['model_file'])
                    last_p=_invoke('RandomForestClassifyRasterTask',single_opts)
                    if last_p.returncode:
                        p=last_p
                        break
                    # Rename output files per scene so multi-scene outputs do not overwrite each other
                    for op in list(root.rglob('*')):
                        if op.is_file() and op not in inputs and not op.is_symlink() and op.suffix.lower() in {'.dat','.img','.hdr','.tiff','.tif'} and not op.name.startswith('scene'):
                            op.rename(op.parent/f'scene{idx}_{op.name}')
                if last_p is not None and last_p.returncode==0:
                    p=last_p
        if p.returncode:raise ValueError((p.stderr or p.stdout).decode('utf8','replace')[:380])
        result=json.loads(p.stdout.decode('utf8','replace')).get('outputParameters',{})
        if not result:raise ValueError('未返回产品信息')
        if name==SELECT:
            refs=result.get('output_rasters',[])
            if len(refs)!=len(staged):raise ValueError('选择的影像数量不匹配')
            selected=[]
            for ref,file,original in zip(refs,staged,scenes):
                if ref.get('factory')!='URLRaster' or Path(ref.get('url','')).resolve()!=file.resolve():
                    raise ValueError('选择结果与输入不匹配')
                with rio.open(file) as ds:
                    ds.read(1,window=((0,1),(0,1)))
                    selected.append(dict(name=original.name,width=ds.width,height=ds.height,bands=ds.count))
            return dict(task=name,summary=f'已按输入顺序选择 {len(selected)} 景影像，仅返回清单，不生成新栅格。',selected=selected)
        files=[]
        shape=[]
        for path in root.rglob('*'):
            if not path.is_file() or path in inputs or path.is_symlink() or path.suffix.lower() not in {'.dat','.img','.hdr','.tiff','.tif'}:continue
            if path.suffix.lower()!='.hdr':
                with rio.open(path) as ds:
                    ds.read(1,window=((0,1),(0,1)))
                    shape.append([ds.width,ds.height,ds.count])
            target=outdir/path.name
            shutil.copyfile(path,target)
            files.append(target)
        if not shape and name!='OpenChinaRaster':raise ValueError('未找到可读取的输出栅格')
        if name=='OpenChinaRaster':
            obj=result.get('OUTPUT_RASTER') or result.get('output_raster')
            if not isinstance(obj,dict) or not obj.get('url'):raise ValueError('没有识别产品')
            path=Path(obj['url'])
            if not path.resolve().is_relative_to(root):raise ValueError('无效的产品路径')
            if path.suffix.lower()=='.xml' and (src/source.name).is_file():
                path=src/source.name
            with rio.open(path) as ds:
                shape.append([ds.width,ds.height,ds.count])
        out=dict(task=name,summary=note or ('原版引擎已读取产品' if name=='OpenChinaRaster' else '扩展处理完成'),dimensions=shape,files=files)
        if substituted_with:
            out['substituted_with']=substituted_with
            out['original_task_error']=original_error
        return out
