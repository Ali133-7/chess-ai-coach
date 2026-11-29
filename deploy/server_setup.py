"""Managed Linux installation. The Bash entry point handles optional apt preparation.

Plan/check/status use only Python's standard library. Cryptography is installed
in a private venv for the existing encrypted-backup and release tools.
"""
import argparse
import hashlib
import ipaddress
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(SOURCE))
from scripts import live_maintenance
SERVICES = ['studio', 'studio-worker', 'studio-sync', 'control-sync']
REPOSITORY = 'ghcr.io/ali133-7/chess-ai-coach'
SUPPORTED = {'ubuntu': {'22.04', '24.04', '26.04'}, 'debian': {'12', '13'}}


def run(*args, visible=False, **kwargs):
    """Never echo subprocess arguments, environment, or captured stderr."""
    result = subprocess.run([str(x) for x in args], check=True, text=True,
                            stdout=None if visible else subprocess.PIPE,
                            stderr=None if visible else subprocess.PIPE, **kwargs)
    return result.stdout.strip() if result.stdout else ''


def atomic(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('Refusing a symlink: ' + str(path))
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=path.parent,
                                     prefix='.setup-', delete=False) as stream:
        temp = Path(stream.name)
        os.chmod(temp, 0o600)
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def save(path, value):
    atomic(path, json.dumps(value, indent=2) + '\n')


def notice(message):
    print('[Chess Studio] ' + message, file=sys.stderr, flush=True)


def os_info():
    values = {}
    for line in Path('/etc/os-release').read_text().splitlines():
        if '=' in line:
            name, value = line.split('=', 1)
            values[name] = value.strip('"\'')
    distro, version = values.get('ID'), values.get('VERSION_ID')
    if version not in SUPPORTED.get(distro, set()):
        raise ValueError('Supported: Ubuntu 22.04/24.04/26.04, Debian 12/13. Derivatives are not auto-detected.')
    if platform.machine() not in ('x86_64', 'aarch64'):
        raise ValueError('Supported architectures: amd64 / arm64.')
    return distro, version


def safe_root(value):
    path = Path(value)
    if (not re.fullmatch(r'/[A-Za-z0-9_/-]+', value) or '..' in path.parts
            or len(path.parts) < 3 or str(path) != str(path.resolve())
            or path in (Path('/usr/local'), Path('/var/lib'), Path('/var/www'))):
        raise ValueError('Use a dedicated absolute root with simple characters, e.g. /opt/chess-studio; no symlinks.')
    return path


def domain_name(value):
    if not value:
        return ''
    value = value.lower()
    if (len(value) > 253 or '.' not in value or value.endswith(('.local', '.localhost'))
            or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in value.split('.'))
            or not re.search(r'[a-z]', value.split('.')[-1])):
        raise ValueError('Use a public ASCII DNS name, without scheme, path, port or wildcard.')
    return value


def validate_args(args):
    args.root = safe_root(str(args.root))
    args.domain = domain_name(args.domain)
    if not 1024 <= args.port <= 65535:
        raise ValueError('Private loopback port must be between 1024 and 65535.')
    if args.command == 'upgrade':
        if not re.fullmatch(re.escape(REPOSITORY) + r'@sha256:[0-9a-f]{64}', args.image or ''):
            raise ValueError('Upgrade requires --image from the configured GHCR repository, pinned by sha256 digest.')
        if not re.fullmatch(r'[0-9a-f]{40}', args.commit or ''):
            raise ValueError('Upgrade requires a full 40-character --commit.')
    if args.command == 'admin' and not re.fullmatch(r'[^\s@]{1,100}@[^\s@]{1,150}', args.email or ''):
        raise ValueError('admin requires --email for an already registered account.')
    if args.command == 'rollback':
        if not args.state or not args.state.resolve().is_relative_to(args.root / 'releases'):
            raise ValueError('rollback requires --state pointing inside this installation\'s releases directory.')
    if args.command != 'install' and args.no_timers:
        raise ValueError('--no-timers is only an install option.')
    if args.scheduled and args.command!='backup':
        raise ValueError('--scheduled is only a backup option.')


def source_revision(source):
    source = source.resolve(strict=True)
    # sudo normally reads a checkout owned by the invoking operator. Trust only
    # this explicit path for these read-only calls, never global safe.directory=*.
    git = ['git', '--no-optional-locks', '-c', 'safe.directory=' + str(source), '-C', source]
    if run(*git, 'rev-parse', '--show-toplevel') != str(source):
        raise ValueError('--source must be the checkout root.')
    if run(*git, 'status', '--porcelain', '--untracked-files=normal'):
        raise ValueError('The source checkout must be clean and committed; .env and ignored private files are never archived.')
    commit = run(*git, 'rev-parse', 'HEAD')
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('Expected a full Git commit.')
    for name in ('Dockerfile', 'scripts/bootstrap_knowledge.py', 'scripts/promote_release.py',
                 'deploy/setup_server.sh', 'deploy/requirements-server.lock','scripts/live_maintenance.py',
                 'studio/arena.py','studio/local_assessment.py','studio/local_table.py'):
        if not (source / name).is_file():
            raise ValueError('Source is missing required project files.')
    return commit


def available_port(port):
    # Checking INADDR_ANY catches both loopback and public listeners; Compose is
    # still authoritative if another process acquires the port after this check.
    with socket.socket() as listener:
        listener.bind(('0.0.0.0', port))


def resources(root, managed=False):
    mem = int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines()
                   if x.startswith('MemTotal:'))) // 1024
    available = int(next(x.split()[1] for x in Path('/proc/meminfo').read_text().splitlines()
                         if x.startswith('MemAvailable:'))) // 1024
    if mem < 2800 or (not managed and available < 2200):
        raise ValueError('At least 3 GiB RAM and 2.2 GiB available are needed; 4 GiB / 2 CPU recommended. No swap is created automatically.')
    parent = root
    while not parent.exists():
        parent = parent.parent
    free = shutil.disk_usage(parent).free
    size = sum(p.stat().st_size for p in (root / 'data').rglob('*') if p.is_file()) if managed else 0
    # Snapshots + compression/encryption + restore drill + staged migration can
    # coexist. This is a conservative floor, not a promise for huge catalogues.
    required = max(12 * 1024**3, size * 5 + 4 * 1024**3)
    if free < required:
        raise ValueError(f'Insufficient free disk: {free // 1024**3} GiB; need at least {required // 1024**3} GiB for build/backup/staging.')
    return {'ram_mib': mem, 'available_mib': available, 'cpus': os.cpu_count() or 1,
            'free_gib': free // 1024**3, 'engine_threads': 1, 'engine_hash_mib': 96}


def docker_ready():
    if not shutil.which('docker'):
        raise ValueError('Docker is missing. Prepare a fresh supported host with: sudo bash deploy/setup_server.sh host-deps --apply')
    if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
        raise ValueError('Unset DOCKER_HOST/DOCKER_CONTEXT; this installer only manages the local rootful engine.')
    endpoint = run('docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
    if endpoint != 'unix:///var/run/docker.sock':
        raise ValueError('Only the local rootful /var/run/docker.sock context is supported.')
    info = json.loads(run('docker', 'info', '--format', '{{json .}}'))
    engine = re.match(r'^(\d+)\.', str(info.get('ServerVersion', '')))
    if not engine or int(engine[1]) < 28:
        raise ValueError('Docker Engine 28+ is required for loopback port isolation. Upgrade an older existing daemon in a planned maintenance window.')
    if info.get('OSType') != 'linux' or any('rootless' in x for x in info.get('SecurityOptions', [])):
        raise ValueError('A rootful Linux Docker engine is required.')
    if info.get('MemoryLimit') is False or info.get('CPUCfsQuota') is False:
        raise ValueError('Docker memory and CPU limits must be supported by this host.')
    version = run('docker', 'compose', 'version', '--short').lstrip('v')
    if tuple(int(x) for x in version.split('-')[0].split('.')[:2]) < (2, 20):
        raise ValueError('Docker Compose >= 2.20 is required.')
    docker_free = shutil.disk_usage(info['DockerRootDir']).free
    if docker_free < 8 * 1024**3:
        raise ValueError('Docker storage needs at least 8 GiB free for the source build.')


def managed_state(root):
    marker = root / 'installation.json'
    if not marker.is_file() or marker.is_symlink():
        raise ValueError('Unmanaged directory: refusing to adopt or overwrite an existing deployment.')
    if marker.stat().st_mode & 0o077 or root.stat().st_mode & 0o077:
        raise ValueError('Managed root and state must be private (0700 / 0600).')
    if os.name != 'nt' and (root.stat().st_uid != 0 or marker.stat().st_uid != 0):
        raise ValueError('Managed root and state must be owned by root.')
    state = json.loads(marker.read_text())
    if state.get('format') != 1 or state.get('root') != str(root):
        raise ValueError('Unrecognized or moved installation state.')
    return state


def trusted_parent(root):
    # A root-owned cron command under a user-writable parent could be renamed
    # and replaced even when the installation itself has mode 0700.
    parent = root if root.exists() else root.parent
    while not parent.exists():
        parent = parent.parent
    for ancestor in (parent, *parent.parents):
        info = ancestor.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Installation root must be under root-owned, non-writable system directories, e.g. /opt/chess-studio.')


def compose_text(root, image, port, project, domain='', proxy_image='', proxy_network='', proxy_ip=''):
    # JSON strings are also valid YAML strings, preventing interpolation/injection.
    quote = json.dumps
    chunks = [f'name: {project}\nservices:\n']
    for name in SERVICES:
        command = {'studio-worker': ['python', '-u', '-m', 'studio.worker'],
                   'studio-sync': ['python', '-u', '-m', 'studio.syncer'],
                   'control-sync': ['python', '-u', '-m', 'studio.control_worker', '--loop']}.get(name)
        memory = {'studio': '512m', 'studio-worker': '1024m', 'studio-sync': '350m', 'control-sync': '192m'}[name]
        cpus = {'studio': '0.6', 'studio-worker': '0.8', 'studio-sync': '0.3', 'control-sync': '0.15'}[name]
        chunks.append(f'  {name}:\n    image: {image}\n    pull_policy: never\n    restart: unless-stopped\n'
                      f'    env_file: {quote(str(root / "runtime/.env"))}\n'
                      '    environment:\n      STUDIO_DB: /studio-data/studio.sqlite3\n'
                      '      CHESS_KNOWLEDGE_DB: /studio-data/knowledge.sqlite3\n'
                      f'    volumes:\n      - {quote(str(root / "data") + ":/studio-data")}\n'
                      '    security_opt: ["no-new-privileges:true"]\n    cap_drop: ["ALL"]\n'
                      f'    mem_limit: {memory}\n    cpus: {quote(cpus)}\n    pids_limit: 128\n'
                      '    logging:\n      driver: json-file\n      options: {max-size: "10m", max-file: "3"}\n')
        if name == 'studio' and domain:
            # Scope forwarded-header trust to this one proxy endpoint, not '*'.
            chunks[-1] = chunks[-1].replace('      STUDIO_DB:', '      FORWARDED_ALLOW_IPS: ' + quote(proxy_ip) + '\n      STUDIO_DB:', 1)
        if command:
            chunks.append(f'    command: {json.dumps(command)}\n')
            chunks.append('    depends_on:\n      studio: {condition: service_healthy}\n')
        else:
            chunks.append(f'    ports: ["127.0.0.1:{port}:8001"]\n'
                          '    healthcheck:\n      test: ["CMD", "python", "-c", '
                          '"import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:8001/health\', timeout=3)"]\n'
                          '      interval: 10s\n      timeout: 5s\n      retries: 6\n      start_period: 40s\n')
    if domain:
        chunks.append(f'  proxy:\n    image: {proxy_image}\n    pull_policy: never\n    restart: unless-stopped\n'
                      '    ports: ["80:80", "443:443"]\n'
                      f'    networks:\n      default:\n        ipv4_address: {quote(proxy_ip)}\n'
                      f'    volumes:\n      - {quote(str(root / "runtime/Caddyfile") + ":/etc/caddy/Caddyfile:ro")}\n'
                      f'      - {quote(str(root / "tls") + ":/data")}\n'
                      '    mem_limit: 192m\n    cpus: "0.25"\n    pids_limit: 64\n'
                      '    security_opt: ["no-new-privileges:true"]\n'
                      '    logging:\n      driver: json-file\n      options: {max-size: "10m", max-file: "3"}\n')
        chunks.append('networks:\n  default:\n    external: true\n    name: ' + quote(proxy_network) + '\n')
    return ''.join(chunks)


def ensure_proxy_network(root, state):
    """Let Docker allocate a non-overlapping subnet; reserve one stable proxy IP."""
    name = state['project'] + '-web'
    existing = run('docker', 'network', 'ls', '-q', '--filter', 'name=^' + name + '$')
    if not existing:
        run('docker', 'network', 'create', '--label', 'com.docker.compose.project=' + state['project'],
            '--label', 'org.chessstudio.installation=' + state['installation_id'], name)
    info = json.loads(run('docker', 'network', 'inspect', name))[0]
    if info.get('Labels', {}).get('org.chessstudio.installation') != state['installation_id']:
        raise ValueError('Proxy network belongs to another deployment; refusing to adopt it.')
    networks = [ipaddress.ip_network(x['Subnet']) for x in info['IPAM']['Config'] if x.get('Subnet')]
    network = next((x for x in networks if x.version == 4), None)
    if network is None or network.num_addresses < 16:
        raise ValueError('Proxy network needs a usable Docker-allocated IPv4 subnet.')
    address = str(network.broadcast_address - 1)
    if state.get('proxy_ip') and state['proxy_ip'] != address:
        raise ValueError('Managed proxy network changed. Reconcile the proxy address before restarting.')
    state.update(proxy_network=name, proxy_ip=address)
    save(root / 'installation.json', state)
    return name, address


def dc(root, *args, **kwargs):
    return run('docker', 'compose', '-f', root / 'runtime/compose.yaml', *args, **kwargs)


def health(root, state):
    dc(root, 'config', '--quiet')
    for name in SERVICES + (['proxy'] if state['domain'] else []):
        ids = dc(root, 'ps', '-q', name).splitlines()
        if len(ids) != 1:
            raise RuntimeError('Missing running service: ' + name)
        item = json.loads(run('docker', 'inspect', ids[0]))[0]
        if not item['State']['Running'] or item['RestartCount']:
            raise RuntimeError('Unstable service: ' + name)
        if name in SERVICES:
            expected = json.loads(run('docker', 'image', 'inspect', state['image']))[0]['Id']
            if item['Image'] != expected:
                raise RuntimeError('Service image differs from managed release: ' + name)
    with urllib.request.urlopen(f'http://127.0.0.1:{state["port"]}/health', timeout=5) as response:
        if response.status != 200:
            raise RuntimeError('Local health failed.')
    if state['domain']:
        # No insecure TLS or bypassed hostname validation, even on first boot.
        with urllib.request.urlopen('https://' + state['domain'] + '/health', timeout=10) as response:
            if response.status != 200 or response.headers.get('X-Chess-Installation') != state['installation_id']:
                raise RuntimeError('Public HTTPS health failed.')
    return {'healthy': True, 'services': SERVICES, 'https_verified': bool(state['domain'])}


def wait_health(root, state):
    for _ in range(45):
        try:
            return health(root, state)
        except (OSError, RuntimeError, subprocess.CalledProcessError):
            time.sleep(2)
    raise RuntimeError('Startup/HTTPS did not pass. Data retained; fix the cause and rerun install. No success was recorded.')


def archive_source(source, destination, revision='HEAD'):
    # Only tracked Git content, never the checkout's .env / keys / private DB.
    archive = destination.parent / 'source.tar'
    run('git', '-c', 'safe.directory=' + str(source), '-C', source, 'archive', '--format=tar', '-o', archive, revision)
    destination.mkdir(mode=0o700)
    try:
        with tarfile.open(archive) as tar:
            for item in tar.getmembers():
                path = Path(item.name)
                if not (item.isfile() or item.isdir()) or path.is_absolute() or '..' in path.parts:
                    raise ValueError('Source archive contains unsafe entries or symlinks.')
                target = destination / path
                if not target.resolve().is_relative_to(destination.resolve()):
                    raise ValueError('Source archive escapes destination.')
                if item.isdir():
                    target.mkdir(mode=0o755, parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                    with tar.extractfile(item) as src, target.open('xb') as dst:
                        shutil.copyfileobj(src, dst)
                    target.chmod(item.mode & 0o755)  # Preserve executable bits, never SUID or world-write.
    finally:
        archive.unlink(missing_ok=True)


def configure_tools(root):
    python = root / 'tools/bin/python'
    if not python.exists():
        run(sys.executable, '-m', 'venv', root / 'tools')
    run(python, '-m', 'pip', 'install', '--disable-pip-version-check', '--only-binary=:all:',
        '-r', root / 'source/deploy/requirements-server.lock', visible=True)
    return python


def install(args, state, commit, profile):
    root = args.root
    trusted_parent(root)
    if state and (state['commit'] != commit or state['port'] != args.port or state['domain'] != args.domain):
        raise ValueError('Rerun must use the same source/port/domain. Use the documented pinned-image upgrade for new releases.')
    if state and state['phase'] == 'ready':
        return health(root, state)  # Idempotent: no env/DB/image/container rewrite.
    if not state:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)
        state = {'format': 1, 'root': str(root), 'phase': 'preparing', 'commit': commit, 'source_commit': commit,
                 'installation_id': secrets.token_hex(16),
                 'port': args.port, 'domain': args.domain, 'project': 'chess-' + hashlib.sha256(str(root).encode()).hexdigest()[:12],
                 'timers': not args.no_timers, 'profile': profile}
        save(root / 'installation.json', state)
    for directory in ('runtime', 'data', 'tls', 'secrets', 'backups', 'releases'):
        (root / directory).mkdir(mode=0o700, exist_ok=True)
    if not (root / 'source').exists():
        # Interrupted extraction is never accepted as a complete source snapshot.
        stage = root / 'source.pending'
        if stage.exists():
            raise ValueError('Interrupted source snapshot exists. Inspect source.pending before retrying; no files were deleted.')
        notice('Creating a private snapshot of the verified source commit.')
        archive_source(args.source.resolve(), stage, commit)
        stage.rename(root / 'source')
    notice('Preparing isolated backup/release tools.')
    python = configure_tools(root)
    image = state.get('image')
    if not image:
        notice('Building the application image. Existing deployments are not modified.')
        tag = 'chess-studio:source-' + commit
        run('docker', 'build', '--build-arg', 'APP_REVISION=' + commit, '-t', tag, root / 'source', visible=True)
        info = json.loads(run('docker', 'image', 'inspect', tag))[0]
        if info['Config']['Labels'].get('org.opencontainers.image.revision') != commit:
            raise ValueError('Built image revision mismatch.')
        # Content ID prevents later tag movement from changing this deployment.
        image = state['image'] = info['Id']
        save(root / 'installation.json', state)
    proxy = state.get('proxy_image', '')
    if args.domain and not proxy:
        run('docker', 'pull', 'caddy:2', visible=True)
        proxy = state['proxy_image'] = json.loads(run('docker', 'image', 'inspect', 'caddy:2'))[0]['Id']
        save(root / 'installation.json', state)
    network, proxy_ip = ensure_proxy_network(root, state) if args.domain else ('', '')
    env = root / 'runtime/.env'
    if not env.exists():
        content = (root / 'source/.env.example').read_text()
        content = re.sub(r'(?m)^STUDIO_COOKIE_SECURE=.*$', 'STUDIO_COOKIE_SECURE=' + ('true' if args.domain else 'false'), content)
        content = re.sub(r'(?m)^STUDIO_BASE_URL=.*$', 'STUDIO_BASE_URL=' + ('https://' + args.domain if args.domain else ''), content)
        atomic(env, content)
    compose = root / 'runtime/compose.yaml'
    if not compose.exists():
        atomic(compose, compose_text(root, image, args.port, state['project'], args.domain, proxy, network, proxy_ip))
    if args.domain and not (root / 'runtime/Caddyfile').exists():
        atomic(root / 'runtime/Caddyfile', args.domain + ' {\n  encode zstd gzip\n'
               '  header /health X-Chess-Installation "' + state['installation_id'] + '"\n'
               '  reverse_proxy studio:8001\n}\n')
    dc(root, 'config', '--quiet')
    if state['phase'] != 'initialized':
        notice('Importing local chess knowledge; this step can be resumed.')
        # Explicit import is resumable; never run alongside application writers.
        dc(root, 'stop', '-t', '35', *SERVICES)
        run('docker', 'run', '--rm', '--network', 'none', '--memory', '1024m', '--cpus', '1',
            '--security-opt', 'no-new-privileges', '--cap-drop', 'ALL',
            '--mount', f'type=bind,src={root / "data"},dst=/studio-data', image,
            'python', 'scripts/bootstrap_knowledge.py', visible=True)
        state['phase'] = 'initialized'
        save(root / 'installation.json', state)
    notice('Starting services and checking readiness.')
    dc(root, 'up', '-d', '--no-build', '--wait', '--wait-timeout', '180', visible=True)
    result = wait_health(root, state)
    key = root / 'secrets/backup-key'
    if not key.exists():
        run(python, root / 'source/scripts/encrypted_backup.py', 'keygen', '--key-file', key)
    # First recoverable snapshot and actual isolated restore drill before success.
    result['backup'] = backup(root, state)
    if state['timers']:
        install_timer(root, state)
    state['phase'] = 'ready'
    save(root / 'installation.json', state)
    result['root'] = str(root)
    result['url'] = 'https://' + args.domain if args.domain else f'http://127.0.0.1:{args.port}'
    result['backup_key'] = str(key)
    result['note'] = 'Copy the backup key to separate secure storage. External API, mail and payment accounts are configured in the admin panel.'
    return result


def backup(root, state):
    with live_maintenance.window(root / 'data/studio.sqlite3'):
        return _backup(root,state)


def _backup(root, state):
    resources(root, managed=True)  # Re-check after the build/import, before pausing writers.
    python = root / 'tools/bin/python'
    data = root / 'data'
    databases = {}
    for path in sorted(data.rglob('*')):
        if path.is_symlink():
            raise ValueError('Data symlinks require manual backup review.')
        if path.is_file() and path.suffix in ('.sqlite3', '.db'):
            databases['db_' + hashlib.sha256(str(path.relative_to(data)).encode()).hexdigest()[:16]] = str(path)
    if not databases:
        raise ValueError('No databases found; refusing an empty backup.')
    cfg = {'databases': databases, 'data_directory': str(data),
           'private_includes': [str(root / 'runtime'), str(root / 'installation.json')],
           'key_file': str(root / 'secrets/backup-key'), 'output_directory': str(root / 'backups')}
    path = root / 'runtime/backup.json'
    save(path, cfg)
    try:
        notice('Pausing application writers for an encrypted backup and isolated restore drill.')
        dc(root, 'stop', '-t', '35', *SERVICES)
        result = json.loads(run(python, root / 'source/scripts/encrypted_backup.py', 'run', '--config', path))
        return {'encrypted': True, 'restore_verified': result['restore_drill']['verified'], 'file': result['file'],
                'offsite_uploaded': False}
    finally:
        dc(root, 'up', '-d', '--no-build', *SERVICES)
        wait_health(root, state)


def install_timer(root, state):
    name = state['project'] + '-backup'
    service = Path('/etc/systemd/system') / (name + '.service')
    timer = service.with_suffix('.timer')
    body = ('# Managed by Chess Studio server setup\n[Unit]\nDescription=Chess Studio encrypted backup and restore drill\n'
            'Requires=docker.service\nAfter=docker.service\n[Service]\nType=oneshot\nUMask=0077\n'
            f'ExecStart=/bin/bash {root}/source/deploy/setup_server.sh backup --root {root} --scheduled --apply\n'
            'TimeoutStartSec=2h\nNice=15\nIOSchedulingClass=idle\n')
    timer_body = ('# Managed by Chess Studio server setup\n[Unit]\nDescription=Daily Chess Studio backup\n'
                  '[Timer]\nOnCalendar=*-*-* *:00,30:00 UTC\nRandomizedDelaySec=120\nPersistent=true\n'
                  '[Install]\nWantedBy=timers.target\n')
    for path, value in ((service, body), (timer, timer_body)):
        if path.exists() and path.read_text() != value:
            raise ValueError('Refusing to overwrite a modified systemd unit: ' + str(path))
        atomic(path, value)
        path.chmod(0o644)
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', timer.name)


def upgrade(root, state, args):
    if state['phase'] != 'ready':
        raise ValueError('Finish installation before upgrading.')
    # Capture all extra local databases as well as the release tool's mandatory
    # Studio/knowledge backup. Both perform real decryption/restore verification.
    cfg = {'repository': REPOSITORY, 'compose': str(root / 'runtime/compose.yaml'),
           'release_directory': str(root / 'releases'), 'services': SERVICES,
           'health_url': f'http://127.0.0.1:{state["port"]}/health',
           'backup': {'key_file': str(root / 'secrets/backup-key'),
                      'output_directory': str(root / 'backups'), 'private_includes': [str(root / 'installation.json')]}}
    path = root / 'runtime/release.json'
    save(path, cfg)
    notice('Pulling the pinned candidate and testing migrations before any maintenance pause.')
    run(root / 'tools/bin/python', root / 'source/scripts/promote_release.py',
        '--config', path, '--image', args.image, '--commit', args.commit, '--stage-only')
    receipt = backup(root, state)
    notice('Promoting all application services with verified backup and guarded rollback.')
    output = json.loads(run(root / 'tools/bin/python', root / 'source/scripts/promote_release.py',
                            '--config', path, '--image', args.image, '--commit', args.commit, '--execute'))
    state['image'], state['commit'] = args.image, args.commit
    save(root / 'installation.json', state)
    output['full_data_backup'] = receipt
    output['health'] = health(root, state)
    return output


def rollback(root, state, args):
    record = json.loads(args.state.read_text())
    if record.get('compose') != str(root / 'runtime/compose.yaml') or record.get('services') != SERVICES:
        raise ValueError('Rollback record belongs to another deployment.')
    receipt = backup(root, state)
    result = json.loads(run(root / 'tools/bin/python', root / 'source/scripts/promote_release.py',
                            '--rollback', args.state, '--execute'))
    state['image'] = record['old_image']
    info = json.loads(run('docker', 'image', 'inspect', state['image']))[0]
    state['commit'] = info['Config']['Labels']['org.opencontainers.image.revision']
    save(root / 'installation.json', state)
    result['health'] = wait_health(root, state)
    result['full_data_backup'] = receipt
    return result


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('command', nargs='?', default='check', choices=('check', 'install', 'status', 'backup', 'upgrade', 'rollback', 'admin'))
    cli.add_argument('--root', type=Path, default=Path('/opt/chess-studio'))
    cli.add_argument('--source', type=Path, default=SOURCE)
    cli.add_argument('--port', type=int, default=8001)
    cli.add_argument('--domain', default='')
    cli.add_argument('--no-timers', action='store_true', help='Use an external backup scheduler; no systemd writes.')
    cli.add_argument('--scheduled', action='store_true', help='Backup scheduler: at most daily; defer rather than interrupt live games.')
    cli.add_argument('--apply', action='store_true', help='Required for all mutations; default is inspection/plan only.')
    cli.add_argument('--image')
    cli.add_argument('--commit')
    cli.add_argument('--email')
    cli.add_argument('--state', type=Path, help='Rollback record returned by a successful upgrade.')
    cli.add_argument('--validate-only', action='store_true', help=argparse.SUPPRESS)
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    validate_args(args)
    if platform.system() != 'Linux' or sys.version_info < (3, 10):
        raise ValueError('Linux and Python 3.10+ are required.')
    distro, version = os_info()
    root = args.root
    trusted_parent(root)
    state = managed_state(root) if root.exists() and any(root.iterdir()) else None
    if args.command in ('status', 'backup', 'upgrade', 'rollback', 'admin') and not state:
        raise ValueError('This command requires an installation managed by this script.')
    commit = None
    if args.command in ('check', 'install'):
        if state and args.source.resolve() == root / 'source':
            commit = state['source_commit']
        else:
            commit = source_revision(args.source)
    profile = resources(root, bool(state)) if args.command in ('check', 'install', 'backup', 'upgrade', 'rollback') else {}
    if args.command in ('check', 'install') and not state:
        available_port(args.port)
        if args.domain:
            available_port(80)
            available_port(443)
            socket.getaddrinfo(args.domain, 443)
    if args.command == 'install' and not args.no_timers and not Path('/run/systemd/system').is_dir():
        raise ValueError('systemd is required for daily backups. Use --no-timers only with your own scheduler.')
    if args.validate_only:
        return {'validated': True, 'host_changed': False}
    docker_ready()
    if args.command in ('check', 'install') and not state:
        project = 'chess-' + hashlib.sha256(str(root).encode()).hexdigest()[:12]
        for kind in ('container', 'network', 'volume'):
            if run('docker', kind, 'ls', '-q', '--filter', 'label=com.docker.compose.project=' + project):
                raise ValueError('Docker resources for this root already exist without managed state. Review them manually; nothing was adopted.')
    if args.command == 'status':
        if state['phase'] not in ('initialized', 'ready'):
            return {'phase': state['phase'], 'healthy': False, 'action': 'Resume the original install command.'}
        return {'phase': state['phase'], 'commit': state['commit'], **health(root, state)}
    if not args.apply or args.command == 'check':
        steps = {
            'backup': ['pause writers', 'consistent SQLite snapshots', 'AES-256-GCM encryption', 'isolated restore drill', 'recover services'],
            'upgrade': ['pull configured GHCR digest', 'check source label and staged migrations', 'full encrypted backup',
                        'coordinated release with verified backup', 'health checks and guarded code rollback'],
            'rollback': ['full encrypted backup', 'verify previous image can enforce MFA', 'restore previous code',
                         'preserve current databases', 'health checks'],
            'admin': ['promote this existing registered account explicitly: ' + str(args.email)]
        }.get(args.command, ['private source snapshot', 'source-pinned Docker build', 'resumable local knowledge import',
                             'coordinated services and health checks', 'encrypted backup + restore drill', 'daily backup timer'])
        return {'plan_only': True, 'host_changed': False, 'command': args.command, 'os': [distro, version],
                'root': str(root), 'source_commit': commit, 'managed_installation': bool(state), 'profile': profile,
                'visibility': 'public HTTPS' if (state['domain'] if state else args.domain) else 'SSH tunnel / loopback only',
                'steps': steps}
    if os.geteuid() != 0:
        raise ValueError('Use sudo for --apply. Docker group access is not created automatically.')
    # Global lock is outside the managed root so even initial creation is serialized.
    import fcntl
    lock_name = '/run/lock/chess-setup-' + hashlib.sha256(str(root).encode()).hexdigest()[:16] + '.lock'
    with open(lock_name, 'a') as lock:
        os.chmod(lock_name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Re-read after the lock; a concurrent first installation may have
        # finished between initial validation and acquiring this lock.
        state = managed_state(root) if root.exists() and any(root.iterdir()) else None
        if args.command == 'install':
            return install(args, state, commit, profile)
        if args.command == 'backup':
            if args.scheduled:
                for receipt in sorted((root/'backups').glob('*.receipt.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:3]:
                    try:
                        record=json.loads(receipt.read_text())
                        if record.get('restore_drill',{}).get('verified') and Path(record['file']).is_file() and time.time()-receipt.stat().st_mtime<86400:
                            return {'backup_due':False,'services_paused':False,'reason':'verified_backup_within_24_hours'}
                    except (OSError,ValueError,KeyError):pass
            try:return backup(root, state)
            except live_maintenance.LiveGamesBusy:
                if args.scheduled:return {'backup_deferred':True,'services_paused':False,'reason':'active_live_games','backup_created':False}
                raise
        if args.command == 'upgrade':
            return upgrade(root, state, args)
        if args.command == 'rollback':
            return rollback(root, state, args)
        dc(root, 'exec', '-T', 'studio', 'python', '-m', 'studio.admin', 'promote', args.email)
        return {'admin_promoted': args.email, 'default_password_created': False}


if __name__ == '__main__':
    os.umask(0o077)
    try:
        print(json.dumps(main(), indent=2))
    except subprocess.CalledProcessError as exc:
        # Docker config, registry and pip stderr may contain credentials. Inspect
        # them directly as an operator; never dump them into automation output.
        print(f'ERROR: A required subprocess failed (exit {exc.returncode}). No success was recorded. Inspect Docker/systemd locally.', file=sys.stderr)
        sys.exit(1)
    except (ValueError, RuntimeError, OSError) as exc:
        print('ERROR: ' + str(exc), file=sys.stderr)
        sys.exit(1)
