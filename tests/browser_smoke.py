"""Run against Uvicorn on port 8765; requires Playwright and Chromium."""
import io, os
from pypdf import PdfReader, PdfWriter
from playwright.sync_api import sync_playwright, expect
w=PdfWriter()
for i in range(3): w.add_blank_page(100+i,200)
b=io.BytesIO();w.write(b)
file={'name':'test.pdf','mimeType':'application/pdf','buffer':b.getvalue()}
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
    page=browser.new_page(accept_downloads=True)
    errors=[];page.on('pageerror',lambda e: errors.append(str(e)))
    page.goto('http://127.0.0.1:8765/')
    page.locator('#files').set_input_files(file)
    expect(page.locator('.page')).to_have_count(3)
    page.get_by_role('button',name='Удалить страницу 2',exact=True).click()
    expect(page.locator('.page')).to_have_count(2)
    page.locator('.page').last.get_by_role('button',name='Переместить раньше').click()
    page.locator('.page').first.get_by_role('button',name='Повернуть вправо').click()
    with page.expect_file_chooser() as chooser:
        page.locator('.page').first.get_by_role('button',name='Вставить PDF или изображение после страницы').click()
    chooser.value.set_files(file)
    expect(page.locator('.page')).to_have_count(5)
    import base64
    from PIL import Image
    png=io.BytesIO();Image.new('RGB',(50,60),'red').save(png,format='PNG')
    for name,mime,raw in [('second.pdf','application/pdf',b.getvalue()),('photo.png','image/png',png.getvalue())]:
        page.evaluate("""({name,mime,data})=>{const dt=new DataTransfer();dt.items.add(new File([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],name,{type:mime}));const target=document.querySelector('.page');target.dispatchEvent(new DragEvent('dragenter',{bubbles:true,dataTransfer:dt}));target.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:dt}));}""",{'name':name,'mime':mime,'data':base64.b64encode(raw).decode()})
    expect(page.locator('.page')).to_have_count(9)
    with page.expect_download() as info: page.locator('#submit').click()
    result=PdfReader(info.value.path()).pages
    assert [x.mediabox.width for x in result][:8]==[102,100,101,102,100,100,101,102]
    assert result[0].rotation==90
    assert not errors,errors
    browser.close()
print('Browser smoke: OK')
