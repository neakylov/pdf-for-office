import io
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from app import app
client=TestClient(app)
def pdf():
    w=PdfWriter()
    for i in range(3): w.add_blank_page(100+i,200)
    b=io.BytesIO();w.write(b);return b.getvalue()
def run(op,selection='',n=1):
    return client.post('/api/process',data={'operation':op,'selection':selection},files=[('files',('sample.pdf',pdf(),'application/pdf')) for _ in range(n)])
def test_operations():
    for op,sel,n,expected in [('merge','',2,6),('extract','2-3',1,2),('delete','2',1,2),('reorder','3,1,2',1,3),('rotate','2',1,3),('compress','',1,3)]:
        res=run(op,sel,n); assert res.status_code==200,res.text
        r=PdfReader(io.BytesIO(res.content));assert len(r.pages)==expected
        if op=='reorder': assert r.pages[0].mediabox.width==102
        if op=='rotate': assert r.pages[1].rotation==90 and r.pages[0].rotation==0
        if op=='delete': assert r.pages[1].mediabox.width==102
        if op=='extract': assert r.pages[0].mediabox.width==101

def test_errors():
    assert run('extract','9').status_code==400
    assert run('delete','1-3').status_code==400
    assert run('invalid').status_code==400
    assert run('rotate','',2).status_code==400
    assert client.post('/api/process',data={'operation':'merge'},files={'files':('bad.pdf',b'bad','application/pdf')}).status_code==400

def test_ui():
    assert client.get('/').status_code==200
    assert client.get('/static/app.js').status_code==200
    assert client.get('/api/health').json()=={'status':'ok'}

def test_preview():
    import base64
    for start,count,detail,expected in [(1,2,False,[1,2]),(3,24,False,[3]),(2,1,True,[2])]:
        res=client.post('/api/preview',data={'start':start,'count':count,'detail':str(detail).lower()},files={'file':('sample.pdf',pdf(),'application/pdf')})
        assert res.status_code==200,res.text
        data=res.json();assert data['total']==3
        assert [p['page'] for p in data['pages']]==expected
        assert all(base64.b64decode(p['image']).startswith(b'\xff\xd8') for p in data['pages'])
    assert client.post('/api/preview',data={'count':1001},files={'file':('sample.pdf',pdf(),'application/pdf')}).status_code==400
    assert client.post('/api/preview',data={'start':4},files={'file':('sample.pdf',pdf(),'application/pdf')}).status_code==400

def test_compression_presets():
    import shutil, pytest
    if not shutil.which('gs'): pytest.skip('Ghostscript required')
    source=pdf()
    for quality in ['lossless','high','balanced','small']:
        res=client.post('/api/process',data={'operation':'compress','quality':quality},files={'files':('sample.pdf',source,'application/pdf')})
        assert res.status_code==200,res.text
        assert len(res.content)<=len(source)
        assert len(PdfReader(io.BytesIO(res.content)).pages)==3
    assert client.post('/api/process',data={'operation':'compress','quality':'invalid'},files={'files':('sample.pdf',source,'application/pdf')}).status_code==400

def test_workspace_combined():
    import json
    plan=[{'file':1,'page':3,'rotation':90},{'file':0,'page':1,'rotation':0},{'file':1,'page':3,'rotation':270}]
    r=client.post('/api/workspace/export',data={'plan':json.dumps(plan)},files=[('files',('a.pdf',pdf(),'application/pdf')),('files',('b.pdf',pdf(),'application/pdf'))]);assert r.status_code==200,r.text
    p=PdfReader(io.BytesIO(r.content)).pages
    assert [x.mediabox.width for x in p]==[102,100,102]
    assert [x.rotation for x in p]==[90,0,270]

def test_workspace_validation():
    import json
    for plan in [[],[{'file':9,'page':1,'rotation':0}],[{'file':0,'page':0,'rotation':0}],[{'file':0,'page':1,'rotation':45}],None]:
        r=client.post('/api/workspace/export',data={'plan':json.dumps(plan)},files={'files':('a.pdf',pdf(),'application/pdf')});assert r.status_code==400

def test_image_workspace():
    from PIL import Image
    import json
    for fmt in ('JPEG','PNG'):
        b=io.BytesIO(); Image.new('RGB',(300,150),'red').save(b,fmt); raw=b.getvalue()
        file=('image.'+fmt.lower(),raw,'image/'+fmt.lower())
        r=client.post('/api/preview',files={'file':file}); assert r.status_code==200,r.text
        assert r.json()['total']==1
        plan=[{'file':1,'page':1,'rotation':90},{'file':0,'page':2,'rotation':0},{'file':1,'page':1,'rotation':0}]
        r=client.post('/api/workspace/export',data={'plan':json.dumps(plan)},files=[('files',('a.pdf',pdf(),'application/pdf')),('files',file)])
        assert r.status_code==200,r.text
        p=PdfReader(io.BytesIO(r.content)).pages
        assert len(p)==3 and p[0].rotation==90 and p[1].mediabox.width==101
        assert float(p[2].mediabox.width)==144
    assert client.post('/api/preview',files={'file':('bad.png',b'bad','image/png')}).status_code==400

def test_crop_workspace():
    import json
    from PIL import Image
    import pypdfium2 as pdfium
    w=PdfWriter(); p=w.add_blank_page(100,200); p.rotate(90)
    buf=io.BytesIO(); w.write(buf)
    plan=[{'file':0,'page':1,'rotation':90,'crop':[.1,.2,.6,.8]}, {'file':0,'page':1,'rotation':0}]
    r=client.post('/api/workspace/export',data={'plan':json.dumps(plan)},files={'files':('a.pdf',buf.getvalue(),'application/pdf')})
    assert r.status_code==200,r.text
    p=PdfReader(io.BytesIO(r.content)).pages
    assert list(map(float,p[0].cropbox))==[20,20,80,120]
    assert p[0].rotation==180 and float(p[1].cropbox.width)==100
    doc=pdfium.PdfDocument(r.content); assert doc[0].get_size()==(60,100); doc.close()
    for crop in [[0,0,2,1],[.5,0,.4,1],[0,0,True,1]]:
        plan[0]['crop']=crop
        r=client.post('/api/workspace/export',data={'plan':json.dumps(plan)},files={'files':('a.pdf',buf.getvalue(),'application/pdf')})
        assert r.status_code==400

def test_large_preview_and_admission():
    import app as module
    w=PdfWriter()
    for _ in range(60): w.add_blank_page(100,200)
    b=io.BytesIO(); w.write(b)
    r=client.post('/api/preview',data={'count':1000},files={'file':('many.pdf',b.getvalue())})
    assert r.status_code==200 and len(r.json()['pages'])==60
    assert client.post('/api/preview',headers={'content-length':str(module.MAX_BODY+1)}).status_code==413
    old=module.active
    try:
        module.active=module.SLOTS
        r=client.post('/api/preview')
        assert r.status_code==503 and r.headers['retry-after']=='2'
        assert client.get('/api/health').status_code==200
    finally: module.active=old

def test_image_export():
    import json, zipfile
    from PIL import Image
    plan=[{'file':0,'page':2,'rotation':90,'crop':[0,0,.5,1]},{'file':0,'page':1,'rotation':0}]
    def run(output, entries):
        return client.post('/api/workspace/export',data={'plan':json.dumps(entries),'output':output},files={'files':('a.pdf',pdf())})
    r=run('jpeg',plan[:1]); assert r.status_code==200,r.text
    im=Image.open(io.BytesIO(r.content)); assert im.format=='JPEG' and im.width>im.height
    r=run('zip',plan); assert r.status_code==200,r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert z.namelist()==['page-0001.jpg','page-0002.jpg']
        assert Image.open(io.BytesIO(z.read('page-0001.jpg'))).size==im.size
    assert run('jpeg',plan).status_code==400
    assert run('bad',plan).status_code==400
