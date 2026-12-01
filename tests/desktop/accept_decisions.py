"""Exercise 2,000 sequential human review commits over HTTP in a fresh synthetic project."""
import argparse
import http.client
import json
import math
import statistics
import tempfile
import time
from pathlib import Path

from deepseek_screening.common import write
from literature_screen.desktop_server import DesktopServer
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace
from m2_samples import workbook


def latency(times):
    return {"median_ms":round(statistics.median(times),2),"p95_ms":round(sorted(times)[math.ceil(.95*len(times))-1],2),
            "max_ms":round(max(times),2)}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("workspace",type=Path)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="LS-m3-load-") as tmp:
        desktop=DesktopWorkspace(Path(tmp)/"profile/pointer.json")
        desktop.onboard({"workspace_dir":str(args.workspace.resolve())})
        with DesktopServer(desktop) as server:
            reg=server.api.project_api.registry()
            ws=reg.workspace(reg.create("两千篇合成裁决验证","multi-rct-v1")["project_id"])
            inputs=ws.directory("inputs/验收样本")
            count=2000
            path=workbook(inputs/"合成编号.xlsx",[(i,f"demo-{i}",f"Synthetic decision workflow record {i}",
                          f"10.1234/load.{i}","") for i in range(1,count+1)])
            original=file_digest(path)
            client=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=15)
            def call(route,body=None):
                raw=json.dumps(body).encode() if body is not None else None
                client.request("POST" if raw else "GET","/api/v1/projects/"+ws.project_id+"/"+route,body=raw,
                               headers={"X-App-Token":server.token,"Origin":server.origin,"Content-Type":"application/json"})
                res=client.getresponse()
                value=json.loads(res.read())
                assert res.status==200,value
                return value
            seen={}
            times,cycles=[],[]
            undos=0
            try:
                preview=call("import/list",{"path":str(path)})
                assert call("import/list",{"preview_id":preview["preview_id"]})["added"]==count
                before=file_digest(ws.index_path)
                for i in range(1,count+1):
                    start=time.perf_counter()
                    q=call("records?filter=unreviewed&limit=2")
                    sid=q["rows"][0]["source_id"]
                    d=call("records/"+sid)
                    state=("include","exclude","pending")[(i-1)%3]
                    assert sid==f"demo-{i}" and d["current"]["state"]=="unreviewed"
                    payload={"state":state,"exclude_tags":["X02"] if state=="exclude" else [],"note":"",
                             "revision":d["revision"],"pdf_sha256":d["record"]["pdf_sha256"],"rules_sha256":d["rules_sha256"]}
                    save=time.perf_counter()
                    event=call(f"records/{sid}/decision",payload)
                    times.append((time.perf_counter()-save)*1000)
                    if i%25==0:
                        undone=call(f"records/{sid}/decision/undo",{"event_id":event["event_id"],"revision":event["event_id"]})
                        assert undone["after"]["state"]=="unreviewed"
                        event=call(f"records/{sid}/decision",{**payload,"revision":undone["event_id"]})
                        undos+=1
                    seen[sid]=(state,event["event_id"])
                    cycles.append((time.perf_counter()-start)*1000)
            finally:
                client.close()
            assert before==file_digest(ws.index_path) and original==file_digest(path)
        reopened=ProjectRegistry(args.workspace.resolve()).workspace(ws.project_id)
        records=reopened.records()
        for row in records:
            sid=row["source_id"]
            assert (row["decision_status"],reopened.review.history[sid][-1]["event_id"])==seen[sid]
        files=len(list((ws.project/"screening/decisions").rglob("*.json")))
        assert len(records)==len(seen)==count and files==count+2*undos
        receipt={"project_id":ws.project_id,"project_dir":ws.project.name,"synthetic":True,"origin":"desktop loopback HTTP",
                 "records":count,"undo_count":undos,"event_files":files,"matched_after_reopen":len(seen),
                 "decision_statuses":{s:sum(r["decision_status"]==s for r in records) for s in ("include","exclude","pending")},
                 "commit":latency(times),"queue_detail_and_commit":latency(cycles),"active_elapsed_seconds":round(sum(cycles)/1000,2),
                 "original_sha256":original,"intake_index_sha256":before}
        write(ws.directory("outputs/里程碑3验收")/"两千篇裁决回执.json",receipt,immutable=False)
        print(json.dumps(receipt,ensure_ascii=False))


if __name__=="__main__":
    main()
