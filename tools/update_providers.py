#!/usr/bin/env python3
"""Refresh a private provider inventory from a privately configured UTF-8 text feed.

One http(s) endpoint URL per line; optional '#comment' and blank lines.
No authentication fields are copied to the inventory or logged.
"""
import ipaddress,json,os,re,sys,tempfile,urllib.request,subprocess
from pathlib import Path
from urllib.parse import urlsplit
ROOT=Path(__file__).resolve().parents[1]
CONFIG=ROOT/'config'
FEED=CONFIG/'provider-feed.json'
TARGET=CONFIG/'providers.json'
TEXT=CONFIG/'providers.txt'

def valid(url):
    p=urlsplit(url)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.query or p.fragment:return False
    try:
        ip=ipaddress.ip_address(p.hostname)
        if not ip.is_global:return False
    except ValueError:
        if p.hostname.lower() in ('localhost',) or '.' not in p.hostname:return False
    return True

def refresh():
    cfg=json.loads(FEED.read_text())
    url=cfg.get('url','')
    if not url or not valid(url):raise ValueError('Private provider-feed URL missing or invalid')
    request=urllib.request.Request(url,headers={'User-Agent':'StreamWatch-HostUpdater/1.0'})
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request,timeout=25) as response:
        if response.geturl()!=url:raise ValueError('Feed redirects are not permitted')
        raw=response.read(1024*1024+1)
    if len(raw)>1024*1024:raise ValueError('Feed exceeds configured one-MiB safety limit')
    old=json.loads(TARGET.read_text())['entries']
    existing={x['url']:x for x in old}
    entries=[];seen=set();vpn_section=False
    for line in raw.decode('utf-8-sig').splitlines():
        line=line.strip()
        if not line:continue
        if line.startswith('#'):
            heading=line.lower()
            if 'vpn users' in heading or '511 error' in heading:vpn_section=True
            elif 'hosts for anyone' in heading:vpn_section=False
            continue
        endpoint=line.split()[0].rstrip('/')+'/'
        if not valid(endpoint) or endpoint in seen:continue
        seen.add(endpoint)
        previous=existing.get(endpoint)
        if previous:
            item=previous.copy()
        else:
            item={'url':endpoint,'groups':['VPN'] if vpn_section else cfg.get('default_groups',[])}
        if vpn_section and 'VPN' not in item.get('groups',[]):item['groups']=list(item.get('groups',[]))+['VPN']
        entries.append(item)
    # Existing private decisions and VPN classifications always survive feed changes.
    for url,item in existing.items():
        if url not in seen and (item.get('disabled') or item.get('requires_spelling_confirmation') or 'VPN' in item.get('groups',[])):
            entries.append(item)
    if not entries or len(seen)<max(1,int(cfg.get('minimum_hosts',1))):raise ValueError('Feed empty or below minimum expected hosts; inventory unchanged')
    fd,tmp=tempfile.mkstemp(prefix='.providers-',dir=CONFIG)
    try:
        os.fchmod(fd,0o640)
        with os.fdopen(fd,'w') as f:
            json.dump({'entries':entries},f,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(tmp,TARGET)
        subprocess.run(['/usr/bin/setfacl','-m',f"u:{os.environ.get('STREAM_WATCH_SERVICE_USER','iptvmonitor')}:r",str(TARGET)],check=True)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    # Write text after successful validated JSON update; unchanged on failed fetch.
    lines=['# Stream Watch local host inventory. One URL per line; prefix # to disable.']
    lines.extend(('# ' if e.get('disabled') else '')+e['url'] for e in entries)
    fd,tmp=tempfile.mkstemp(prefix='.providers-text-',dir=CONFIG)
    try:
        os.fchmod(fd,0o640)
        with os.fdopen(fd,'w') as f:f.write('\n'.join(lines)+'\n')
        os.replace(tmp,TEXT)
        subprocess.run(['/usr/bin/setfacl','-m',f"u:{os.environ.get('STREAM_WATCH_SERVICE_USER','iptvmonitor')}:r",str(TEXT)],check=True)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
    print('Private inventory refreshed:',len(entries),'entries; disabled/VPN exceptions retained')
if __name__=='__main__':
    try:refresh()
    except Exception as error:
        print('Host update failed; existing inventory preserved:',type(error).__name__,file=sys.stderr)
        sys.exit(1)
