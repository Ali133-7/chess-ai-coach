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
# A source checkout is not an install target, and existing listeners are never killed.
if sudo bash deploy/setup_server.sh install --root "$PWD" --apply; then
  echo 'ERROR: unmanaged source directory was accepted'; exit 1
fi
if sudo bash deploy/setup_server.sh check --root /opt/chess-ci-port-conflict --port 18769; then
  echo 'ERROR: occupied port was accepted'; exit 1
fi
echo 'INSTALLER_SMOKE_PASSED: real image, local import, encrypted restore, idempotence and conflict preservation'
