#!/usr/bin/env python3
"""Secure, local-only IPTV credential setup. Never contacts the provider."""
import argparse
import getpass
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys

BASE = Path('/srv/iptv-monitor')
CONFIG = BASE / 'config'
DEST = CONFIG / 'iptv-login.cred'
NAME = 'iptv-login'
CREDS = '/usr/bin/systemd-creds'

def require_root():
    if os.geteuid() != 0:
        raise RuntimeError('Run this script with sudo; the encryption key and saved credential are root-protected.')

def validate(data):
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k] for k in ('username', 'password')):
        raise RuntimeError('Credential data is incomplete.')
    if any(c in data['username'] + data['password'] for c in ('\n', '\r', '\x00')):
        raise RuntimeError('Credentials must not contain line breaks or null characters.')
    return {k: data[k] for k in ('username', 'password')}

def encrypt_bytes(payload):
    result = subprocess.run([CREDS, 'encrypt', '--with-key=host', '--name=' + NAME, '-', '-'],
                            input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    if result.returncode or not result.stdout:
        raise RuntimeError('Encryption failed. No credential was saved.')
    return result.stdout

def decrypt_bytes(ciphertext):
    result = subprocess.run([CREDS, 'decrypt', '--name=' + NAME, '-', '-'],
                            input=ciphertext, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    if result.returncode:
        raise RuntimeError('Encrypted credential verification failed.')
    return result.stdout

def read_saved():
    require_root()
    info = DEST.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError('Saved credential ownership or permissions are unsafe.')
    return validate(json.loads(decrypt_bytes(DEST.read_bytes())))

def update_settings():
    # Publish only ciphertext to systemd's native encrypted credential store.
    runtime_dir = Path('/etc/credstore.encrypted')
    runtime_dir.mkdir(mode=0o700, exist_ok=True)
    runtime_temp = runtime_dir / ('.iptv-' + secrets.token_hex(8))
    try:
        fd = os.open(str(runtime_temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(DEST.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        os.chown(runtime_temp, 0, 0)
        runtime_temp.replace(runtime_dir / 'iptv-login.cred')
    finally:
        if runtime_temp.exists():
            runtime_temp.unlink()
    path = CONFIG / 'settings.json'
    values = json.loads(path.read_text())
    values.update(credentials_configured=True, enabled=False, schedule_enabled=False,
                  credential_storage='systemd-encrypted-host-key',
                  credential_file=str(DEST), credential_name=NAME)
    temp = CONFIG / ('.settings-' + secrets.token_hex(8))
    try:
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(values, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        temp.replace(path)
        # Non-secret runtime settings remain maintainable by the existing operator.
        import pwd
        user = pwd.getpwnam(os.environ.get('STREAM_WATCH_OPERATOR',os.environ.get('SUDO_USER','root')))
        os.chown(path, user.pw_uid, user.pw_gid)
        path.chmod(0o600)
        try:
            pwd.getpwnam('iptvmonitor')
        except KeyError:
            pass
        else:
            subprocess.run(['/usr/bin/setfacl', '-m', 'u:iptvmonitor:r', str(path)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        if temp.exists():
            temp.unlink()

def configure():
    require_root()
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise RuntimeError('Use an interactive SSH terminal. Hidden credential entry is required.')
    if DEST.exists():
        if input('A saved credential exists. Type UPDATE to replace it, or Enter to cancel: ') != 'UPDATE':
            print('Canceled; existing credential unchanged.')
            return
    print('Local encrypted credential setup. No IPTV login or stream test will run.')
    print('Enter the dedicated, unused account. Username and password are hidden.')
    username = getpass.getpass('IPTV username (hidden): ')
    password = getpass.getpass('IPTV password (hidden): ')
    confirm = getpass.getpass('Confirm password (hidden): ')
    if not hmac.compare_digest(password.encode(), confirm.encode()):
        raise RuntimeError('Passwords did not match. Nothing saved.')
    data = validate({'username': username, 'password': password})
    payload = json.dumps(dict(data, version=1)).encode('utf-8')
    encrypted = encrypt_bytes(payload)
    if not hmac.compare_digest(payload, decrypt_bytes(encrypted)):
        raise RuntimeError('Encryption round-trip check failed. Nothing saved.')
    temp = CONFIG / ('.credential-' + secrets.token_hex(8))
    try:
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as f:
            f.write(encrypted)
            f.flush()
            os.fsync(f.fileno())
        os.chown(temp, 0, 0)
        os.chmod(temp, 0o600)
        temp.replace(DEST)
    finally:
        if temp.exists():
            temp.unlink()
    # Verify the actual persisted ciphertext, without revealing its contents.
    read_saved()
    update_settings()
    data.clear()
    password = username = confirm = payload = None
    print('Saved encrypted credentials and verified decryption successfully.')
    print('No plaintext credential file was written. No provider requests were made.')
    print('Testing and scheduling remain DISABLED.')

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify', action='store_true', help='Verify local encryption, ownership and data structure without showing secrets or contacting the provider')
    args = parser.parse_args()
    require_root()
    os.umask(0o077)
    if args.verify:
        if not DEST.exists():
            print('Credentials have not been entered yet. No provider requests made.')
            return
        read_saved()
        print('Encrypted credential verified: root-owned, mode 0600, decryptable, required fields present.')
        print('No secrets displayed. No provider requests made.')
    else:
        configure()

if __name__ == '__main__':
    try:
        main()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, subprocess.TimeoutExpired, EOFError):
        print('Credential setup/verification did not complete. Existing saved credentials, if any, were not displayed. Check local permissions and retry from an interactive sudo terminal.', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nCanceled. No provider requests made.', file=sys.stderr)
        sys.exit(130)
