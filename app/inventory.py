"""Private, plain-text host list with optional legacy metadata sidecar."""
import json
from pathlib import Path
from urllib.parse import urlsplit

def normalize(value):
    value=value.strip()
    parsed=urlsplit(value)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    return value.rstrip('/')+'/'

def load(base):
    config=Path(base)/'config'
    text=config/'providers.txt'
    if not text.exists():
        return json.loads((config/'providers.json').read_text())['entries']
    sidecar=config/'providers.json'
    previous={e['url']:e for e in json.loads(sidecar.read_text())['entries']} if sidecar.exists() else {}
    output=[];seen=set()
    for raw in text.read_text(encoding='utf-8-sig').splitlines():
        line=raw.strip()
        if not line:continue
        disabled=line.startswith('#')
        if disabled:line=line[1:].strip()
        url=normalize(line)
        if not url or url in seen:continue
        seen.add(url)
        item=previous.get(url,{'url':url,'groups':[]}).copy()
        if disabled:item['disabled']=True
        output.append(item)
    if not output:raise ValueError('No valid providers.txt entries; inventory unchanged')
    return output
