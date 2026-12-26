"""Conservative player K/D/A verification for banner candidates only."""
import re
import subprocess
from dataclasses import dataclass
from itertools import groupby

import cv2
import numpy as np

# Normalized 16:9 regions. Deliberately exclude the central team score.
REGIONS = {"live": (.755, .0, .975, .072), "replay": (.37, .865, .63, .995)}


@dataclass(frozen=True)
class Evidence:
    state: str
    reason: str
    layout: str = ""
    times: tuple = ()
    confidence: float = 0


def read_sheet(crops):
    """One bounded OCR process per sheet. Require a complete, aligned triple."""
    lines = []
    for crop in crops:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        mask = cv2.threshold(gray, 162, 255, cv2.THRESH_BINARY_INV)[1]
        big = cv2.resize(mask, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        lines.append(cv2.copyMakeBorder(big, 16, 16, 10, 10, cv2.BORDER_CONSTANT,value=255))
    height = len(lines[0])
    out = subprocess.check_output(
        ["tesseract","stdin","stdout","-l","eng","--psm","11","tsv"],
        input=cv2.imencode(".png",np.vstack(lines))[1].tobytes(),
        stderr=subprocess.DEVNULL,timeout=18)
    boxes = [[] for _ in crops]
    for line in out.decode(errors="replace").splitlines()[1:]:
        c = line.split("\t",11)
        if len(c)!=12 or c[0]!="5": continue
        x,y,w,h = map(int,c[6:10])
        i = (y+h//2)//height
        if i>=len(crops) or not re.search(r"\d",c[11]): continue
        boxes[i].append((x,y,h,float(c[10]),c[11]))
    for row in boxes:
        row.sort()
        if not row or min(r[3] for r in row)<60 or np.ptp([r[1]+r[2]/2 for r in row])>12:
            yield None
            continue
        text = " ".join(r[4] for r in row)
        match = re.fullmatch(r"(\d{1,2})(?:\s*/\s*| +)(\d{1,2})(?:\s*/\s*| +)(\d{1,2})",text)
        if match and (text.count("/")==2 or
                      (len(row)==3 and 0.6<(row[1][0]-row[0][0])/max(1,row[2][0]-row[1][0])<1.6)):
            yield tuple(map(int,match.groups()))
        else:
            yield None


def verify(samples, event, tier):
    """Samples: (timestamp, {layout: triple or None}, discontinuity)."""
    def review(reason): return Evidence("review",reason)
    if not samples or any(s[2] for s in samples): return review("монтаж или разрыв")
    layouts = {k for _,reads,_ in samples for k,v in reads.items() if v is not None}
    if len(layouts)!=1: return review("неоднозначный интерфейс")
    mode = layouts.pop()
    seen = [(t,d[mode]) for t,d,_ in samples if d.get(mode) is not None]
    coverage=len(seen)/len(samples)
    if coverage<.75 or any(b[0]-a[0]>1.05 for a,b in zip(seen,seen[1:])):
        return review("пропуски OCR")
    runs=[list(g) for _,g in groupby(seen,key=lambda x:x[1])]
    if any(len(g)<2 for g in runs) or seen[0][0]>event-2 or seen[-1][0]<event+1:
        return review("нестабильный счётчик")
    changes=[]
    for a,b in zip(runs,runs[1:]):
        k,d,h=a[-1][1]
        n,e,j=b[0][1]
        if e!=d or j-h not in (0,1) or n-k not in (0,1):
            return review("скачок KDA или смена игрока")
        if n>k: changes.append(b[0][0])
    if not changes or changes[-1]<event-2 or changes[-1]>event+1:
        return Evidence("reject","нет прироста убийств у баннера",mode)
    times=changes[-tier:]
    if len(times)<tier or any(b-a>9 for a,b in zip(times,times[1:])):
        return review("не подтверждена полная серия")
    return Evidence("ready","рост личного KDA",mode,tuple(times),coverage)


def inspect(path,event,tier,pulse):
    start=max(0,event-min(22,6*tier+1))
    # Decode once at 2 Hz. Keep only the two KDA crops and small motion samples.
    width,height=1280,720
    command=["ffmpeg","-v","error","-nostdin","-threads","2","-ss",str(start),"-i",str(path),
             "-t",str(event+3-start),"-vf","fps=2,scale=1280:720","-an","-pix_fmt","bgr24","-f","rawvideo","-"]
    crops={name:[] for name in REGIONS}
    motion=[]
    tiny=[]
    with subprocess.Popen(command,stdout=subprocess.PIPE) as proc:
        while True:
            data=proc.stdout.read(width*height*3)
            if not data:break
            frame=np.frombuffer(data,np.uint8).reshape(height,width,3)
            for name,(x,y,r,b) in REGIONS.items():
                crops[name].append(frame[int(y*height):int(b*height),int(x*width):int(r*width)].copy())
            thumb=cv2.resize(cv2.cvtColor(frame[100:620,180:1100],cv2.COLOR_BGR2GRAY),(48,27),interpolation=cv2.INTER_AREA)
            motion.append(float(cv2.absdiff(thumb,tiny[-1]).mean()) if tiny else 0)
            tiny.append(thumb)
        if proc.wait(timeout=10):raise ValueError("counter decode failed")
    reads=[{} for _ in motion]
    for name,images in crops.items():
        for i in range(0,len(images),10):
            pulse()
            for j,value in enumerate(read_sheet(images[i:i+10])):
                reads[i+j][name]=value
    times=[start+.25+i/2 for i in range(len(reads))]
    result=verify([(t,r,m>50) for t,r,m in zip(times,reads,motion)],event,tier)
    return result,times,motion,tiny,reads
