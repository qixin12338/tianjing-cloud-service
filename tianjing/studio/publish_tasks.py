"""Local actions replace all three external destinations. IDs retain old saved favorites."""
RASTER='RegisterRasterWithGeoServer'
VECTOR='RegisterVectorWithGeoServer'
ASSET='UploadVectorToArcGISPortal'
NAMES={
    RASTER: ('发布到田镜影像图层','发布当前影像或计算结果，在地图成果库查看和定位。'),
    VECTOR: ('发布到田镜矢量图层','导入带坐标系的矢量数据，在地图上叠加点、线或面。'),
    ASSET: ('发布到田镜项目成果库','将成果独立保存在本机容城项目中，可重新下载。'),
}

def catalog():
    for name,(title,note) in NAMES.items():
        yield dict(name=name,enabled=True,display=title,mode='envi_report',schema=[],description=note)

def execute(*args,**kwargs):
    raise ValueError('请在田镜成果发布面板中确认名称、年份和发布对象')
