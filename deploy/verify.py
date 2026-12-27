"""Read-only local drift check. Never outputs configuration contents."""
from pathlib import Path
import hashlib,sys
root=Path(__file__).resolve().parents[1]
def digest(p):
    return hashlib.sha256(p.read_bytes()).digest()
def main():
    pairs=[(p,Path('/opt/metro-bot/app/scripts')/p.name)
           for p in (root/'scripts').iterdir() if p.suffix in ('.py','.json')
           and p.name not in ('vk_clip_worker.py','mlbb_shadow.py')]
    pairs.extend([(root/'scripts/vk_clip_worker.py',Path('/opt/arvi-clips/worker.py')),
                  (root/'deploy/metro.service',Path('/etc/systemd/system/metro.service'))])
    issues=0
    for src,dst in sorted(pairs):
        if not dst.is_file() or digest(src)!=digest(dst):
            print('CHECK',src.relative_to(root))
            issues+=1
    print(len(pairs),'checked,',issues,'differences')
    return int(bool(issues))
if __name__=='__main__':
    sys.exit(main())
