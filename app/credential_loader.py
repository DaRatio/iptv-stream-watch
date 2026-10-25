"""Read a systemd-provided, memory-backed credential without logging it."""
import json
import os
from pathlib import Path

def load_credentials():
    directory = os.environ.get('CREDENTIALS_DIRECTORY')
    if not directory:
        raise RuntimeError('Start the monitor with its systemd encrypted credential configured.')
    path = Path(directory) / 'iptv-login'
    data = json.loads(path.read_text(encoding='utf-8'))
    if not all(isinstance(data.get(k), str) and data[k] for k in ('username', 'password')):
        raise RuntimeError('IPTV credential is incomplete.')
    return {k: data[k] for k in ('username', 'password')}
