"""Private approval-only derivative for 1080x1920 MLBB exports."""
import logging, sqlite3, subprocess, tempfile, time
from pathlib import Path
from contextlib import closing

TAG='@MLKotleta'
FPS=15

def locate(frame):
    import cv2, numpy as np
    # Player HP is green/lime. Reject red enemy and blue teammate bars.
    hsv=cv2.cvtColor(frame,cv2.COLOR_BGR2HSV)
    mask=cv2.inRange(hsv,(36,95,120),(79,255,255))
    joined=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((1,5),np.uint8))
    hits=[]
    for c in cv2.findContours(joined,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0]:
        x,y,w,h=cv2.boundingRect(c)
        if not (18<=w<=94 and 2<=h<=10 and w>=4*h and 190<x<460 and 70<y<235):continue
        if mask[y:y+h,x:x+w].mean()<155:continue
        # A dark level medallion and border along the bar distinguish it from effects.
        v=hsv[:,:,2]
        if (v[y-3:y+1,x:x+w]<105).mean()<.23:continue
        if (v[y-5:y+h+7,x-16:x]<105).mean()<.26:continue
        # Reject nearby overlapping enemy / ally HP rows, excluding mana below.
        area=hsv[y-8:y+1,x:x+66]
        hue,sat,val=cv2.split(area)
        other=((hue<12)|(hue>168)|((hue>88)&(hue<128)))&(sat>125)&(val>145)
        if other.sum(axis=1).max()>28:continue
        hits.append((x+38,y))
    return hits[0] if len(hits)==1 else None

def tracks(src):
    import numpy as np
    cmd=['nice','-n','12','ffmpeg','-nostdin','-v','error','-threads','1','-i',str(src),
         '-vf',f'fps={FPS},crop=iw:iw/2,scale=720:360','-pix_fmt','bgr24','-threads','1','-f','rawvideo','-']
    path=[]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE) as p:
        while True:
            data=p.stdout.read(720*360*3)
            if not data:break
            path.append(locate(np.frombuffer(data,np.uint8).reshape(360,720,3)))
    if p.returncode:raise ValueError('frames')
    return path

def segments(path):
    # Anchor to the longest sustained green track. Never reacquire a distant
    # candidate after a gap, even if it is the only one on screen.
    runs=[]
    for i,point in enumerate(path):
        if not point:continue
        if runs:
            j,(x,y)=runs[-1][-1]
            dist=max(abs(x-point[0]),abs(y-point[1]))
        if not runs or i-j>3 or dist>10:
            runs.append([])
        runs[-1].append((i,point))
    stable=[r for r in runs if len(r)>=8]
    if not stable:return
    import statistics
    main=max(stable,key=len)
    anchor=[statistics.median(p[k] for _,p in main) for k in (0,1)]
    end=-100
    last=None
    for run in stable:
        start,first=run[0]
        if any(abs(statistics.median(p[k] for _,p in run)-anchor[k])>22 for k in (0,1)):continue
        if last and any(abs(first[k]-last[k])>12 for k in (0,1)):continue
        if start-end<4:continue
        for n,(i,point) in enumerate(run):
            window=run[max(0,n-2):n+3]
            x,y=[round(1.5*statistics.median(p[k] for _,p in window)) for k in (0,1)]
            yield i,x,690+y-9
        end,last=run[-1]

def stamp(i):
    n=round(i*100/FPS)
    return f'0:{n//6000:02}:{n//100%60:02}.{n%100:02}'

def render(src,dst):
    path=tracks(src)
    points=list(segments(path))
    if len(points)<max(FPS,len(path)*.15):return 0
    with tempfile.TemporaryDirectory(dir=dst.parent.resolve()) as tmp:
        folder=Path(tmp)
        ass="""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
ScaledBorderAndShadow: yes
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Tag,DejaVu Sans,20,&H00FFFFFF,&H00FFFFFF,&H00432129,&H00CB72AD,-1,0,0,0,100,100,0,0,3,3,1,2,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        for i,x,y in points:
            ass+=f'Dialogue: 0,{stamp(i)},{stamp(i+1)},Tag,,0,0,0,,{{\\pos({x},{y})}}{TAG}\n'
        (folder/'tag.ass').write_text(ass)
        subprocess.run(['nice','-n','12','ffmpeg','-v','error','-nostdin','-threads','1','-i',str(src.resolve()),
            '-vf','ass=tag.ass','-c:v','libx264','-preset','veryfast','-threads','2','-crf','16',
            '-pix_fmt','yuv420p','-c:a','copy','-movflags','+faststart','tag.mp4'],cwd=tmp,check=True,timeout=420)
        (folder/'tag.mp4').replace(dst)
    return len(points)/len(path)

def output(src):
    return src.with_suffix('.tag.mp4')

def final(src):
    # Private trial only. Never publish old cached derivatives.
    return src

def work(db,out,api,owner):
    db.execute("""CREATE TABLE IF NOT EXISTS ml_green_trial(id INTEGER PRIMARY KEY, coverage REAL, demo TEXT)""")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS ml_tag_examples(id INTEGER PRIMARY KEY,cut REAL)")
        db.execute("INSERT OR IGNORE INTO ml_tag_examples VALUES(1,?)",(time.time(),))
    cutoff=db.execute("SELECT cut FROM ml_tag_examples").fetchone()[0]
    while db.execute("SELECT count(*) FROM ml_green_trial WHERE demo IS NOT NULL").fetchone()[0]<2:
        try:
            rows=db.execute("""SELECT v.id,v.approved FROM vk_queue v JOIN reels r ON r.id=v.id
                LEFT JOIN ml_green_trial t ON t.id=v.id WHERE t.id IS NULL AND r.cleaned=0 AND v.approved<=(SELECT cut FROM ml_tag_examples)
                AND r.state IN ('queued','vk_only','submitted','published','vk_done')
                ORDER BY v.approved DESC LIMIT 50""").fetchall()
            for k,approved in rows:
                src=out/f'{k}.mp4'
                if not src.is_file():continue
                try:coverage=render(src,output(src))
                except Exception:
                    logging.exception("tag render")
                    coverage=-1
                with db:
                    db.execute('INSERT OR IGNORE INTO ml_green_trial VALUES(?,?,NULL)',(k,coverage))
                if approved<=cutoff and coverage>=.1 and owner>0 and db.execute("SELECT count(*) FROM ml_green_trial WHERE demo IS NOT NULL").fetchone()[0]<3:
                    demo=output(src)
                    with tempfile.TemporaryDirectory() as tmp:
                        if demo.stat().st_size>49000000:
                            dest=Path(tmp)/'demo.mp4'
                            subprocess.run(['ffmpeg','-v','error','-i',str(demo),'-vf','scale=720:1280','-threads','2','-crf','22','-c:a','copy',str(dest)],check=True,timeout=300)
                            demo=dest
                        with demo.open('rb') as f:
                            with db:db.execute("UPDATE ml_green_trial SET demo='sending' WHERE id=?",(k,))
                            result=api('sendVideo',files={'video':f},data=dict(chat_id=owner,supports_streaming='true',
                                caption=f'Проверка зелёной шкалы · {TAG} · тег виден {coverage:.0%} времени'))
                            with db:db.execute("UPDATE ml_green_trial SET demo='sent' WHERE id=?",(k,))
                break
            else:return
        except Exception as e:
            logging.warning("MLBB tag %s",type(e).__name__)
            time.sleep(15)

def start(database,out,api,owner):
    with closing(sqlite3.connect(database,timeout=15)) as db:
        work(db,out,api,owner)
