"""Read-only LeRobot dashboard. Python standard library only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import csv, json, math, re, webbrowser, sys
ROOT = Path(__file__).resolve().parent
RUNS = ROOT.parent/'outputs'/'logs'

def runs():
    return sorted((p.name for p in RUNS.glob('*') if p.is_dir() and not p.is_symlink()
                   and (p/'train.log').is_file() and re.fullmatch(r'[\w-]+',p.name)),reverse=True)

def snapshot(name):
    folder=RUNS/name
    with (folder/'train.log').open('rb') as f:
        first=f.readline().decode(errors='replace')
        f.seek(max(0,f.seek(0,2)-2048))
        end=re.search(rb'^exit_code=(-?\d+) elapsed_s=([\d.]+)',f.read(),re.M)
    try:
        args=json.loads(first.partition(' ')[2])
    except ValueError:
        args=[]
    def option(key,default='—'):
        aliases={'--policy':'--policy.type','--device':'--policy.device','--repo-id':'--dataset.repo_id','--batch-size':'--batch_size'}
        for i,a in reversed(list(enumerate(args))):
            if key in aliases and a.startswith(aliases[key]+'='): return a.split('=',1)[1]
            if a==key and i+1<len(args): return args[i+1]
            if a.startswith(key+'='): return a.split('=',1)[1]
        return default
    rows=[]
    file=folder/'metrics.csv'
    if file.is_file():
        with file.open() as f:
            for row in csv.DictReader(line for line in f if line.endswith('\n')):
                def number(v):
                    try: return float(v) if math.isfinite(float(v)) else None
                    except (TypeError,ValueError): return None
                parsed={k:number(v) for k,v in row.items()}
                if parsed.get('steps') is not None: rows.append(parsed)
    return dict(rows=rows, status=('完了' if int(end[1])==0 else '異常終了') if end else '終了記録なし',
                elapsed=float(end[2]) if end else None, target=option('--steps'),
                label=' · '.join([option('--policy','act').upper(),option('--repo-id'),option('--device','auto').upper(),'batch '+option('--batch-size')]))

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        port=self.server.server_port
        if self.headers.get('Host') not in (f'127.0.0.1:{port}',f'localhost:{port}'):
            return self.send_error(403)
        path=self.path
        mime='application/json'
        if path=='/':
            body=(ROOT/'live.html').read_bytes()
            mime='text/html'
        elif path=='/runs':
            body=json.dumps(runs()).encode()
        elif path.startswith('/run/') and path[5:] in runs():
            name=path[5:]
            files=[RUNS/name/f for f in ('train.log','metrics.csv')]
            tag='"'+name+'-'+'-'.join(str(f.stat().st_mtime_ns) if f.exists() else '0' for f in files)+'"'
            if self.headers.get('If-None-Match')==tag:
                self.send_response(304)
                self.end_headers()
                return
            body=json.dumps(snapshot(name),allow_nan=False).encode()
        else: return self.send_error(404)
        self.send_response(200)
        if path.startswith('/run/'): self.send_header('ETag',tag)
        self.send_header('Content-Type',mime+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self,*args): pass

if __name__=='__main__':
    port=int(sys.argv[1]) if len(sys.argv)>1 else 8765
    with ThreadingHTTPServer(('127.0.0.1',port),Handler) as server:
        url=f'http://127.0.0.1:{server.server_port}/'
        print(url+'   終了は Ctrl+C',flush=True)
        webbrowser.open(url)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
