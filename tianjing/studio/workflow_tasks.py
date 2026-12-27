"""ENVI workflows with engine-created intermediate objects and isolated inputs."""
import json, os, re, shutil, subprocess, tempfile
from pathlib import Path
import xml.etree.ElementTree as ET
import rasterio as rio
import engine

TRAIN = set("CreateIterativeTrainer CreateGradientDescentTrainer CreateSVMClassifier CreateSoftmaxRegressionClassifier".split())
ROI = set("ExtractExamplesFromRaster ShuffleExamples SplitExamples ApplyGainOffsetToExamples TrainClassifier ClassifyRaster EvaluateClassifier CalculateConfusionMatrixFromRaster".split())
MATCH = set("GenerateTiePointsByCrossCorrelation GenerateTiePointsByMutualInformation FilterTiePointsByGlobalTransform FilterTiePointsByFundamentalMatrix FilterTiePointsByPushbroomModel ImageToImageRegistration".split())
OTHER = set("ExtractRasterFromFile GenerateFilename GenerateContourLines QueryTaskCatalog QueryTask QueryAllTasks FileSearchDuBatch ExportColorSlices ExportRasterToCADRG".split())
ALLOWED = TRAIN | ROI | MATCH | OTHER
OUTPUTS = {'.epo','.dat','.hdr','.shp','.prj','.shx','.dbf','.cpg','.pts','.dsr','.tif','.tiff','.xml','.json'}

def catalog():
    tasks=[]
    for name in sorted(ALLOWED & engine._SPECS.keys()):
        spec=engine._SPECS[name]
        schema=[]
        if name in MATCH:
            schema.append(dict(name='SECOND',type='secondary_raster',label='第二景影像',required=True))
        if name in ROI:
            schema.append(dict(name='ROI',type='vector_file',label='ENVI 多类别 ROI XML',required=True))
        for p in spec['params']:
            if p['direction']!='input' or p['hidden'] or p['type_norm'] not in engine._USER_VALUE_TYPES:
                continue
            if name in ('FileSearchDuBatch','ExportColorSlices','GenerateFilename') or p['name'] in {'THETA','INPUT_GAIN','INPUT_OFFSET','EXTERNAL_TYPE'}:
                continue
            item=engine._ui_schema_entry(p)
            k=p['name']
            if k=='TASK_NAME':
                item.update(type='select',options=sorted(engine._SPECS),default='MedianFilter')
            elif k=='NATTRIBUTES':item['default']=4
            elif k=='NCLASSES':item['default']=3
            elif k=='CLASS_NAMES':item['default']=['A','B','C']
            elif k=='LEVELS':item['default']=[100,200,300]
            schema.append(item)
        if name=='ExportColorSlices':
            schema=[dict(name='LEVELS',label='色阶分界点',type='number_list',default=[0,100,200,300])]
        description=spec['meta'].get('description','')
        if name in ROI:description='按上传的多类 ROI 从当前影像提取样本。训练和分类使用本轮新建的 SVM。评价使用同源样本，仅供流程自检。'+description
        if name in MATCH and name.startswith(('Filter','Image')):description='先以两幅输入影像自动生成互相关连接点。'+description
        tasks.append(dict(name=name,display=spec['meta'].get('display_name',name),schema=schema,
                          category='ENVI 工作流',mode='envi_report',enabled=True,description=description))
    return tasks

def invoke(root,name,params):
    if name not in ALLOWED | {'ExtractROIsFromFile'}:raise ValueError('无效的工作流节点')
    env=dict(os.environ,TEMP=str(root),TMP=str(root),IDL_TMPDIR=str(root))
    proc=subprocess.run([str(engine.ENGINE),'ENVI'],input=json.dumps(dict(taskName=name,inputParameters=params),allow_nan=False).encode(),
                        env=env,capture_output=True,cwd=root,timeout=120,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    raw=proc.stdout.decode('utf8','replace').strip()
    if proc.returncode:
        raise ValueError(name+' '+(proc.stderr.decode('utf8','replace').strip() or raw)[:450])
    payload=json.loads(raw)
    result=payload.get('outputParameters',{})
    if not isinstance(result,dict):raise ValueError(name+' 返回格式异常')
    return result

def clean(params,name):
    opts={}
    specs={p['name']:p for p in engine._SPECS[name]['params']}
    visible={p['name'] for t in catalog() if t['name']==name for p in t['schema']}
    for k,v in params.items():
        if k not in visible or k in ('ROI','SECOND'):raise ValueError('未知字段 '+k)
        if k=='TASK_NAME' and v not in engine._SPECS:raise ValueError('无效模板')
        if name=='ExportColorSlices':
            if not isinstance(v,list) or not 2<=len(v)<=256:raise ValueError('色阶数量不正确')
            opts[k]=list(map(float,v))
            continue
        p=specs[k]
        typ=p['type_norm']
        if typ in engine._ARRAY_TYPES: value=engine._coerce_array(v,p)
        elif typ in engine._INT_TYPES: value=engine._coerce_int(v,p)
        elif typ in engine._FLOAT_TYPES: value=engine._coerce_float(v,p)
        elif typ in engine._BOOL_TYPES: value=engine._coerce_bool(v)
        else:value=engine._coerce_str(v,p)
        if k in ('NATTRIBUTES','NCLASSES','REQUESTED_NUMBER_OF_TIEPOINTS','MAXIMUM_ITERATIONS') and not 1<=value<=4096:
            raise ValueError('数量超出允许范围')
        opts[k]=value
    return opts

def stage(src,root,stem):
    directory=root/stem
    directory.mkdir()
    return engine._stage_ascii_raster(Path(src),directory,stem)

class Pipeline:
    def __init__(self,root,source,secondary=None,vector=None):
        self.root=root
        self.src=stage(source,root,'primary')
        self.first=dict(factory='URLRaster',url=self.src.as_posix())
        self.second=dict(factory='URLRaster',url=stage(secondary,root,'second').as_posix()) if secondary else None
        self.vector=vector
        self.cache={}

    def run(self,name,params=None):
        if name in self.cache:return self.cache[name]
        opts=clean(params or {},name) if name in ALLOWED else {}
        if name in MATCH:
            if not self.second: raise ValueError('请添加第二景影像')
            if name.startswith('Generate'):
                opts.update(INPUT_RASTER1=self.first,INPUT_RASTER2=self.second)
            else:
                opts['INPUT_TIEPOINTS']=self.run('GenerateTiePointsByCrossCorrelation')['OUTPUT_TIEPOINTS']
        if name in ROI:
            if not self.vector or self.vector.suffix.lower()!='.xml':raise ValueError('需要 ENVI ROI XML')
            if 'rois' not in self.cache:
                doc=ET.parse(self.vector)
                regions=doc.findall('.//Region')
                if not 2<=len(regions)<=256:raise ValueError('请选择含 2 至 256 个类别的 ROI 文件')
                self.names=[r.get('name') or str(i+1) for i,r in enumerate(regions)]
                shutil.copyfile(self.vector,self.root/'regions.xml')
                self.cache['rois']=invoke(self.root,'ExtractROIsFromFile',dict(INPUT_URI=(self.root/'regions.xml').as_posix()))['OUTPUT_ROIS']
            if name in ('ExtractExamplesFromRaster','CalculateConfusionMatrixFromRaster'):
                opts.update(INPUT_RASTER=self.first,INPUT_ROIS=self.cache['rois'])
            elif name in ('ShuffleExamples','SplitExamples','ApplyGainOffsetToExamples'):
                opts['INPUT_EXAMPLES']=self.run('ExtractExamplesFromRaster')['OUTPUT_EXAMPLES']
            elif name=='TrainClassifier':
                with rio.open(self.src) as ds:count=ds.count
                opts.update(EXAMPLES=self.run('ExtractExamplesFromRaster')['OUTPUT_EXAMPLES'],
                            TRAINER=self.run('CreateIterativeTrainer')['OUTPUT_TRAINER'],
                            CLASSIFIER=self.run('CreateSVMClassifier',dict(NATTRIBUTES=count,NCLASSES=len(self.names),CLASS_NAMES=self.names))['OUTPUT_CLASSIFIER'])
            else:
                opts['CLASSIFIER']=self.run('TrainClassifier')['TRAINED_CLASSIFIER']
                if name=='ClassifyRaster':opts['INPUT_RASTER']=self.first
                else:opts['EXAMPLES']=self.run('ExtractExamplesFromRaster')['OUTPUT_EXAMPLES']
        if name=='ExtractRasterFromFile':opts['INPUT_URI']=self.src.as_posix()
        if name=='GenerateContourLines':opts['INPUT_RASTER']=self.first
        if name=='GenerateFilename':opts.update(DIRECTORY=self.root.as_posix(),PREFIX='TJ_',EXTENSION='dat')
        if name=='FileSearchDuBatch':opts.update(input_dir=self.src.parent.as_posix(),pattern='*',encoding='ANSI',only_root=True,check_results=False)
        if name=='ExportRasterToCADRG':
            folder=self.root/'cadrg'
            folder.mkdir()
            opts.update(INPUT_RASTER=self.first,OUTPUT_DIRECTORY=folder.as_posix())
        if name=='ExportColorSlices':
            levels=opts.pop('LEVELS')
            if any(a>=b for a,b in zip(levels,levels[1:])):raise ValueError('色阶分界点必须递增')
            opts.update(COLORS=[[int(255*i/(len(levels)-1)),140,200] for i in range(len(levels)-1)],
                        RANGES=[list(pair) for pair in zip(levels,levels[1:])],OUTPUT_DSR_URI=(self.root/'slices.dsr').as_posix())
        result=invoke(self.root,name,opts)
        if name=='ExportColorSlices' and (self.root/'slices.dsr').is_file():result['file']='slices.dsr'
        if not result or not any(v is not None and v!=[] and v!={} for v in result.values()):
            raise ValueError('引擎未返回有效结果')
        self.cache[name]=result
        return result

    def export(self,name,params,outdir):
        result=self.run(name,params)
        files=set()
        def simplify(value):
            if isinstance(value,list):return [simplify(v) for v in value]
            if isinstance(value,dict):return {k:simplify(v) for k,v in value.items() if k!='auxiliary_url'}
            if isinstance(value,str) and (':' in value or '/' in value or '\\' in value):
                file=Path(value)
                if file.is_absolute():
                    if file.parent==self.root and file.is_file() and file.suffix.lower() in OUTPUTS:
                        files.update(f for f in self.root.glob(file.stem+'.*') if f.suffix.lower() in OUTPUTS)
                    return file.name
            return value
        report=simplify(result)
        if name=='ExportColorSlices':files.add(self.root/'slices.dsr')
        if name=='ExportRasterToCADRG':files.update(f for f in (self.root/'cadrg').rglob('*') if f.is_file())
        output=[]
        for f in sorted(files):
            if f.is_symlink() or not f.resolve().is_relative_to(self.root) or not f.stat().st_size:continue
            dest=outdir/f.name
            shutil.copyfile(f,dest)
            output.append(dest)
        if name in TRAIN | ROI | MATCH | {'GenerateContourLines','ExportColorSlices','ExportRasterToCADRG'} and not output:
            raise ValueError('原版引擎未生成独立成果')
        if name in ('ClassifyRaster','ImageToImageRegistration'):
            with rio.open(next(p for p in output if p.suffix.lower() in {'.dat','.tif'})) as ds:
                ds.read(1,window=((0,1),(0,1)))
                report['shape']=[ds.width,ds.height,ds.count]
        if name=='GenerateContourLines':
            import pyogrio
            info=pyogrio.read_info(next(p for p in output if p.suffix.lower()=='.shp'))
            if not info['features']:raise ValueError('未生成等值线，请调整分级值')
            report['features']=info['features']
        return dict(task=name,summary=f'{name} 完成，生成 {len(output)} 个文件',outputs=report,files=output)

def execute(name,source,outdir,params,secondary=None,vector=None):
    if name not in ALLOWED:raise ValueError('不支持该工作流')
    with tempfile.TemporaryDirectory(prefix='tj_work_') as tmp:
        return Pipeline(Path(tmp),source,secondary,vector).export(name,params,outdir)
