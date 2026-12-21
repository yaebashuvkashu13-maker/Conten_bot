from playwright.sync_api import sync_playwright
from pathlib import Path
import re
import sys,json,fcntl,tempfile,shutil,os
source=sys.stdin.buffer
header=source.readline(4096)
if header==b"probe\n":
    print("ready" if Path("profile").is_dir() else "missing")
    sys.exit()
key,title=json.loads(header)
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
        awaitable.click(trial=True,timeout=20000)
        marker.touch(exist_ok=False)
        awaitable.click(timeout=10000)
        tab.wait_for_timeout(15000)
        for i in range(3):
            tab.goto('https://vk.ru/clips-234820335',wait_until='domcontentloaded')
            tab.wait_for_timeout(12000)
            for link in sorted(clips()-before,reverse=True)[:3]:
                tab.goto('https://vk.ru/'+link,wait_until='domcontentloaded')
                tab.wait_for_timeout(5000)
                text=tab.locator('body').inner_text()
                meta=' '.join(tab.locator('meta[property^=og]').evaluate_all('els=>els.map(e=>e.content)'))
                if link in tab.url and ' '.join(title.split()) in ' '.join((text+' '+meta).split()) and 'Mlbb нарезки' in text+meta:
                    print(link,flush=True)
                    sys.exit()
    finally: c.close()
