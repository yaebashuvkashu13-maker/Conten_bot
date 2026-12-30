"""Verified post-approval derivative for 1080x1920 MLBB exports."""
import os, logging, sqlite3, subprocess, tempfile, time
from pathlib import Path
from contextlib import closing

TAG='@MLKotleta'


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


def stamp(i, fps):
    n=round(i*100/fps)
    return f'0:{n//6000:02}:{n//100%60:02}.{n%100:02}'

def scan(src, points=None):
    """Reject missing, ambiguous or jumping detections, including first and last."""
    import cv2
    cap=cv2.VideoCapture(str(src))
    try:
        count=int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps=cap.get(cv2.CAP_PROP_FPS)
        if not (10<=fps<=61 and 8<=count<=fps*180):return None
        if points is not None and count!=len(points):return None
        path=[]
        for i in range(count):
            ok,f=cap.read()
            if not ok or f.shape[:2]!=(1920,1080):return None
            if points is None:
                p=locate(cv2.resize(f[690:1230],(720,360),interpolation=cv2.INTER_AREA))
                if not p:return None
                path.append(p)
            else:
                x,y=points[i]
                tag=f[y-27:y,x-68:x+69]
                if ((tag[:,:,0]>150)&(tag[:,:,2]<90)).sum()<800:return None
                if (tag[:,27:].min(2)>185).sum()<90:return None
                if (tag[:,:27].min(2)>185).sum()<15:return None
        if cap.read()[0]:return None
        if points is not None:return True
        coords=[(x,y) for _,x,y in segments(path)]
        if len(coords)!=count:return None
        return fps,coords
    finally:
        cap.release()

def render(src,dst):
    detected=scan(src)
    if not detected:return 0
    fps,points=detected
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
        pill='m 15 0 l 137 0 b 157 0 157 30 137 30 l 15 30 b -5 30 -5 0 15 0'
        plane='m 1 7 l 18 0 b 19 0 19 1 19 2 l 16 16 b 16 17 15 17 14 16 l 8 12 b 7 11 8 10 9 9 l 15 4 l 6 10 l 1 9 b 0 9 0 8 1 7'
        for i,(x,y) in enumerate(points):
            def line(layer,a,b,style,text):
                return fr'Dialogue: {layer},{stamp(i,fps)},{stamp(i+1,fps)},Tag,,0,0,0,,{{\pos({a},{b})\bord0\shad0{style}}}{text}'+'\n'
            ass+=line(0,x-68,y-26,r'\an7\fscx90\fscy90\p1\1c&H422609&\1a&HCE&',pill)
            ass+=line(1,x-68,y-27,r'\an7\fscx90\fscy90\p1\1c&HD98A06&\1a&H33&',pill)
            ass+=line(2,x-61,y-21,r'\an7\fscx90\fscy90\p1\1c&HFFFFFF&',plane)
            ass+=line(3,x+10,y-14,r'\an5\fs18',TAG)
        (folder/'tag.ass').write_text(ass)
        subprocess.run(['nice','-n','12','ffmpeg','-v','error','-nostdin','-threads','1','-i',str(src.resolve()),
            '-vf','ass=tag.ass','-c:v','libx264','-preset','veryfast','-threads','2','-crf','16',
            '-pix_fmt','yuv420p','-c:a','copy','-movflags','+faststart','tag.mp4'],cwd=tmp,check=True,timeout=420)

        result=folder/'tag.mp4'
        if not scan(result,points):return 0
        result.replace(dst)
    return 1

def output(src):
    return src.with_suffix('.tag.mp4')

def identity(src):
    st=src.stat()
    return f'tg-full-v2:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}'.encode()

def final(src):
    try:
        dst=output(src)
        if os.getxattr(dst,'user.mlbb_full')==identity(src)+identity(dst):
            return dst
    except OSError:
        pass
    return src

def prepare(src):
    original=identity(src)
    if final(src)!=src:return True
    with tempfile.TemporaryDirectory(dir=src.parent) as tmp:
        dst=Path(tmp)/'verified.mp4'
        if render(src,dst)!=1 or identity(src)!=original:return False
        os.setxattr(dst,'user.mlbb_full',original+identity(dst))
        dst.replace(output(src))
    return True

def start(database,out,api,owner):
    attempted={}
    with closing(sqlite3.connect(database,timeout=15)) as db:
        while True:
            try:
                rows=db.execute("""SELECT v.id FROM vk_queue v JOIN reels r ON r.id=v.id
                    WHERE r.cleaned=0 AND (v.state='queued' OR r.state='queued')
                    ORDER BY v.slot""").fetchall()
                attempted={k:attempted[k] for k, in rows if k in attempted}
                for k, in rows:
                    src=out/f'{k}.mp4'
                    if not src.is_file() or attempted.get(k)==identity(src):continue
                    attempted[k]=identity(src)
                    logging.info('MLBB full Telegram tag %s',prepare(src))
                    break
                else:time.sleep(10)
            except Exception:
                logging.exception('MLBB tag fallback to original')
                time.sleep(10)
