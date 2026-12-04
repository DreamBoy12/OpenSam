"""One-shot parser worker: only file bytes and a basename cross this boundary."""
import json
import resource
import sys
from file_parser import parse

def limit(kind, budget):
    _, hard = resource.getrlimit(kind)
    target = budget if hard == resource.RLIM_INFINITY else min(budget, hard)
    resource.setrlimit(kind, (target, target))

limit(resource.RLIMIT_CPU, 16)
limit(resource.RLIMIT_FSIZE, 40*1024*1024)
if sys.platform != "darwin":
    limit(resource.RLIMIT_DATA, 256*1024*1024)
# Darwin rejects RLIMIT_DATA changes; input/expansion/output/time remain bounded.
limit(resource.RLIMIT_NOFILE, 64)
filename=sys.stdin.buffer.readline(2048).decode('utf-8').rstrip('\n')
data=sys.stdin.buffer.read(10*1024*1024+1)
if len(data)>10*1024*1024:raise SystemExit(2)
sys.stdout.write(json.dumps(parse(data,filename),ensure_ascii=False))
