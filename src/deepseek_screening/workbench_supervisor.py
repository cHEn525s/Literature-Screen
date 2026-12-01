"""Restart only the page server. Independent paid workers are never relaunched."""
import json
import os
from pathlib import Path
import subprocess
import time


def supervise(command,cwd,event_path,*,max_restarts=5,window_seconds=60):
    crashes=[]
    while True:
        flags=subprocess.CREATE_NO_WINDOW|subprocess.CREATE_NEW_PROCESS_GROUP if os.name=='nt' else 0
        process=subprocess.Popen(command,cwd=str(cwd),creationflags=flags)
        code=process.wait()
        if code==0:return 0
        stamp=time.monotonic()
        crashes=[t for t in crashes if stamp-t<window_seconds]+[stamp]
        path=Path(event_path);path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('a',encoding='utf-8') as output:
            output.write(json.dumps({'server_pid':process.pid,'exit_code':code,
                'time':time.time(),'action':'stop_crash_loop' if len(crashes)>max_restarts else 'restart_page_server',
                'paid_workers_restarted':False})+'\n')
        if len(crashes)>max_restarts:return code
        time.sleep(min(len(crashes),5))
