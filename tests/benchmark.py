"""Run against your own staging server: python tests/benchmark.py --url http://127.0.0.1:8080 --users 5 --rounds 3"""
import argparse, concurrent.futures, io, json, time, statistics, urllib.request, urllib.error, uuid
from pypdf import PdfWriter, PdfReader
p=argparse.ArgumentParser(); p.add_argument('--url',default='http://127.0.0.1:8080'); p.add_argument('--users',type=int,default=5); p.add_argument('--rounds',type=int,default=3); p.add_argument('--pages',type=int,default=30); a=p.parse_args()
assert 1<=a.users<=100 and 1<=a.pages<=1000 and a.rounds>0

def post(path, fields, filefield, blob):
    boundary=uuid.uuid4().hex; chunks=[]
    for k,v in fields.items(): chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    chunks.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{filefield}"; filename="test.pdf"\r\nContent-Type: application/pdf\r\n\r\n'.encode(),blob,f'\r\n--{boundary}--\r\n'.encode()]); body=b''.join(chunks)
    start=time.monotonic()
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(a.url+path,body,{'Content-Type':f'multipart/form-data; boundary={boundary}'}),timeout=120) as r: return r.status,time.monotonic()-start,r.read(),attempt
        except urllib.error.HTTPError as e:
            if e.code!=503 or attempt==3: return e.code,time.monotonic()-start,b'',attempt
            time.sleep(2+0.1*attempt)
        except OSError: return 0,time.monotonic()-start,b'',attempt

def user(i):
    w=PdfWriter()
    for _ in range(a.pages): w.add_blank_page(200+i,300)
    b=io.BytesIO();w.write(b);blob=b.getvalue(); results=[]
    for _ in range(a.rounds):
        for path,fields,field in [('/api/preview',{'count':1000},'file'),('/api/workspace/export',{'plan':json.dumps([{'file':0,'page':1,'rotation':0}])},'files')]:
            code,elapsed,data,retries=post(path,fields,field,blob)
            if code==200:
                try:
                    if path.endswith('preview'): assert json.loads(data)['total']==a.pages
                    else: assert float(PdfReader(io.BytesIO(data)).pages[0].mediabox.width)==200+i
                except Exception: code=-1
            results.append((path,code,elapsed,retries))
    return results
with concurrent.futures.ThreadPoolExecutor(max_workers=a.users) as pool: rows=[r for group in pool.map(user,range(a.users)) for r in group]
for path in sorted({r[0] for r in rows}):
    group=[r for r in rows if r[0]==path]; times=sorted(r[2] for r in group); from collections import Counter
    print(path, 'statuses',dict(Counter(r[1] for r in group)), 'retries',sum(r[3] for r in group),'median_s',round(statistics.median(times),3),'p95_s',round(times[max(0,__import__('math').ceil(.95*len(times))-1)],3))
