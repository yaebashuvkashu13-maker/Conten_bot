from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
from pathlib import Path
import re
import sys,json,fcntl,tempfile,shutil,os
def tiktok_upload(key,title,source):
    marker=Path(f"tt-posted-{key}")
    if marker.exists():return
    with tempfile.NamedTemporaryFile(suffix=".mp4") as video,sync_playwright() as p:
        shutil.copyfileobj(source,video)
        video.flush()
        if not video.tell():return
        c=p.firefox.launch_persistent_context('tiktok-profile',headless=True,locale='en-US',accept_downloads=False)
        try:
            page=c.new_page()
            page.set_default_timeout(12000)
            page.goto('https://www.tiktok.com/tiktokstudio/upload',wait_until='domcontentloaded',timeout=45000)
            for _ in range(25):
                frame=next((f for f in page.frames if f.locator('input[type=file]').count()),None)
                if frame:break
                page.wait_for_timeout(1000)
            else:return
            frame.locator('input[type=file]').first.set_input_files(video.name)
            page.wait_for_timeout(12000)
            post=frame.locator('[data-e2e="post_video_button"]')
            for _ in range(60):
                page.wait_for_timeout(2000)
                dialog=frame.locator('[role=dialog]:visible')
                if dialog.count():
                    text=dialog.inner_text().lower()
                    if 'copyright' in text and 'music' in text and 'turn on' in text:
                        dialog.get_by_role('button',name='Cancel',exact=True).click()
                        continue
                    return
                tip=frame.get_by_text('Got it',exact=True)
                if tip.count()==1 and tip.is_visible():
                    tip.click()
                    continue
                if post.is_visible() and post.is_enabled() and 'uploaded' in frame.locator('body').inner_text().lower():
                    break
            else:return
            editor=frame.locator('[contenteditable=true]:visible')
            caption=' '.join(title.split())[:500]
            editor.click()
            editor.press('Control+a')
            editor.press('Backspace')
            page.wait_for_timeout(500)
            editor.press_sequentially(caption,delay=70)
            editor.press('Escape')
            page.wait_for_timeout(1500)
            def clean(t):
                return ''.join(t.split()).replace(chr(8203),'').replace(chr(65279),'').replace(chr(65039),'')
            actual=editor.inner_text()
            if clean(actual)!=clean(caption):
                editor.press('Control+a')
                editor.press('Backspace')
                editor.evaluate('''(el,text)=>{const data=new DataTransfer();data.setData('text/plain',text);el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))}''',caption)
                page.wait_for_timeout(2000)
                actual=editor.inner_text()
            if clean(actual)!=clean(caption):
                return
            if post.inner_text().strip().lower()!='post':return
            post.click(trial=True)
            marker.touch(exist_ok=False)
            post.click()
            page.wait_for_timeout(4000)
            for f in page.frames:
                modal=f.locator('[role=dialog]:visible')
                if modal.count()==1:
                    text=modal.inner_text().lower()
                    if 'post now' in text and not any(w in text for w in ['agree','copyright','checks','violation','private','music']):
                        modal.get_by_role('button',name='Post now',exact=True).click()
            for _ in range(45):
                page.wait_for_timeout(1000)
                if re.match(r'https://www\.tiktok\.com/tiktokstudio/content(?:[/?#]|$)',page.url) or page.get_by_text(re.compile(r'video (?:has been posted|is being processed)',re.I)).count():
                    print('submitted',flush=True)
                    break
        finally:
            c.close()


source=sys.stdin.buffer
header=source.readline(4096)
if header==b"probe\n":
    print("ready" if Path("profile").is_dir() else "missing")
    sys.exit()
request=json.loads(header)
if len(request)==3 and request[2]=='tiktok':
    key,title,_=request
    if type(key)==int and key>0 and isinstance(title,str) and title.strip():
        with open('tt.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            try:
                tiktok_upload(key,title,source)
            except Exception:
                if Path(f"tt-posted-{key}").exists():
                    raise
            if not Path(f"tt-posted-{key}").exists():
                print("preclick",flush=True)
    sys.exit()
key,title=request
if type(key)!=int or key<=0 or not isinstance(title,str) or not title.strip():
    sys.exit(1)
lock=open("session.lock","a")
fcntl.flock(lock,fcntl.LOCK_EX)
marker=Path(f"posted-{key}")
if marker.exists(): sys.exit(1)
with tempfile.NamedTemporaryFile(suffix=".mp4") as video,sync_playwright() as p:
    shutil.copyfileobj(source,video)
    video.flush()
    if not video.tell(): sys.exit(1)
    c=p.firefox.launch_persistent_context('profile',headless=True,locale='ru-RU',accept_downloads=False)
    try:
        tab=c.new_page()
        tab.goto('https://vk.ru/clips-234820335',wait_until='domcontentloaded')
        tab.wait_for_timeout(5000)
        def clips():
            return set(re.findall(r'clip-234820335_\d+', ' '.join(tab.locator('a[href]').evaluate_all('els=>els.map(e=>e.href)'))))
        tab.wait_for_timeout(6000)
        before=clips()
        tab.get_by_text('Опубликовать',exact=True).click(timeout=10000)
        modal=tab.locator('.vkitInternalModalBox').filter(has_text='Mlbb нарезки')
        modal.locator('input[type=file]').wait_for(state='attached',timeout=8000)
        assert modal.get_by_text('Mlbb нарезки',exact=True).count()==1
        uploaded=set()
        def remember_upload(response):
            if response.request.method!="POST" or not re.match(r"https://(?:[\w-]+\.)*vk\.(?:ru|com)/",response.url):
                return
            try:
                data=response.json()
                payload=data.get("response",data)
                if isinstance(payload,dict) and str(payload.get("owner_id"))=="-234820335" and str(payload.get("video_id","")).isdigit():
                    uploaded.add("clip-234820335_"+str(payload["video_id"]))
            except Exception:
                pass
        tab.on("response",remember_upload)
        modal.locator('input[type=file]').set_input_files(video.name)
        tab.wait_for_timeout(15000)
        field=tab.get_by_placeholder('О чём ваш клип?')
        assert field.is_visible()
        import os
        field.fill(title+" #MLBB #MobileLegends")
        rows=tab.locator('input[type=checkbox]:visible')
        share=0
        for row in rows.all():
            label=row.evaluate("""e=>{for(let p=e.parentElement;p;p=p.parentElement){if(p.innerText?.trim())return p.innerText.trim().slice(0,90)}return ''}""")
            if "истории" in label or "главной сообщества" in label:
                if row.is_checked(): row.evaluate("e=>e.click()"); tab.wait_for_timeout(500)
                assert not row.is_checked()
                share+=1
        assert share==2
        assert 'mlbb нарезки' in tab.locator('body').inner_text().lower()
        assert "Сейчас" in tab.locator("body").inner_text()
        awaitable=tab.get_by_role('button',name='Опубликовать',exact=True)
        assert awaitable.count()==1
        # VK keeps Post disabled while transcoding. Only reserve after it is actionable.
        try:
            awaitable.click(trial=True,timeout=120000)
        except PlaywrightTimeout:
            print("not_ready",flush=True)
            sys.exit()
        marker.touch(exist_ok=False)
        awaitable.click(timeout=10000)
        accepted=False
        for _ in range(24):
            tab.wait_for_timeout(500)
            if tab.get_by_text(re.compile("опубликовано в разделе «клипы»",re.I)).first.is_visible():
                accepted=True
                break
        tab.wait_for_timeout(10000)
        for i in range(3):
            tab.goto('https://vk.ru/clips-234820335',wait_until='domcontentloaded')
            tab.wait_for_timeout(12000)
            listed=clips()-before
            candidates=(uploaded if len(uploaded)==1 else listed)-before
            for link in sorted(candidates,reverse=True)[:3]:
                tab.goto('https://vk.ru/'+link,wait_until='domcontentloaded')
                tab.wait_for_timeout(5000)
                text=tab.locator('body').inner_text()
                meta=' '.join(tab.locator('meta[property^=og]').evaluate_all('els=>els.map(e=>e.content)'))
                if link in tab.url and tab.locator('video').count() and ' '.join(title.split()) in ' '.join((text+' '+meta).split()) and 'Mlbb нарезки' in text+meta:
                    print(link,flush=True)
                    sys.exit()
        if accepted:
            print("vk_accepted"+(":"+next(iter(uploaded)) if len(uploaded)==1 else ""),flush=True)
    finally: c.close()
