set -eu
python3 -c "import websockets" || apt-get install -y --no-install-recommends python3-websockets
cd /opt/arvi-paper
test -s /etc/arvi-paper/trade-bot
python3 -B -m unittest
for user in arvi-paper arvi-report;do
  id "$user" >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
done
usermod -aG arvi-paper arvi-report
python3 - <<'PY'
import os,shlex,pathlib
os.umask(0o077)
d=pathlib.Path('/etc/arvi-paper')
for k,f in [('OWNER_ID','owner')]:
    v=next(x.split('=',1)[1] for x in open('/etc/metro-bot.env') if x.startswith(k+'='))
    value,=shlex.split(v)
    assert value and (int(value)>0 if k=='OWNER_ID' else ':' in value)
    (d/f).write_text(value)
PY
install -m644 *.service *.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable arvi-paper
systemctl restart arvi-paper
sleep 18
check(){
  systemctl is-active --quiet arvi-paper
  cd /var/lib/arvi-paper
  python3 - <<'PY'
import sqlite3
db=sqlite3.connect("file:paper.db?mode=ro",uri=True)
counts=[db.execute('select count(*) from '+t).fetchone()[0] for t in ('bars','quotes','refs','models')]
print("::notice::Market bars books refs models",*counts,flush=True)
assert counts[0]>0 and counts[1]>0 and counts[3]>=5
PY
  runuser -u arvi-report -- python3 -B /opt/arvi-paper/report.py --preview
}
check
systemctl restart arvi-paper
sleep 12
check
systemctl enable --now arvi-report.timer
systemctl enable --now arvi-stats.service
systemctl is-active --quiet metro
echo '::notice::Market restart timer metro ok'
