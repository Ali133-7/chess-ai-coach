#!/usr/bin/env bash
# Destructive only to this ephemeral CI project's containers; never run on production.
set -Eeuo pipefail
root=/var/lib/chess-installer-ci
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux ]] || { echo 'CI-only smoke test'; exit 1; }
[[ ! -e $root ]] || { echo 'Refusing an existing CI installation'; exit 1; }
cleanup() {
  if [[ -f $root/runtime/compose.yaml ]]; then
    sudo docker compose -f "$root/runtime/compose.yaml" down --remove-orphans || true
  fi
}
trap cleanup EXIT
sudo bash deploy/setup_server.sh check --root "$root" --port 18769
sudo bash deploy/setup_server.sh install --root "$root" --port 18769 --no-timers --apply
sudo bash deploy/setup_server.sh status --root "$root"
sudo docker compose -f "$root/runtime/compose.yaml" exec -T studio python - <<'PY'
import sqlite3
with sqlite3.connect('/studio-data/studio.sqlite3') as db:
    db.execute('CREATE TABLE installer_test_guard(value TEXT NOT NULL)')
    db.execute('INSERT INTO installer_test_guard VALUES (?)', ('preserve-on-rerun',))
PY
sudo python3 - <<'PY'
from pathlib import Path
import hashlib,json,subprocess
root=Path('/var/lib/chess-installer-ci')
files=['runtime/.env','runtime/compose.yaml','installation.json']
before={p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in files}
before['containers']=subprocess.check_output(['docker','compose','-f',str(root/'runtime/compose.yaml'),'ps','-q'],text=True)
Path('/tmp/chess-installer-before.json').write_text(json.dumps(before))
PY
sudo bash deploy/setup_server.sh install --root "$root" --port 18769 --no-timers --apply
sudo python3 - <<'PY'
from pathlib import Path
import hashlib,json,sqlite3,subprocess
root=Path('/var/lib/chess-installer-ci')
before=json.loads(Path('/tmp/chess-installer-before.json').read_text())
for p in ['runtime/.env','runtime/compose.yaml','installation.json']:
    assert hashlib.sha256((root/p).read_bytes()).hexdigest()==before[p],p
assert subprocess.check_output(['docker','compose','-f',str(root/'runtime/compose.yaml'),'ps','-q'],text=True)==before['containers']
with sqlite3.connect(root/'data/studio.sqlite3') as db:
    assert db.execute('SELECT value FROM installer_test_guard').fetchall()==[('preserve-on-rerun',)]
assert (root/'secrets/backup-key').stat().st_mode & 0o077 == 0
assert root.stat().st_mode & 0o077 == 0
assert not (root/'source/.env').exists()
PY
sudo bash deploy/setup_server.sh backup --root "$root" --apply
sudo bash deploy/setup_server.sh status --root "$root"
# Test the actual public-proxy network and forwarded-header boundary without
# requesting a public certificate or exposing test ports beyond loopback.
sudo python3 - <<'PY'
import json,sys,tempfile,time,urllib.request
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from deploy import server_setup as setup
root=Path('/var/lib/chess-installer-ci')
state=setup.managed_state(root)
network,address=setup.ensure_proxy_network(root,state)
app_name='chess-ci-proxy-app'
proxy_name='chess-ci-proxy-front'
for port in (18770,18771): setup.available_port(port)
setup.run('docker','pull','caddy:2')
proxy_image=json.loads(setup.run('docker','image','inspect','caddy:2'))[0]['Id']
with tempfile.TemporaryDirectory(prefix='chess-ci-proxy-') as td:
    temp=Path(td)
    (temp/'fixture.py').write_text('import asyncio\nfrom fastapi import FastAPI,Request\nfrom starlette.responses import StreamingResponse\napp=FastAPI()\n@app.get("/")\ndef ip(request:Request):return {"ip":request.client.host,"scheme":request.url.scheme}\n@app.get("/api/arena/events")\nasync def events():\n async def feed():\n  for i in range(20):\n   yield "data: "+str(i)+" "+"x"*2048+"\\n\\n"\n   await asyncio.sleep(1)\n return StreamingResponse(feed(),media_type="text/event-stream")\n')
    (temp/'Caddyfile').write_text(':80 {\n encode zstd gzip\n reverse_proxy '+app_name+':8001\n}\n')
    (temp/'Caddyfile').chmod(0o600)
    public=temp/'public.Caddyfile'
    public.write_text('chess.example.com {\n encode zstd gzip\n header /health X-Chess-Installation "'+state['installation_id']+'"\n reverse_proxy studio:8001\n}\n')
    public.chmod(0o600)
    setup.run('docker','run','--rm','--network','none','--mount',f'type=bind,src={temp},dst=/probe,readonly',
              proxy_image,'caddy','validate','--config','/probe/public.Caddyfile','--adapter','caddyfile')
    candidate=temp/'compose.yaml'
    candidate.write_text(setup.compose_text(root,state['image'],state['port'],state['project'],
                          'chess.example.com',proxy_image,network,address))
    setup.run('docker','compose','-f',candidate,'config','--quiet')
    try:
        setup.run('docker','run','-d','--name',app_name,'--network',network,
                  '-p','127.0.0.1:18771:8001','-e','FORWARDED_ALLOW_IPS='+address,
                  '--mount',f'type=bind,src={temp},dst=/probe,readonly',state['image'],
                  'uvicorn','fixture:app','--app-dir','/probe','--host','0.0.0.0','--port','8001')
        setup.run('docker','run','-d','--name',proxy_name,'--network',network,'--ip',address,
                  '-p','127.0.0.1:18770:80','--mount',f'type=bind,src={temp}/Caddyfile,dst=/etc/caddy/Caddyfile,readonly',proxy_image)
        def request(port):
            req=urllib.request.Request(f'http://127.0.0.1:{port}/',headers={'X-Forwarded-For':'198.51.100.123','X-Forwarded-Proto':'https'})
            with urllib.request.urlopen(req,timeout=3) as response:return json.load(response)
        for attempt in range(30):
            try:
                direct,proxied=request(18771),request(18770)
                break
            except OSError:time.sleep(1)
        else:raise RuntimeError('Proxy probe did not start')
        assert direct['ip']!='198.51.100.123' and direct['scheme']=='http',direct
        assert proxied['ip'] not in ('198.51.100.123',address),proxied
        assert proxied['scheme']=='http',proxied
        import zlib
        started=time.monotonic()
        req=urllib.request.Request('http://127.0.0.1:18770/api/arena/events',headers={'Accept':'text/event-stream','Accept-Encoding':'gzip'})
        with urllib.request.urlopen(req,timeout=5) as response:
            decoder=zlib.decompressobj(16+zlib.MAX_WBITS) if response.headers.get('Content-Encoding')=='gzip' else None
            received=b''
            while b'\n\n' not in received:
                chunk=response.read1(4096)
                if not chunk:break
                received+=decoder.decompress(chunk) if decoder else chunk
            assert received.startswith(b'data: 0 '),received[:50]
            assert time.monotonic()-started<3,'SSE was buffered behind the real proxy'
        print('LIVE_STREAM_PROXY_PASSED: SSE flushes through the production compression/proxy configuration')
        print('PROXY_SMOKE_PASSED: genuine visitor address, scoped proxy trust, forged forwarding rejected')
    finally:
        for name in (proxy_name,app_name):
            try:setup.run('docker','rm','-f',name)
            except Exception:pass
PY
# A source checkout is not an install target, and existing listeners are never killed.
if sudo bash deploy/setup_server.sh install --root "$PWD" --apply; then
  echo 'ERROR: unmanaged source directory was accepted'; exit 1
fi
if sudo bash deploy/setup_server.sh check --root /opt/chess-ci-port-conflict --port 18769; then
  echo 'ERROR: occupied port was accepted'; exit 1
fi
echo 'INSTALLER_SMOKE_PASSED: real image, local import, encrypted restore, idempotence and conflict preservation'
