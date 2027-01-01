"""One physical video, separate guide and gameplay lifetimes."""
import json, os, re, shutil, sqlite3, subprocess, time
from pathlib import Path
from contextlib import closing

GB=10**9
DAY=86400
CACHE=Path('mlbb-cache')
GUIDES=CACHE/'guides'
FORMAT='/'.join(fmt for h in (1440,1080,720) for fmt in
    (f'bv[height={h}]+ba',f'b[height={h}]'))+'/bv[height<=1440][height>=720]+ba/b[height<=1440][height>=720]'

def valid(key):
    return bool(re.fullmatch('[A-Za-z0-9_-]{11}',key))

def size(folder):
    files={}
    for p in folder.rglob('*'):
        try:
            if p.is_file():
                stat=p.stat()
                files[stat.st_dev,stat.st_ino]=stat.st_size
        except FileNotFoundError:pass
    return sum(files.values())

def budget():
    free=shutil.disk_usage('.').free
    if len(list(GUIDES.glob('*.media')))>=10:return 0
    return min(2*GB,(free-8*GB)//2,(16*GB-size(CACHE))//2,8*GB-size(GUIDES))

def probe(path):
    data=json.loads(subprocess.check_output(['ffprobe','-v','error','-protocol_whitelist','file',
        '-show_entries','stream=codec_type,height:format=duration','-of','json',str(path)],timeout=15))
    streams=data['streams']
    if not any(s['codec_type']=='audio' for s in streams) or not any(
            s.get('height',0)>=720 and s['codec_type']=='video' for s in streams):
        raise ValueError('missing HD or sound')
    return float(data['format']['duration'])

def retain(root,key,src,info):
    assert valid(key)
    folder=root/GUIDES
    folder.mkdir(exist_ok=True,parents=True)
    dst=folder/(key+'.media')
    if not dst.exists():
        fields='id title view_count channel_id duration upload_date timestamp uploader_id uploader_url channel_url channel uploader live_status is_live'
        meta={k:info.get(k) for k in fields.split()}
        meta['saved']=time.time()
        dst.with_suffix('.json').write_text(json.dumps(meta))
        os.link(src,dst)
    return dst

def lookup(root,key):
    if not valid(key):raise ValueError()
    dest=root/GUIDES/(key+'.media')
    if dest.exists():
        return dest,json.loads(dest.with_suffix('.json').read_text())
    src=root/CACHE/(key+'.media')
    dbfile=root/'mlbb-only.sqlite3'
    if src.is_file() and dbfile.exists():
        with closing(sqlite3.connect(dbfile.as_uri()+'?mode=ro',uri=True)) as db:
            row=db.execute('SELECT uploaded FROM ml_dates WHERE id=?',(key,)).fetchone()
        if row:
            duration=probe(src)
            info=dict(id=key,upload_date=row[0],duration=duration)
            return retain(root,key,src,info),info
    return None,None

def adopt(key,dest,db,mode):
    if not valid(key) or dest.exists():return False
    src=GUIDES/(key+'.media')
    if not src.is_file():return False
    try:
        info=json.loads(src.with_suffix('.json').read_text())
        row=db.execute('SELECT name FROM ml_heroes WHERE id=?',(key,)).fetchone()
        if not row or not row[0] or mode.eligible(info)!=row[0] or not mode.verify_date(db,key,info):return False
        os.link(src,dest)
        return True
    except (OSError,ValueError):return False

def sweep(db,now):
    for p in GUIDES.glob('*.media'):
        if not valid(p.stem):continue
        row=db.execute('SELECT status FROM clips WHERE id=?',(p.stem,)).fetchone()
        if not row or row[0] in ('approved','sending'):continue
        meta=p.with_suffix('.json')
        try:
            saved=json.loads(meta.read_text())['saved']
            # A script can arrive days after the download. Keep its actual
            # gameplay for a week from the review date so voice replies work.
            if row[0]=='review':
                decision=db.execute("SELECT strftime('%s',day,'+1 day') FROM clips WHERE id=?",(p.stem,)).fetchone()
                if decision and decision[0]:saved=max(saved,float(decision[0]))
            if row[0]=='rejected':
                decision=db.execute('SELECT stamp FROM guide_rejections WHERE id=?',(p.stem,)).fetchone()
                if not decision or now-decision[0]<DAY:continue
            elif now-saved<7*DAY:continue
            p.unlink()
            meta.unlink(missing_ok=True)
        except (OSError,ValueError,KeyError):continue

def download(yt,info,root,limit):
    if not info.get('requested_formats') and not info.get('url'):raise ValueError('unavailable')
    tracks=info.get('requested_formats') or [info]
    if sum(t.get('filesize') or t.get('filesize_approx') or 0 for t in tracks)>limit:
        raise OSError('guide capacity')
    yt.process_info(info)
    paths=list(Path('.').glob('source.*'))
    if len(paths)!=1 or paths[0].suffix not in ('.mkv','.webm','.mp4') or paths[0].stat().st_size>limit:
        raise ValueError('incomplete')
    duration=probe(paths[0])
    if not 25<=duration<=2401 or abs(duration-info['duration'])>3:raise ValueError('duration mismatch')
    return retain(root,info['id'],paths[0],info)

def audio(src,dst):
    subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-protocol_whitelist','file',
                    '-i',str(src),'-map','0:a:0','-vn','-ac','1','-ar','16000','-c:a','pcm_s16le',str(dst)],
                    check=True,timeout=100)
    return dst
