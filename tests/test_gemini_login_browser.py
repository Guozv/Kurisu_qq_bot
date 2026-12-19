"""Exercise the screen renderer under the production image CSP."""
import io
from pathlib import Path
from PIL import Image
from playwright.sync_api import sync_playwright, expect


def test_screen_decodes_refreshes_and_reports_invalid_frames():
    buffer = io.BytesIO()
    Image.new('RGB', (1280, 900), 'navy').save(buffer, format='JPEG')
    source = Path('services/admin_web/static/gemini-login.js').read_text()
    page_html = '''<meta charset="utf-8"><div id="root"></div><p id="error"></p><script>
    let authenticated=true;
    const node=(tag,text,cls)=>{const n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;};
    window.request=(path,options)=>fetch(path,options);
    window.KurisuUI={node,card:()=>node('section'),notice:text=>document.getElementById('error').textContent=text,
      field:(form,label,name,value,type)=>{const n=node('input');n.type=type;n.name=name;form.append(n);return n;},
      button:(label,callback)=>{const b=node('button',label);b.onclick=callback;return b;}};
    </script><script src="/static/gemini-login.js"></script><script>KurisuGeminiLogin(document.getElementById('root'));</script>'''
    invalid = [False]
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
        page = browser.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        def route(r):
            path = r.request.url.split('https://admin.example', 1)[-1]
            if path == '/static/gemini-login.js':
                r.fulfill(content_type='text/javascript', body=source)
            elif path == '/api/gemini-login/screen':
                r.fulfill(content_type='image/jpeg', body=b'broken' if invalid[0] else buffer.getvalue())
            else:
                r.fulfill(content_type='text/html', body=page_html, headers={
                    'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'"})
        page.route('https://admin.example/**', route)
        page.goto('https://admin.example/')
        for _ in range(40):
            if page.locator('img').evaluate('(img)=>img.naturalWidth') == 1280: break
            page.wait_for_timeout(100)
        assert page.locator('img').evaluate('(img)=>img.naturalWidth') == 1280
        page.get_by_role('button', name='刷新画面').click()
        page.wait_for_timeout(200)
        assert page.locator('img').evaluate('(img)=>img.naturalHeight') == 900
        invalid[0] = True
        page.get_by_role('button', name='刷新画面').click()
        expect(page.locator('#error')).to_contain_text('画面加载失败')
        assert page.locator('img').evaluate('(img)=>img.naturalWidth') == 1280
        assert not errors
        browser.close()
