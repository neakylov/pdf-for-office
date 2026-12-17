import io
import os
import asyncio
import time
import logging
import base64
import threading
import tempfile
import subprocess
import pypdfium2 as pdfium
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import Response, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pypdf import PdfReader, PdfWriter

app = FastAPI(title='PDF for Office', version='0.2.6')
ROOT = Path(__file__).parent
MAX_BYTES = 50 * 1024 * 1024
MAX_PAGES = 1000
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')

# Per-worker admission control, before multipart parsing. No unbounded job queue.
MAX_BODY = 52 * 1024 * 1024
SLOTS = max(1, int(os.getenv('PFO_SLOTS', '2')))
active = 0
log = logging.getLogger('uvicorn.error')

class Admission:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        global active
        if scope['type'] != 'http' or scope['method'] != 'POST' or not scope['path'].startswith('/api/'):
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse
        headers = dict(scope['headers'])
        try: size = int(headers.get(b'content-length', b'0'))
        except ValueError: size = MAX_BODY + 1
        if size > MAX_BODY:
            return await JSONResponse({'detail':'Лимит запроса: 52 МиБ'},413)(scope,receive,send)
        if active >= SLOTS:
            return await JSONResponse({'detail':'Сервер занят, повторите запрос'},503,headers={'Retry-After':'2'})(scope,receive,send)
        active += 1
        started = time.monotonic(); received = 0; status = 500
        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get('body', b''))
            if received > MAX_BODY:
                raise HTTPException(413, 'Лимит запроса: 52 МиБ')
            return message
        async def observed_send(message):
            nonlocal status
            if message['type'] == 'http.response.start': status = message['status']
            await send(message)
        try:
            await self.app(scope, limited_receive, observed_send)
        finally:
            active -= 1
            log.info('pdf_job path=%s status=%s seconds=%.3f bytes=%s',scope['path'],status,time.monotonic()-started,received)

app.add_middleware(Admission)

@app.get('/')
def index():
    return FileResponse(ROOT / 'static/index.html')

@app.get('/api/health')
def health():
    return {'status': 'ok'}

def pages(spec, count):
    if not spec.strip():
        raise ValueError('Укажите страницы, например 1,3-5')
    result = []
    for item in spec.split(','):
        bounds = item.strip().split('-')
        if len(bounds) not in (1, 2):
            raise ValueError('Неверный диапазон страниц')
        start, end = int(bounds[0]), int(bounds[-1])
        if not 1 <= start <= end <= count:
            raise ValueError('Страницы вне диапазона документа')
        if len(result) + end - start + 1 > MAX_PAGES:
            raise ValueError('Слишком много страниц')
        result.extend(range(start-1, end))
    return result

def process(blobs, operation, selection, angle, quality="lossless"):
    readers = [PdfReader(io.BytesIO(b)) for b in blobs]
    if any(r.is_encrypted for r in readers):
        raise ValueError('Защищённые паролем PDF пока не поддерживаются')
    if sum(len(r.pages) for r in readers) > MAX_PAGES:
        raise ValueError('Лимит: 1000 страниц')
    if operation != 'merge' and len(readers) != 1:
        raise ValueError('Для этой операции нужен один PDF')
    writer = PdfWriter()
    if operation == 'merge':
        for r in readers:
            writer.append(r)
    else:
        r = readers[0]
        if operation in ('extract', 'reorder'):
            indices = pages(selection, len(r.pages))
        elif operation == 'delete':
            excluded = set(pages(selection, len(r.pages)))
            indices = [i for i in range(len(r.pages)) if i not in excluded]
        else:
            indices = list(range(len(r.pages)))
        if not indices:
            raise ValueError('Нельзя создать пустой PDF')
        selected = set(pages(selection, len(r.pages))) if operation == 'rotate' and selection.strip() else set(indices)
        for i in indices:
            p = writer.add_page(r.pages[i])
            if operation == 'rotate' and i in selected:
                p.rotate(angle)
        if operation == 'compress':
            for p in writer.pages:
                p.compress_content_streams()
            writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    out = io.BytesIO()
    writer.write(out)
    result = out.getvalue()
    if operation == 'compress':
        if quality != 'lossless':
            with tempfile.TemporaryDirectory() as tmp:
                src, dst = Path(tmp)/'input.pdf', Path(tmp)/'output.pdf'
                src.write_bytes(blobs[0])
                preset = {'high':'printer','balanced':'ebook','small':'screen'}[quality]
                subprocess.run(['gs','-dSAFER','-dBATCH','-dNOPAUSE','-q','-sDEVICE=pdfwrite',f'-dPDFSETTINGS=/{preset}',f'-sOutputFile={dst}',str(src)], check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                candidate = dst.read_bytes()
                if len(PdfReader(io.BytesIO(candidate)).pages) != len(readers[0].pages):
                    raise ValueError('Сжатие изменило число страниц')
                result = candidate
        if len(result) >= len(blobs[0]):
            result = blobs[0]
    return result

@app.post('/api/process')
async def run(files: list[UploadFile] = File(...), operation: str = Form(...), selection: str = Form(''), angle: int = Form(90), quality: str = Form("lossless")):
    try:
        if operation not in {'merge','extract','delete','reorder','rotate','compress'} or angle not in {90,180,270} or quality not in {'lossless','high','balanced','small'}:
            raise HTTPException(400, 'Неизвестная операция или угол')
        if not 1 <= len(files) <= 20:
            raise HTTPException(400, 'Допустимо от 1 до 20 файлов')
        blobs, total = [], 0
        for f in files:
            b = await f.read(MAX_BYTES-total+1)
            total += len(b)
            if total > MAX_BYTES:
                raise HTTPException(413, 'Общий лимит: 50 МБ')
            if not b.startswith(b'%PDF-'):
                raise HTTPException(400, 'Поддерживаются только PDF')
            blobs.append(b)
        try:
            result = await run_in_threadpool(process, blobs, operation, selection, angle, quality)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            raise HTTPException(422, 'Не удалось обработать PDF') from e
        return Response(result, media_type='application/pdf', headers={'Content-Disposition': 'attachment; filename="result.pdf"', 'Cache-Control': 'no-store'})
    finally:
        for f in files:
            await f.close()


# PDFium is not thread-safe, even across independent documents.
preview_lock = threading.Lock()

def source_pdf(blob):
    if blob.startswith(b'%PDF-'):
        return blob
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(blob)) as original:
            if original.format not in ('JPEG', 'PNG'):
                raise ValueError('Поддерживаются PDF, JPEG и PNG')
            if original.width * original.height > 25_000_000:
                raise ValueError('Лимит изображения: 25 мегапикселей')
            image = ImageOps.exif_transpose(original)
            if image.mode == 'RGB':
                background = image
            else:
                image = image.convert('RGBA')
                background = Image.new('RGB', image.size, 'white')
                background.paste(image, mask=image.getchannel('A'))
            out = io.BytesIO()
            background.save(out, format='PDF', resolution=150, quality=95)
            return out.getvalue()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise ValueError('Не удалось прочитать изображение JPEG или PNG') from e


def make_preview(blob, start, count, detail):
    blob = source_pdf(blob)
    reader = PdfReader(io.BytesIO(blob))
    if reader.is_encrypted:
        raise ValueError('Защищённые PDF пока не поддерживаются')
    total = len(reader.pages)
    if not 1 <= total <= MAX_PAGES or not 1 <= start <= total:
        raise ValueError('Недопустимое число страниц или номер страницы')
    images = []
    with preview_lock:
        doc = pdfium.PdfDocument(blob)
        try:
            for i in range(start-1, min(total, start-1+count)):
                page = doc[i]
                try:
                    w, h = page.get_size()
                    if min(w,h) <= 0:
                        raise ValueError('Неверный размер страницы')
                    bitmap = page.render(scale=min((1200 if detail else 220)/max(w,h), 3))
                    try:
                        image = bitmap.to_pil().convert('RGB')
                        buf = io.BytesIO()
                        image.save(buf, format='JPEG', quality=85 if detail else 72)
                        images.append({'page':i+1,'image':base64.b64encode(buf.getvalue()).decode('ascii')})
                    finally:
                        bitmap.close()
                finally:
                    page.close()
        finally:
            doc.close()
    return {'total':total,'pages':images}

@app.post('/api/preview')
async def preview(file: UploadFile = File(...), start: int = Form(1), count: int = Form(24), detail: bool = Form(False)):
    try:
        if not 1 <= count <= MAX_PAGES or (detail and count != 1):
            raise HTTPException(400,'Недопустимый размер пакета')
        blob = await file.read(MAX_BYTES+1)
        if len(blob)>MAX_BYTES:
            raise HTTPException(413,'Лимит: 50 МиБ')
        try:
            result = await run_in_threadpool(make_preview, blob, start, count, detail)
        except ValueError as e:
            raise HTTPException(400,str(e)) from e
        except Exception as e:
            raise HTTPException(422,'Не удалось создать предпросмотр') from e
        from fastapi.responses import JSONResponse
        return JSONResponse(result,headers={'Cache-Control':'no-store'})
    finally:
        await file.close()


def assemble(blobs, plan, quality):
    import json
    entries = json.loads(plan)
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_PAGES:
        raise ValueError('Недопустимое количество страниц')
    readers = [PdfReader(io.BytesIO(source_pdf(b))) for b in blobs]
    if any(r.is_encrypted for r in readers):
        raise ValueError('Защищённые PDF не поддерживаются')
    if sum(len(r.pages) for r in readers) > MAX_PAGES:
        raise ValueError('Лимит: 1000 исходных страниц')
    writer = PdfWriter()
    for entry in entries:
        if not isinstance(entry, dict): raise ValueError('Неверная страница')
        f, p, a = (entry.get(k) for k in ('file','page','rotation'))
        if any(type(x) is not int for x in (f,p,a)) or not 0 <= f < len(readers) or not 1 <= p <= len(readers[f].pages) or a not in (0,90,180,270):
            raise ValueError('Неверная страница или угол')
        page = writer.add_page(readers[f].pages[p-1])
        crop = entry.get('crop')
        if crop is not None:
            if not isinstance(crop, list) or len(crop) != 4 or any(type(v) not in (int,float) or not 0 <= v <= 1 for v in crop):
                raise ValueError('Неверная область кадрирования')
            x,y,r,b = crop
            if r-x < 0.01 or b-y < 0.01:
                raise ValueError('Слишком малая область кадрирования')
            # Coordinates refer to the original displayed page, before extra rotation.
            rotation = page.rotation % 360
            if rotation == 90: x,y,r,b = y,1-r,b,1-x
            elif rotation == 180: x,y,r,b = 1-r,1-b,1-x,1-y
            elif rotation == 270: x,y,r,b = 1-b,x,1-y,r
            from pypdf.generic import RectangleObject
            box = page.cropbox
            l,d,w,h = float(box.left),float(box.bottom),float(box.width),float(box.height)
            page.cropbox = RectangleObject((l+x*w,d+(1-b)*h,l+r*w,d+(1-y)*h))
        page.rotate(a)
    out = io.BytesIO(); writer.write(out)
    result = out.getvalue()
    return process([result], 'compress', '', 90, quality) if quality != 'none' else result

def export_images(blobs, plan, output):
    import zipfile
    pdf = assemble(blobs, plan, 'none')
    out = io.BytesIO()
    with preview_lock:
        doc = pdfium.PdfDocument(pdf)
        try:
            if output == 'jpeg' and len(doc) != 1:
                raise ValueError('Для JPEG выберите одну страницу')
            with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_STORED) if output == 'zip' else __import__('contextlib').nullcontext() as archive:
                for i in range(len(doc)):
                    page = doc[i]
                    try:
                        w,h = page.get_size()
                        if min(w,h) <= 0: raise ValueError('Неверный размер страницы')
                        scale = min(150/72, 3000/max(w,h))
                        bitmap = page.render(scale=scale)
                        try:
                            with bitmap.to_pil().convert('RGB') as image:
                                buf = io.BytesIO()
                                image.save(buf, format='JPEG', quality=90, dpi=(round(scale*72),)*2)
                                if out.tell()+buf.tell()>64*1024*1024:
                                    raise ValueError('Лимит экспорта изображений: 64 МиБ; разделите документ')
                                if archive is None: out.write(buf.getvalue())
                                else: archive.writestr(f'page-{i+1:04d}.jpg',buf.getvalue())
                        finally: bitmap.close()
                    finally: page.close()
        finally: doc.close()
    return out.getvalue()

@app.post('/api/workspace/export')
async def export_workspace(files: list[UploadFile] = File(...), plan: str = Form(...), quality: str = Form('none'), output: str = Form('pdf')):
    try:
        if output not in ('pdf','jpeg','zip') or not 1 <= len(files) <= 20 or len(plan)>100000 or quality not in ('none','lossless','high','balanced','small'):
            raise HTTPException(400,'Недопустимые параметры')
        blobs=[]; total=0
        for f in files:
            b=await f.read(MAX_BYTES-total+1); total+=len(b)
            if total>MAX_BYTES: raise HTTPException(413,'Общий лимит: 50 МиБ')
            blobs.append(b)
        try: result=await run_in_threadpool(assemble,blobs,plan,quality) if output == 'pdf' else await run_in_threadpool(export_images,blobs,plan,output)
        except ValueError as e: raise HTTPException(400,str(e)) from e
        except Exception as e: raise HTTPException(422,'Не удалось собрать PDF') from e
        mime,ext = {'pdf':('application/pdf','pdf'),'jpeg':('image/jpeg','jpg'),'zip':('application/zip','zip')}[output]
        return Response(result,media_type=mime,headers={'Content-Disposition':f'attachment; filename="result.{ext}"','Cache-Control':'no-store'})
    finally:
        for f in files: await f.close()
