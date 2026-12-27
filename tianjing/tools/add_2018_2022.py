"""Local-only four-period import. Requires the two user-supplied ENVI pairs."""
import json, os, shutil, tempfile, uuid, zipfile
from pathlib import Path
from import_store import ImportStore
from publish import CODES, publish

ROOT = Path(__file__).resolve().parents[1]
SOURCE = {
    2018: ('分类2018/fenlei.dat', ['耕地','建设用地','大棚','水体'], 'CNFW', 15),
    2022: ('ran_zaosheng5', ['经济作物','水体','非农地表','粮食作物'], 'EWNG', 16),
}


def build(stage):
    session = str(uuid.uuid4())
    store = ImportStore(stage)
    try:
        for year, (file, names, codes, pixel) in SOURCE.items():
            src = ROOT.parent / f'挑战杯{year}' / file
            batch = str(uuid.uuid4())
            for path in (src, src.with_suffix('.hdr')):
                with path.open('rb') as stream:
                    store.upload(session, batch, path.name, stream, path.stat().st_size)
            opts = dict(kind='classification', year=year, authorized=True)
            info = store.action('preflight', dict(session=session, batch=batch, options=opts))['info']
            classes = info['classes']
            if [(c['code'],c['name']) for c in classes] != list(enumerate(names,1)) or info['coverage']['status']!='full':
                raise ValueError(f'{year} 分类表或覆盖范围已变更')
            item = store.action('save', dict(session=session, batch=batch, permanent=True, copyAuthorized=True))['item']
            mapping = {str(i):c for i,c in enumerate(codes,1)}
            result = publish(store, stage, dict(session=session, id=item['id'], mapping=mapping))
            raw = src.read_bytes()
            for i,code in enumerate(codes,1):
                if result['areas'][CODES.index(code)] != raw.count(i)*pixel**2:
                    raise ValueError('分类面积复核失败')
            print(year,result)
    finally:
        store.action('clear', dict(session=session))
        store.close()
    with zipfile.ZipFile(stage/'analysis.zip') as z:
        s = json.loads(z.read('summary.json'))
        if z.testzip() or [p['year'] for p in s['periods']] != [2016,2018,2022,2024] or len(s['pairs']) != 6:
            raise ValueError('四期包校验失败')
        for pair in s['pairs'].values():
            if sum(map(sum,pair['matrix']))!=pair['common'] or sum(b[3] for b in pair['bins'])!=pair['changed']:
                raise ValueError('跨期矩阵校验失败')


def main():
    targets = [ROOT/'.local-imagery', ROOT/'studio'/'data']
    permanent = Path('projects/rongcheng/permanent')
    manifest = permanent/'manifest.json'
    original = {d:(d/manifest).read_bytes() for d in targets}
    for d in targets:
        if (d/'analysis.zip').exists() or json.loads(original[d])['items']:
            raise ValueError('检测到已有自定义数据，请在工作台手动合并')
    with tempfile.TemporaryDirectory(dir=ROOT/'.local-imagery') as tmp:
        stage = Path(tmp)
        for file in ('monitor.zip','county.geojson'):
            if (targets[0]/file).read_bytes() != (targets[1]/file).read_bytes():
                raise ValueError('两个工作台的原始资料不一致')
            shutil.copyfile(targets[0]/file,stage/file)
        build(stage)
        for d in targets:
            if (d/manifest).read_bytes()!=original[d] or (d/'analysis.zip').exists():
                raise ValueError('工作台数据已变化')
            backup = d/'backup-before-2018-2022'
            backup.mkdir()
            shutil.copy2(d/manifest,backup/'manifest.json')
            for item in (stage/permanent/'items').iterdir():
                shutil.copytree(item,d/permanent/'items'/item.name)
            for path in (manifest,Path('analysis.zip')):
                temp = d/(path.name+'.2018-2022.tmp')
                shutil.copy2(stage/path,temp)
                os.replace(temp,d/path)
            print('Installed',d)


if __name__ == '__main__':
    main()
