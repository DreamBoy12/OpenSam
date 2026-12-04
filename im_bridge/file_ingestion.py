"""Bounded parser lifecycle, independent of the reception model and engineering."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from .file_parser import PREVIEW_MIME

def preview(data,filename,timeout=20):
    env={'PATH':'/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin','LANG':'en_US.UTF-8'}
    worker=Path(__file__).with_name('file_parser_worker.py')
    process=subprocess.Popen([sys.executable,str(worker)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,env=env,start_new_session=True)
    try:
        output,_=process.communicate(filename.encode()+b'\n'+data,timeout=max(.1,min(20,timeout)))
        if process.returncode or len(output)>128*1024:raise ValueError('parser_failed')
        result=json.loads(output)
        if not isinstance(result,dict) or len(result.get('text',''))>16000:raise ValueError('invalid_parser_result')
    except (subprocess.TimeoutExpired,ValueError,OSError):
        result={'version':1,'status':'unreadable','text':'','note':'解析超时或资源不足；原件已保留。','truncated':False}
    finally:
        # Converters can outlive their parent. Reap only this private process group.
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        process.communicate()
    return json.dumps(result,ensure_ascii=False).encode('utf-8')
