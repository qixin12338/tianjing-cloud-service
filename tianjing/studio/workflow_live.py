"""Resumable ENVI integration checks. Only use copies of installed example data."""
import json, sys, time, tempfile
from pathlib import Path
import workflow_tasks as w

LOG=Path(__file__).with_name('workflow_live.json')
def main():
    results=json.loads(LOG.read_text('utf8')) if LOG.exists() else {}
    selected=set(sys.argv[1:]) or w.ALLOWED
    data=w.engine.BASE/'data'
    with tempfile.TemporaryDirectory(prefix='tj_cases_') as tmp:
        root=Path(tmp)
        for names in [sorted(w.ROI),sorted(w.MATCH),sorted(w.TRAIN|w.OTHER)]:
            base=root/names[0]
            base.mkdir()
            pipeline=w.Pipeline(base,data/'qb_boulder_msi',data/'qb_boulder_msi',data/'qb_boulder_roi.xml')
            for name in names:
                if name not in selected or (not sys.argv[1:] and results.get(name,{}).get('status')=='passed'):continue
                start=time.monotonic()
                try:
                    opts={p['name']:p['default'] for t in w.catalog() if t['name']==name for p in t['schema'] if 'default' in p}
                    if name=='GenerateContourLines':opts['LEVELS']=[200,300,400,500]
                    if name in ('CreateSVMClassifier','CreateSoftmaxRegressionClassifier'):opts['CLASS_NAMES']=['A','B','C']
                    out=base/name
                    out.mkdir()
                    report=pipeline.export(name,opts,out)
                    if not report['outputs']:raise ValueError('没有可读输出')
                    detail=str(list(report['outputs']))+' '+str([(p.suffix,p.stat().st_size) for p in report['files']][:8])
                    status='passed'
                except Exception as exc:
                    status='failed'
                    detail=type(exc).__name__+' '+str(exc)[:450]
                results[name]=dict(status=status,detail=detail,seconds=round(time.monotonic()-start,2))
                tmpfile=LOG.with_suffix('.tmp')
                tmpfile.write_text(json.dumps(results,ensure_ascii=False,indent=2),'utf8')
                tmpfile.replace(LOG)
                print(name,status,detail[:170],flush=True)
if __name__=='__main__':main()
