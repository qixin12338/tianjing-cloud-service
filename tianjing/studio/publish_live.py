"""Exercise local publication on a temporary project, including a full service restart."""
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote
import json, tempfile, threading, time, uuid, io
import numpy as np
import rasterio as rio
from PIL import Image
import server, publish_tasks

@contextmanager
def client(root):
    with server.serve(0,root) as srv:
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        def request(body=None,path='/studio/results',status=200,headers=None):
            conn=HTTPConnection('127.0.0.1',srv.server_port,timeout=25)
            h={'Origin':f'http://127.0.0.1:{srv.server_port}','X-Studio':'1',**(headers or {})}
            try:
                conn.request('GET' if body is None else 'POST',path,json.dumps(body).encode() if isinstance(body,dict) else body,h)
                r=conn.getresponse()
                raw=r.read()
                assert r.status==status,(path,r.status,raw[:250])
                return json.loads(raw) if 'application/json' in r.getheader('Content-Type','') else raw
            finally:conn.close()
        try:yield request
        finally:srv.shutdown()

def main():
    t=time.monotonic()
    with tempfile.TemporaryDirectory(dir=server.HERE) as tmp:
        root=Path(tmp)
        raster=root/'example.tif'
        with rio.open(raster,'w',driver='GTiff',crs=4326,transform=rio.transform.from_bounds(115,38,117,40,32,32),count=1,width=32,height=32,dtype='uint16') as dst:
            dst.write(np.arange(1024,dtype='uint16').reshape(32,32),1)
        geo=dict(type='FeatureCollection',features=[dict(type='Feature',properties={'名称':'地块'},geometry=dict(type='Point',coordinates=[116,39]))])
        payload=dict(action='publish',title='容城实测',year=2024)
        with client(root) as api:
            def upload(name,blob):
                return api(blob,'/studio/aux',headers={'X-Aux-Name':quote(name),'X-Aux-Group':str(uuid.uuid4())})['auxId']
            vk=upload('中文.geojson',json.dumps(geo,ensure_ascii=False).encode())
            rk=upload('result.tif',raster.read_bytes())
            api(dict(payload,kind='vector',vectorAuxId=vk,sourceAuxId=rk),status=400)
            api(dict(payload,kind='asset',artifactId=rk),status=400)
            api(dict(payload,kind='asset',sourceAuxId=rk),status=403,headers={'Origin':'https://invalid.example'})
            raster_id=api(dict(payload,kind='raster',sourceAuxId=rk))['item']['id']
            vector_id=api(dict(payload,kind='vector',vectorAuxId=vk))['item']['id']
            asset_id=api(dict(payload,kind='asset',sourceAuxId=rk))['item']['id']
            assert len({raster_id,vector_id,asset_id})==3
        with client(root) as api:
            assert len(api(dict(action='list'))['items'])==3
            assert api(dict(action='download',id=asset_id))==raster.read_bytes()
            url=f'/studio/layers/{vector_id}/layer.geojson'
            assert json.loads(api(path=url))['features'][0]['properties']['名称']=='地块'
            api(path=url,status=403,headers={'Sec-Fetch-Site':'cross-site'})
            tile=f'/studio/layers/{raster_id}/6/52/24.png'
            with Image.open(io.BytesIO(api(path=tile))) as im:
                assert im.size==(256,256) and im.getbbox()
            api(dict(action='visibility',id=raster_id,visible=False))
            api(path=tile,status=404)
            api(dict(action='withdraw',id=vector_id))
            api(path=url,status=404)
            api(dict(action='download',id=vector_id),status=400)
            api(dict(action='restore',id=vector_id))
            api(path=url)
            api(dict(action='download',id='../x'),status=400)
    report={k:dict(status='passed',detail='田镜本地发布与重启回读通过 · '+v,seconds=round(time.monotonic()-t,2)) for k,v in zip(
        (publish_tasks.RASTER,publish_tasks.VECTOR,publish_tasks.ASSET),
        ('GeoTIFF、瓦片与隐藏','GeoJSON、中文属性、撤下与恢复','文件下载逐字节一致'))}
    (server.HERE/'publish_live.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    print('LOCAL RESULTS PASS')

if __name__=='__main__':main()
