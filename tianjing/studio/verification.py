"""Regenerate the local ENVI task report without re-running the engine."""
import csv
from collections import Counter
from pathlib import Path
import engine
import server
import publish_tasks

HERE = Path(__file__).resolve().parent
STATUS = {'passed':'通过','blocked':'受限','failed':'未通过','untested':'未测试','alternative':'替代已测','local_only':'仅本地验证'}

def main():
    definitions = {p.stem:p for p in engine._iter_template_files()}
    sensors = {'ENVIChinaFY3MERSI','ENVIChinaFY3VIRR','ENVIChinaFY4AGRI',
               'NNDiffuseBatchforLandsatDuBatch','RadarBackscatter'}
    for name in sensors:
        local = HERE/'sensor_templates'/(name+'.task')
        if definitions[name].read_bytes() != local.read_bytes():
            raise ValueError(f'{name} 的本机模板版本与副本不一致')
    results = server.inventory_status()['results']
    tasks = [t for t in server.tools()['tasks'] if t['mode'] != 'builtin']
    if len(tasks) != len(definitions) or {t['name'] for t in tasks} != set(definitions):
        raise ValueError('引擎模板与工作台清单不一致')
    rows = []
    for task in tasks:
        name = task['name']
        result = results.get(name,{})
        status = STATUS[result.get('status','untested')]
        if name in publish_tasks.NAMES and status=='通过':status='田镜本地通过'
        note = result.get('detail','')
        if name in sensors and status!='通过':
            note += ' 原版任务定义已核对，缺少匹配产品，原版产品未验证。'
        if name in ('ExtractBandsFromRaster','DiceRasterBySubrects'):
            note += ' 已验证首项虚拟栅格导出。'
        rows.append([status,name,task['display'], '已接入' if task['enabled'] else '桌面端',
                     result.get('seconds',''),note])
    with (HERE/'ENVI逐项实测.csv').open('w',newline='',encoding='utf-8-sig') as f:
        writer=csv.writer(f)
        writer.writerow(['验证结果','模板标识','当前功能','工作台入口','耗时（秒）','记录'])
        writer.writerows(sorted(rows,key=lambda row:(row[0]=='通过',row[1])))
    print(len(rows),Counter(row[0] for row in rows))

if __name__ == '__main__':
    main()
