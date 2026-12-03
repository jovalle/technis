"""Configure the dedicated native Kopiur S3 service on nexus."""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.request import urlopen
import xml.etree.ElementTree as ET


ACCOUNT = 'kopiur-s3'
BUCKET = 'kopiur'
DATASET = 'data/kopiur'
DATA = Path('/mnt/data/kopiur')
CONFIG = Path('/etc/kopiur-s3')
GARAGE = Path('/var/lib/kopiur-s3/garage')
RELEASE = 'v2.6.0'
DIGEST = 'c270bd65431ca32f0b0d5df23bab71e3b64a08517fdf9037968f146ed17c51c7'
ARTIFACT = f'https://garagehq.deuxfleurs.fr/_releases/{RELEASE}/x86_64-unknown-linux-musl/garage'
PORT = 19443


def command(*args, input=None, env=None):
    return subprocess.run(args, input=input, env=env, check=True, capture_output=True, timeout=60).stdout


def write(path, content, mode=0o644):
    if path.exists() and path.read_bytes() == content:
        return False
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
    temp.replace(path)
    return True


def encrypted(name, value):
    path = CONFIG / (name + '.cred')
    if path.exists() and command('systemd-creds', 'decrypt', '--name=' + name, str(path), '-') == value:
        return False
    encrypted = command('systemd-creds', 'encrypt', '--with-key=host', '--name=' + name, '-', '-', input=value)
    return write(path, encrypted, 0o600)


def dataset():
    result = subprocess.run(['/usr/sbin/zfs', 'list', '-H', '-o', 'name', DATASET],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    if result.returncode:
        if b'dataset does not exist' not in result.stderr:
            raise ValueError(f'Cannot check the dedicated ZFS dataset (exit {result.returncode})')
        command('/usr/sbin/zfs', 'create', '-o', 'org.technis:service=kopiur-s3', DATASET)
    expected = {'mountpoint': str(DATA), 'mounted': 'yes', 'readonly': 'off', 'org.technis:service': ACCOUNT}
    actual = dict(line.split('\t', 1) for line in command(
        '/usr/sbin/zfs', 'get', '-H', '-o', 'property,value', ','.join(expected), DATASET).decode().splitlines())
    if actual != expected:
        raise ValueError('The S3 dataset is not the dedicated writable ZFS filesystem')
    try:
        user = pwd.getpwnam(ACCOUNT)
    except KeyError:
        command('useradd', '--system', '--user-group', '--home-dir', str(DATA),
                '--no-create-home', '--shell', '/usr/sbin/nologin', ACCOUNT)
        user = pwd.getpwnam(ACCOUNT)
    os.chown(DATA, 0, user.pw_gid)
    DATA.chmod(0o750)
    for name in ('metadata', 'objects'):
        path = DATA / name
        path.mkdir(mode=0o700, exist_ok=True)
        os.chown(path, user.pw_uid, user.pw_gid)


def layouts(endpoint, sources):
    access = '\n'.join(f'      allow {source};' for source in (*sources, endpoint))
    config = '''metadata_dir = "/var/lib/kopiur-s3/data/metadata"
data_dir = "/var/lib/kopiur-s3/data/objects"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:13901"
rpc_public_addr = "127.0.0.1:13901"
[s3_api]
s3_region = "garage"
api_bind_addr = "127.0.0.1:13900"
'''
    nginx = f'''pid /run/kopiur-s3-tls/nginx.pid;
error_log stderr warn;
events {{}}
http {{
  access_log off;
  client_body_temp_path /run/kopiur-s3-tls/body;
  proxy_temp_path /run/kopiur-s3-tls/proxy;
  fastcgi_temp_path /run/kopiur-s3-tls/fastcgi;
  uwsgi_temp_path /run/kopiur-s3-tls/uwsgi;
  scgi_temp_path /run/kopiur-s3-tls/scgi;
  server {{
    listen {endpoint}:{PORT} ssl;
    ssl_certificate /etc/kopiur-s3/tls.crt;
    ssl_certificate_key /run/credentials/kopiur-s3-tls.service/tls.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    client_max_body_size 0;
    location /kopiur {{
{access}
      deny all;
      proxy_pass http://127.0.0.1:13900;
      proxy_http_version 1.1;
      proxy_set_header Host $http_host;
      proxy_set_header Connection "";
      proxy_request_buffering off;
      proxy_buffering off;
    }}
    location / {{ return 404; }}
  }}
}}
'''
    garage_unit = '''[Unit]
Description=Kopiur S3 object store
After=network.target zfs-mount.service
RequiresMountsFor=/mnt/data/kopiur

[Service]
User=kopiur-s3
Group=kopiur-s3
LoadCredentialEncrypted=rpc:/etc/kopiur-s3/rpc.cred
LoadCredentialEncrypted=access:/etc/kopiur-s3/access.cred
LoadCredentialEncrypted=secret:/etc/kopiur-s3/secret.cred
Environment=GARAGE_DEFAULT_BUCKET=kopiur
ExecStart=/bin/sh -ec 'export GARAGE_RPC_SECRET="$(cat "$CREDENTIALS_DIRECTORY/rpc")" GARAGE_DEFAULT_ACCESS_KEY="$(cat "$CREDENTIALS_DIRECTORY/access")" GARAGE_DEFAULT_SECRET_KEY="$(cat "$CREDENTIALS_DIRECTORY/secret")"; exec /var/lib/kopiur-s3/garage -c /etc/kopiur-s3/garage.toml server --single-node --default-bucket'
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
BindPaths=/mnt/data/kopiur:/var/lib/kopiur-s3/data
ReadWritePaths=/var/lib/kopiur-s3/data

[Install]
WantedBy=multi-user.target
'''
    nginx_unit = '''[Unit]
Description=Private TLS listener for Kopiur S3
After=network-online.target kopiur-s3.service
Wants=network-online.target
Requires=kopiur-s3.service

[Service]
User=kopiur-s3
Group=kopiur-s3
RuntimeDirectory=kopiur-s3-tls
LoadCredentialEncrypted=tls.key:/etc/kopiur-s3/tls.key.cred
ExecStart=/usr/sbin/nginx -c /etc/kopiur-s3/nginx.conf -g 'daemon off;'
Restart=on-failure
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes

[Install]
WantedBy=multi-user.target
'''
    return config, nginx, garage_unit, nginx_unit


def configure(data):
    ip = ipaddress.IPv4Address(data['address'])
    hosts = {ipaddress.IPv4Address(source) for source in data['sources']}
    if not hosts or not ip.is_private or not all(host.is_private for host in hosts):
        raise ValueError('S3 requires a private bind address and private Kubernetes sources')
    dataset()
    CONFIG.mkdir(mode=0o755, exist_ok=True)
    GARAGE.parent.mkdir(mode=0o755, exist_ok=True)
    (GARAGE.parent / 'data').mkdir(mode=0o755, exist_ok=True)
    existing = None
    if GARAGE.exists():
        with GARAGE.open('rb') as stream:
            existing = hashlib.file_digest(stream, 'sha256').hexdigest()
    changed_binary = existing != DIGEST
    if changed_binary:
        with urlopen(ARTIFACT, timeout=30) as download:
            binary = download.read()
        if hashlib.sha256(binary).hexdigest() != DIGEST:
            raise ValueError('Garage artifact checksum differs from the pinned release')
        write(GARAGE, binary, 0o755)
    config, nginx, garage_unit, nginx_unit = layouts(ip, sorted(hosts))
    backend = [
        changed_binary,
        write(CONFIG / 'garage.toml', config.encode()),
        write(Path('/etc/systemd/system/kopiur-s3.service'), garage_unit.encode()),
        *(encrypted(key, data[key].encode()) for key in ('rpc', 'access', 'secret')),
    ]
    frontend = [
        write(CONFIG / 'nginx.conf', nginx.encode()),
        write(CONFIG / 'tls.crt', data['cert'].encode()),
        write(CONFIG / 'ca.crt', data['ca'].encode()),
        write(Path('/etc/systemd/system/kopiur-s3-tls.service'), nginx_unit.encode()),
        encrypted('tls.key', data['key'].encode()),
    ]
    if any(backend + frontend):
        command('systemctl', 'daemon-reload')
    for service, changed in (('kopiur-s3', any(backend)), ('kopiur-s3-tls', any(frontend))):
        command('systemctl', 'enable', service)
        if changed:
            command('systemctl', 'reset-failed', service)
            command('systemctl', 'restart', service)
        else:
            command('systemctl', 'start', service)
    env = os.environ | {'GARAGE_RPC_SECRET': data['rpc']}
    for _ in range(20):
        try:
            pid = int(command('systemctl', 'show', '--property=MainPID', '--value', 'kopiur-s3'))
            if pid:
                admin = ('nsenter', '--target', str(pid), '--mount',
                         str(GARAGE), '-c', str(CONFIG / 'garage.toml'))
                status = command(*admin, 'status', env=env)
                if b'HEALTHY NODES' in status:
                    break
        except subprocess.CalledProcessError:
            pass
        time.sleep(2)
    else:
        raise ValueError('Garage did not report a healthy storage node')
    command(*admin, 'key', 'deny', '--create-bucket', data['access'], env=env)


def audit(data):
    credentials = ('user = ' + json.dumps(data['access'] + ':' + data['secret']) + '\n').encode()
    response = command('curl', '--disable', '--noproxy', '*', '--silent', '--fail', '--max-time', '12',
                       '--cacert', str(CONFIG / 'ca.crt'), '--aws-sigv4', 'aws:amz:garage:s3',
                       '--header', 'x-amz-content-sha256: ' + hashlib.sha256(b'').hexdigest(),
                       '--config', '-', f"https://{data['address']}:{PORT}/{BUCKET}?list-type=2",
                       input=credentials)
    result = ET.fromstring(response)
    print(json.dumps({'bucket': BUCKET, 'objects': int(result.findtext('{*}KeyCount', '0'))}))


if __name__ == '__main__':
    data = json.load(sys.stdin)
    try:
        if data['action'] == 'configure':
            configure(data)
        elif data['action'] == 'audit':
            audit(data)
        else:
            raise ValueError('Unknown S3 action')
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            args = error.cmd
            print(f'S3 setup failed in {Path(args[0]).name}/{args[1]} (exit {error.returncode})', file=sys.stderr)
        elif type(error) is ValueError:
            print(f'S3 setup failed: {error}', file=sys.stderr)
        else:
            location = traceback.extract_tb(error.__traceback__)[-1].name
            print(f'S3 setup failed in {location} ({type(error).__name__}, errno {getattr(error, "errno", None)})',
                  file=sys.stderr)
        sys.exit(1)
