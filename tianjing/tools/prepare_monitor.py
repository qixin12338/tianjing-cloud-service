"""Build a local-only, atomic raster release from the reviewed ENVI products."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile
import xml.etree.ElementTree as ET

import numpy as np
import rasterio as rio
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import Window
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
# Order is grain, non-agricultural surfaces, facilities, water.
SOURCES = [
    (2016, '随机/s', '裁剪/caijian', 15,
     ['主粮（冬小麦）', '非农地表（建筑裸地，道路）', '大棚', '水体'], [1, 2, 3, 4]),
    (2024, '分类/fenlei', '预处理/caijian.tif', 16,
     ['ROI #设施农业', 'ROI #水体', 'ROI #非农地表', 'ROI #主粮'], [3, 4, 2, 1]),
]
PALETTE = ['#eec04c', '#ce6855', '#9971cc', '#318aca']


def sample_check(folder):
    """Compare saved workbook totals with rows. No assumption about reference label quality."""
    files = list(folder.glob('监督分类结果精度评价*.xlsx'))
    if len(files) != 1:
        return None
    try:
        with zipfile.ZipFile(files[0]) as book:
            sheet, records = [ET.fromstring(book.read(f'xl/worksheets/sheet{i}.xml')) for i in (1,2)]
            strings = [''.join(si.itertext()) for si in ET.fromstring(book.read('xl/sharedStrings.xml'))]
        def cells(page):
            result = {}
            for cell in page.iterfind('.//{*}c'):
                value = cell.findtext('{*}v')
                if value:
                    result[cell.get('r')] = strings[int(value)] if cell.get('t') == 's' else value
            return result
        table, detail = cells(sheet), cells(records)
        saved = int(table['G7'])
        pairs = [(detail['C'+k[1:]], detail[k]) for k in detail
                 if k.startswith('B') and k != 'B1' and 'C'+k[1:] in detail]
        result = dict(pairs=len(pairs), saved=saved)
        if [detail['B1'], detail['C1'], table['A3'], table['C1']] != ['分类类型','实际类型','实际','预测']:
            return result
        codes = 'zfds' if folder.name == '随机' else '1234'
        expected = np.zeros((4,4), dtype=int)
        for actual, predicted in pairs:
            if actual not in codes or predicted not in codes:
                return result
            expected[codes.index(actual), codes.index(predicted)] += 1
        matrix = np.array([[int(table[c+str(i)]) for c in 'CDEF'] for i in range(3,7)])
        result['direction'] = ('match' if np.array_equal(expected, matrix) else
                               'transpose' if np.array_equal(expected.T, matrix) else 'different')
        return result
    except (OSError, AttributeError, ValueError, KeyError, IndexError, ET.ParseError, zipfile.BadZipFile):
        return None


def read_source(config):
    year, product, scene, size, names, codes = config
    base = ROOT.parent / f'挑战杯{year}'
    path = base / product
    header = path.with_suffix('.hdr').read_text('gb18030')
    entries = re.search(r'class names\s*=\s*\{([^}]+)\}', header, re.I)
    if not entries or [s.strip() for s in entries[1].split(',')] != ['Unclassified', *names]:
        raise ValueError(f'{year} 分类字典变化，请复核')
    with rio.open(path) as src, rio.open(base / scene) as rgb:
        if (src.crs != rio.CRS.from_epsg(32650) or src.count != 1 or src.nodata != 0
                or src.dtypes[0] != 'uint8' or src.transform.a != size or src.transform.e != -size
                or src.transform.b or src.transform.d or rgb.crs != src.crs or rgb.count < 3
                or rgb.shape != src.shape or rgb.transform != src.transform):
            raise ValueError(f'{year} 栅格网格或数据类型异常')
        raw = np.memmap(path, dtype='uint8', mode='r', shape=src.shape)
        if path.stat().st_size != raw.size or raw.max() > 4 or not raw.any():
            raise ValueError(f'{year} 分类值或文件大小异常')
        ys, xs = (np.flatnonzero(raw.any(axis=i)) for i in (1, 0))
        win = Window(int(xs[0]), int(ys[0]), int(np.ptp(xs))+1, int(np.ptp(ys))+1)
        a = np.array([0, *codes], dtype='uint8')[src.read(1, window=win)]
        tr = src.window_transform(win)
        image = rgb.read([3, 2, 1], window=win)
        valid = a != 0
        channels = []
        for band in image:
            low, high = np.percentile(band[valid], [2, 98])
            if high <= low:
                raise ValueError(f'{year} 影像动态范围异常')
            channels.append(np.clip((band.astype(float)-low)*255/(high-low), 0, 255).astype('uint8'))
        counts = np.bincount(a.ravel(), minlength=5)[1:]
        info = dict(year=year, pixel=size, areas=(counts*size**2).tolist(),
                    total=int(valid.sum())*size**2, source=product, image=scene,
                    names=names, codes=codes, samples=sample_check(path.parent), sha256=hashlib.sha256(raw).hexdigest())
        del raw
        return info, a, tr, channels


def transition(old, new, pixel):
    common = (old > 0) & (new > 0)
    if not common.any():
        raise ValueError('缺少共同有效像元')
    matrix = np.bincount((old[common]-1)*4 + new[common]-1, minlength=16).reshape(4, 4)*pixel**2
    for axis, band in [(1, old), (0, new)]:
        if not np.array_equal(matrix.sum(axis), np.bincount(band[common], minlength=5)[1:]*pixel**2):
            raise ValueError('转移面积不守恒')
    changed = common & (old != new)
    return dict(matrix=matrix.tolist(), common=int(matrix.sum()), changed=int(changed.sum())*pixel**2,
                pixel=pixel), common, changed


def render(z, name, channels, transform, crs=32650):
    h, w = channels[0].shape
    bounds = rio.transform.array_bounds(h, w, transform)
    merc = transform_bounds(crs, 3857, *bounds)
    target = rio.transform.from_bounds(*merc, w, h)
    rgba = np.zeros((h, w, 4), dtype='uint8')
    for i, band in enumerate(channels):
        reproject(band, rgba[:, :, i], src_transform=transform, src_crs=crs,
                  dst_transform=target, dst_crs=3857,
                  resampling=rio.enums.Resampling.bilinear if name.endswith('-rgb') and i < 3
                  else rio.enums.Resampling.nearest)
    with z.open(name+'.png', 'w') as f:
        Image.fromarray(rgba).save(f, format='PNG', compress_level=2)
    return transform_bounds(3857, 4326, *merc)


def registration(old_image, new_image, old, new):
    """Estimate relative displacement by phase correlation, never alter published coordinates."""
    from collections import Counter
    taper = np.outer(np.hanning(256), np.hanning(256))
    def spectrum(tile):
        values = np.clip(tile, *np.percentile(tile, [2, 98]))
        return np.fft.fft2((values-values.mean())*taper)

    offsets = []
    tested = 0
    for y in range(100, new.shape[0]-255, 160):
        for x in range(100, new.shape[1]-255, 160):
            rows, cols = slice(y,y+256), slice(x,x+256)
            if not (old[rows,cols].all() and new[rows,cols].all()):
                continue
            tested += 1
            f = spectrum(new_image[rows,cols])*np.conj(spectrum(old_image[rows,cols]))
            corr = np.fft.fftshift(np.fft.ifft2(f/(np.abs(f)+1e-9))).real
            if corr.max() > 10*corr.std():
                offsets.append(tuple(int(v)-128 for v in np.unravel_index(corr.argmax(), corr.shape)))
    if not offsets:
        return None
    (dy,dx), votes = Counter(offsets).most_common(1)[0]
    if votes < 4 or votes*2 <= tested:
        return None
    moved = np.zeros_like(old)
    h,w = old.shape
    moved[max(dy,0):h+min(dy,0),max(dx,0):w+min(dx,0)] = old[max(-dy,0):h-max(dy,0),max(-dx,0):w-max(dx,0)]
    mask = (old>0)&(moved>0)&(new>0)
    if not mask.any():
        return None
    return dict(rows=dy, cols=dx, votes=votes, tested=tested, cells=int(mask.sum()),
                before=int((old[mask]!=new[mask]).sum()), trial=int((moved[mask]!=new[mask]).sum()))


def patch_metrics(mask, size):
    from rasterio.features import shapes
    # Four-neighbour connectivity. Count each boundary pixel edge once.
    count = sum(1 for _ in shapes(mask.astype('uint8'), mask=mask, connectivity=4))
    padded = np.pad(mask, 1)
    edges = sum(np.count_nonzero(np.diff(padded, axis=i)) for i in [0,1])
    return dict(count=count, edge=int(edges)*size)


def heat_cells(old, new, tr):
    from rasterio.warp import transform
    # Group changes by direction and 32x32 window. Totals remain exact.
    y,x = np.where((old>0)&(new>0)&(old!=new))
    if not len(y):
        return []
    ids = ((y//32)*1000+x//32)*16+(old[y,x]-1)*4+new[y,x]-1
    unique, inverse, counts = np.unique(ids, return_inverse=True, return_counts=True)
    cols = np.bincount(inverse, weights=x)/counts + .5
    rows = np.bincount(inverse, weights=y)/counts + .5
    lon,lat = transform(32650,4326,tr.c+cols*tr.a,tr.f+rows*tr.e)
    return [[int(i%16),round(u,6),round(v,6),int(n)*256] for i,u,v,n in zip(unique,lon,lat,counts)]


def county_ring(year):
    import geopandas as gpd
    path = ROOT.parent / f'挑战杯{year}' / ('shp/县.shp' if year == 2016 else 'China counties/容城县.shp')
    shapes = gpd.read_file(path, columns=[]).to_crs(4326)
    if len(shapes)!=1:
        raise ValueError('县界要素数量错误')
    shape = shapes.geometry.iloc[0]
    if shape.geom_type!='Polygon' or not shape.is_valid or shape.interiors or not (115.7<shape.centroid.x<116.1 and 38.9<shape.centroid.y<39.2):
        raise ValueError('容城县范围或几何有误')
    return list(shape.exterior.coords)


def build(z):
    periods = []
    colors = np.array([[0, 0, 0, 0]]+[[*bytes.fromhex(c[1:]), 255] for c in PALETTE], 'uint8')
    for config in SOURCES:
        info, a, tr, channels = read_source(config)
        info['ring'] = county_ring(info['year'])
        info['grain'] = patch_metrics(a==1, info['pixel'])
        info['facility'] = patch_metrics(a==3, info['pixel'])
        year = str(info['year'])
        info['grid'] = list(tr)[:6]
        info['crs'] = 'EPSG:32650'
        info['rgb'] = True
        with z.open(year+'.npy','w') as out:
            np.lib.format.write_array(out,a,allow_pickle=False)
        info['bounds'] = render(z, year, colors[a].transpose(2, 0, 1), tr)
        render(z, year+'-rgb', [*channels, (a > 0).astype('uint8')*255], tr)
        periods.append(info)
        if len(periods) == 1:
            old, old_tr, old_image = a, tr, channels[0]
    aligned = np.zeros_like(a)
    reproject(old, aligned, src_transform=old_tr, src_crs=32650, dst_transform=tr,
              dst_crs=32650, resampling=rio.enums.Resampling.nearest)
    old_red = np.zeros_like(a)
    reproject(old_image, old_red, src_transform=old_tr, src_crs=32650, dst_transform=tr,
              dst_crs=32650, resampling=rio.enums.Resampling.nearest)
    comparison, common, changed = transition(aligned, a, info['pixel'])
    # Include the complete old footprint, even beyond the new valid bounding box.
    west, south, east, north = rio.transform.array_bounds(*old.shape, old_tr)
    win = rio.windows.from_bounds(west, south, east, north, tr)
    full = np.zeros((int(np.ceil(win.height))+2, int(np.ceil(win.width))+2), dtype='uint8')
    full_tr = tr * rio.Affine.translation(int(np.floor(win.col_off)),int(np.floor(win.row_off)))
    reproject(old, full, src_transform=old_tr, src_crs=32650, dst_transform=full_tr,
              dst_crs=32650, resampling=rio.enums.Resampling.nearest)
    comparison['excluded'] = [int(np.count_nonzero(full))*info['pixel']**2-comparison['common'],
                              info['total']-comparison['common']]
    comparison['bins'] = heat_cells(aligned,a,tr)
    if sum(item[3] for item in comparison['bins']) != comparison['changed']:
        raise ValueError('热力图汇总面积不一致')
    # Heat intensity is changed fraction in a 21x21 pixel moving window.
    def moving(b):
        s = np.pad(b.astype('int32'), ((11, 10), (11, 10))).cumsum(0).cumsum(1)
        return s[21:, 21:] - s[:-21, 21:] - s[21:, :-21] + s[:-21, :-21]
    count = moving(common)
    ratio = moving(changed) / np.maximum(1, count)
    heat = np.array([[31, 108, 157], [32, 169, 156], [248, 211, 83], [240, 138, 52], [201, 56, 48]], 'uint8')
    render(z, 'heat', [*heat[np.minimum((ratio*5).astype(int), 4)].transpose(2, 0, 1),
                       (common & (count >= 221)).astype('uint8')*255], tr)
    diff = np.where(common, np.where(changed, 2, 1), 0)
    render(z, 'change', np.array([[0,0,0,0],[66,112,117,255],[255,151,51,255]], 'uint8')[diff].transpose(2,0,1), tr)
    result = dict(periods=periods, colors=PALETTE, comparison=comparison,
                  registration=registration(old_red, channels[0], aligned, a))
    z.writestr('summary.json', json.dumps(result, ensure_ascii=False))
    return result


def main():
    out = ROOT / '.local-imagery' / 'monitor.zip'
    out.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as tmp:
        path = Path(tmp.name)
    try:
        with zipfile.ZipFile(path, 'w') as z:
            result = build(z)
        os.replace(path, out)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
