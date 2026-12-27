"""Verify that each built-in output opens as a raster before publishing test status."""
from pathlib import Path
from unittest.mock import patch
import json,time,unittest
import rasterio as rio
import algorithms,algorithms_test

def main():
    results={}
    run=algorithms.run_builtin
    def check(name,*args,**kwargs):
        start=time.monotonic()
        path,meta=run(name,*args,**kwargs)
        with rio.open(path) as ds:
            if not ds.width or not ds.height or not ds.count:raise ValueError(name)
            ds.read(1,window=((0,1),(0,1)))
        record=results.setdefault(name,dict(status='passed',cases=0,seconds=0))
        record['cases']+=1
        record['detail']=f"内置算法 {record['cases']} 组样例完成并读回栅格"
        record['seconds']=round(record['seconds']+time.monotonic()-start,4)
        return path,meta
    with patch.object(algorithms,'run_builtin',check):
        suite=unittest.TestSuite([algorithms_test.AlgorithmsTest('test_all_18_builtin_algorithms')])
        if not unittest.TextTestRunner().run(suite).wasSuccessful() or len(results)!=18:
            raise SystemExit(1)
    Path(__file__).with_name('builtin_live.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),'utf8')

if __name__=='__main__':main()
