#!/usr/bin/env python3
"""LAN-only IPTV comparison coordinator, history and redacted HTTP API. Stdlib only."""
import argparse
import contextlib
import datetime as dt
import fcntl
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import random
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlencode, urlsplit

BASE = Path(os.environ.get('IPTV_MONITOR_BASE', '/srv/iptv-monitor'))
STATE = BASE / 'data/monitor'
APP = BASE / 'app'
UTC = dt.timezone.utc
WINDOWS = {'latest': None, '1h': 3600, '24h': 86400, '7d': 604800,
           '30d': 2592000, '90d': 7776000}
CATEGORY = None  # Channel selection is supplied by private settings
REASONS = {'http_401': 'Authentication denied', 'http_403': 'Provider denied access',
           'http_429': 'Provider rate limited the request', 'http_404': 'Channel or route not found',
           'http_500': 'Provider server error', 'http_502': 'Provider gateway error',
           'http_503': 'Provider unavailable', 'http_504': 'Provider gateway timed out',
           'read_timeout': 'Stream stopped delivering data', 'connection_error': 'Connection failed',
           'early_end': 'Stream ended early', 'invalid_ts': 'Response was not valid TS data',
           'unexpected_content': 'Provider returned text or a playlist instead of a TS stream',
           'stream_error': 'Stream could not be measured', 'hard_timeout': 'Connection cap reached',
           'worker_error': 'Worker returned no usable measurement', 'cancelled': 'Cancelled',
           'api_unavailable': 'Channel catalog unavailable', 'missing_channel': 'Matching channel absent',
           'ambiguous_channel': 'Matching channel name ambiguous', 'cleanup_failure': 'Local cleanup unverified'}


REASONS.update(dns_error='Hostname could not be resolved',connection_refused='Endpoint refused the connection',
               connect_timeout='Connection timed out',invalid_api_json='Account API returned a non-JSON response',
               api_redirect_blocked='Account API redirected elsewhere; credentials were not forwarded',
               api_response_too_large='Account API response exceeded the size limit')

def label(value, limit=180):
    return ''.join(c if c.isprintable() else '?' for c in str(value))[:limit]


def key(value):
    return ' '.join(str(value).casefold().split())


def stamp(value=None):
    return dt.datetime.fromtimestamp(value or time.time(), UTC).isoformat(timespec='seconds')


class Blocked(Exception):
    pass


class StopRun(Exception):
    pass


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS runs (
              id TEXT PRIMARY KEY, started REAL, ended REAL, status TEXT, source TEXT, scope TEXT,
              mode TEXT DEFAULT 'light',
              channels TEXT DEFAULT '[]', total INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
              message TEXT DEFAULT '', usable INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS attempts (
              id INTEGER PRIMARY KEY, run_id TEXT, endpoint TEXT, channel_key TEXT, channel_name TEXT,
              channel_id TEXT, at REAL, status TEXT, reason TEXT, startup REAL, gap REAL, mbps REAL,
              bytes INTEGER, duration REAL, cleanup INTEGER, fatal INTEGER DEFAULT 0, kind TEXT DEFAULT 'stream');
            CREATE INDEX IF NOT EXISTS attempts_run ON attempts(run_id);
            CREATE INDEX IF NOT EXISTS attempts_history ON attempts(at,endpoint,channel_key);
            CREATE TABLE IF NOT EXISTS channels (
              key TEXT PRIMARY KEY, name TEXT, excluded INTEGER DEFAULT 0, excluded_at REAL,
              reason TEXT, evidence_after REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            ''')
            if 'kind' not in {r[1] for r in c.execute('PRAGMA table_info(attempts)')}:
                c.execute("ALTER TABLE attempts ADD COLUMN kind TEXT DEFAULT 'stream'")
                c.execute("UPDATE attempts SET kind='light' WHERE channel_key='account api availability'")
            if 'mapping' not in {r[1] for r in c.execute('PRAGMA table_info(attempts)')}:
                c.execute("ALTER TABLE attempts ADD COLUMN mapping TEXT DEFAULT 'catalog'")
            for column,definition in [('retry_count','INTEGER DEFAULT 0'),('retry_history',"TEXT DEFAULT '[]'"),('quality',"TEXT DEFAULT '{}'")]:
                if column not in {r[1] for r in c.execute('PRAGMA table_info(attempts)')}:
                    c.execute('ALTER TABLE attempts ADD COLUMN '+column+' '+definition)

    @contextlib.contextmanager
    def db(self):
        c = sqlite3.connect(str(self.path), timeout=10)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def get(self, name, default=None):
        with self.db() as c:
            row = c.execute('SELECT value FROM meta WHERE key=?', (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, name, value):
        with self.db() as c:
            c.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (name, json.dumps(value)))

    def attempts(self, run_id):
        with self.db() as c:
            return [dict(x) for x in c.execute('SELECT * FROM attempts WHERE run_id=? ORDER BY id', (run_id,))]

    def record(self, run_id, endpoint, channel, result):
        ck = key(channel['name'])
        fields = (run_id, endpoint, ck, label(channel['name']), str(channel.get('stream_id', '')),
                  time.time(), result['status'], result.get('reason'), result.get('startup_seconds'),
                  result.get('longest_read_gap_seconds'), result.get('average_mbps'),
                  result.get('bytes_received'), result.get('sample_seconds'),
                  int(result.get('local_cleanup_verified', True)), int(result.get('fatal', False)),
                  'light' if ck=='account api availability' else 'stream',result.get('mapping','catalog'),result.get('retry_count',0),json.dumps(result.get('retry_history',[])))
        with self.db() as c:
            c.execute('INSERT INTO attempts (run_id,endpoint,channel_key,channel_name,channel_id,at,status,reason,startup,gap,mbps,bytes,duration,cleanup,fatal,kind,mapping,retry_count,retry_history) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', fields)
            c.execute('UPDATE attempts SET quality=? WHERE id=last_insert_rowid()', (json.dumps(result.get('quality',{})),))
            c.execute('INSERT OR IGNORE INTO channels(key,name) VALUES (?,?)', (ck, label(channel['name'])))
            c.execute('UPDATE runs SET done=done+1 WHERE id=?', (run_id,))

    def excluded(self):
        with self.db() as c:
            return {r[0] for r in c.execute('SELECT key FROM channels WHERE excluded=1')}

    def learn(self, now=None):
        now = now or time.time()
        # A channel failure counts only alongside a different successful channel on the
        # same endpoint and run. Widespread outages never create dead-channel evidence.
        with self.db() as c:
            channels = c.execute('SELECT * FROM channels WHERE excluded=0').fetchall()
            for ch in channels:
                cutoff = max(now-90*86400, ch['evidence_after'] or 0)
                successes = c.execute("SELECT COUNT(*) FROM attempts WHERE channel_key=? AND at>=? AND status='completed'", (ch['key'], cutoff)).fetchone()[0]
                if successes:
                    continue
                failures = c.execute('''SELECT a.at,a.endpoint,a.run_id FROM attempts a
                    JOIN runs r ON r.id=a.run_id
                    WHERE a.channel_key=? AND a.at>=? AND a.status='failed'
                    AND a.reason IN ('early_end','read_timeout','invalid_ts','unexpected_content','http_404','stream_error')
                    AND a.cleanup=1 AND a.fatal=0 AND r.status='completed' AND a.kind='stream' AND a.mapping='catalog'
                    AND EXISTS (SELECT 1 FROM attempts b JOIN runs rb ON rb.id=b.run_id
                      WHERE b.endpoint=a.endpoint AND b.channel_key<>a.channel_key AND b.status='completed'
                      AND b.kind='stream' AND b.mapping='catalog' AND b.at BETWEEN a.at-43200 AND a.at+43200)''', (ch['key'], cutoff)).fetchall()
                if not failures:
                    continue
                days = {dt.datetime.fromtimestamp(f['at'], UTC).date() for f in failures}
                if (len(days) >= 6 and len({f['run_id'] for f in failures}) >= 6
                    and len({f['endpoint'] for f in failures}) >= 2
                    and max(f['at'] for f in failures)-min(f['at'] for f in failures) >= 30*86400):
                    c.execute('UPDATE channels SET excluded=1,excluded_at=?,reason=? WHERE key=?',
                              (now, 'Repeated failures on at least six days over 30+ days, across two endpoints; other channels worked and no success in the last 90 days.', ch['key']))

    def retention(self):
        with self.db() as c:
            cutoff = time.time()-180*86400
            c.execute('DELETE FROM attempts WHERE at<?', (cutoff,))
            c.execute('DELETE FROM runs WHERE ended<?', (cutoff,))
        # Exclusions and explicit restore watermarks are retained indefinitely.


def eligible(entries, scope, settings=None):
    settings = settings or {}
    selected = []
    for e in entries:
        if e.get('disabled') or e.get('requires_spelling_confirmation'):
            continue
        if e.get('groups') == ['VPN']:
            continue
        if scope == 'cf' and settings.get('endpoint_group','') not in e.get('groups', []):
            continue
        if scope == 'single' and e['url'] != settings.get('reference_endpoint',settings.get('initial_test_endpoint')):
            continue
        selected.append(e['url'])
    return selected


class Monitor:
    def __init__(self, base=BASE):
        self.base = Path(base)
        self.state = self.base/'data/monitor'
        self.store = Store(self.state/'history.sqlite3')
        from inventory import load
        self.entries = load(self.base)
        self.settings = json.loads((self.base/'config/settings.json').read_text())
        self.mutex = threading.RLock()
        self.cancel = threading.Event()
        self.thread = None
        self.shutting_down = False
        self.last_request = 0.0
        self.token = secrets.token_urlsafe(32)
        self.worker_path = self.base/'app/stream_worker.py'
        self.gap = 10
        self.retry_delay = 10
        self.credential = None
        self.stop_scheduler = threading.Event()
        self.login_auto = None
        self.login_auto_stop = threading.Event()
        self.login_auto_thread = None
        self.run_deadline = None
        self.stream_connection_cap = 75
        # An external diagnostic coordinator may hold the same stream lock.
        # Never mark its live run interrupted just because the web service starts.
        with open(self.base/'data/single-test.lock','a') as recovery:
            try:
                fcntl.flock(recovery,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                with self.store.db() as c:
                    c.execute("UPDATE runs SET status='interrupted',ended=?,message='Previous coordinator exited before completion.' WHERE status IN ('running','queued')",(time.time(),))
                self.store.set('active_run',None)
        self.import_legacy()

    def reload_inventory(self):
        from inventory import load
        entries=load(self.base)
        if not isinstance(entries,list):
            raise ValueError('Invalid shared endpoint inventory')
        self.entries=entries
        return entries

    def import_legacy(self):
        path = self.state/'initial-single-test.json'
        if path.exists() and not self.store.get('legacy'):
            data = json.loads(path.read_text())
            allow = ('endpoint','channel','timestamp_utc','startup_seconds','sample_seconds',
                     'average_mbps','longest_read_gap_seconds','bytes_received','local_cleanup_verified')
            self.store.set('legacy', {k:data.get(k) for k in allow})

    def credentials(self):
        if self.credential is None:
            directory = os.environ.get('CREDENTIALS_DIRECTORY')
            if not directory:
                raise StopRun('Encrypted runtime credentials are unavailable. No provider request made.')
            data = json.loads((Path(directory)/'iptv-login').read_text())
            if not all(isinstance(data.get(k), str) and data[k] for k in ('username','password')):
                raise StopRun('Saved credential is incomplete.')
            self.credential = {k:data[k] for k in ('username','password')}
        return self.credential

    def check_budget(self):
        if self.run_deadline is not None and time.monotonic() >= self.run_deadline:
            raise StopRun('30-minute run budget reached; remaining servers were not tested.')

    def pause(self):
        self.check_budget()
        remaining = self.gap - (time.monotonic()-self.last_request)
        if remaining > 0 and self.cancel.wait(remaining):
            raise StopRun('Cancelled by user.')
        if self.cancel.is_set():
            raise StopRun('Cancelled by user.')
        self.last_request = time.monotonic()

    def child(self, url, api=False, limit=16384, stream_bytes=None):
        self.pause()
        command = [sys.executable, str(self.worker_path)] + (['--api'] if api else [])
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        output = b''
        failure = None
        deadline = time.monotonic() + (15 if api else self.stream_connection_cap)
        payload = (json.dumps({'url':url,'limit':limit,'max_bytes':stream_bytes,'sample_seconds':30})+'\n').encode()
        try:
            while True:
                try:
                    output, _ = process.communicate(input=payload, timeout=.2)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
                    if self.run_deadline is not None and time.monotonic() >= self.run_deadline:
                        failure = 'run_budget'
                        break
                    if self.cancel.is_set():
                        failure = 'cancelled'
                        break
                    if time.monotonic() >= deadline:
                        failure = 'hard_timeout'
                        break
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.store.set('cleanup_blocked', True)
                self.store.set('alert', 'CRITICAL: owned worker did not exit; all further tests blocked. Check server before clearing this condition.')
                raise StopRun('Local cleanup could not be verified. Testing stopped.')
            finally:
                for pipe in (process.stdin,process.stdout):
                    if pipe and not pipe.closed:
                        pipe.close()
            # Keep a full pause after disconnection, not just between request starts.
            self.last_request = time.monotonic()
        if failure:
            result = {'status':'failed','reason':failure,'fatal':False}
        else:
            try:
                result = json.loads(output)
                if not isinstance(result,dict) or result.get('status') not in ('completed','failed','incomplete'):
                    raise ValueError()
            except Exception:
                result = {'status':'failed','reason':'hard_timeout' if process.returncode==124 else 'worker_error','fatal':False}
        result['local_cleanup_verified'] = True
        if failure == 'run_budget':
            raise StopRun('30-minute run budget reached; active worker closed; remaining servers were not tested.')
        if not api:
            result.setdefault('quality', {})['target_seconds'] = 30
        return result

    def request(self,url,api=False,limit=16384):
        transient={'connection_error','connection_refused','connect_timeout','read_timeout',
                   'hard_timeout','early_end','dns_temporary','http_408','http_500','http_502','http_503','http_504'}
        history=[]
        result=None
        for attempt in range(3):
            self.check_budget()
            if attempt:
                rid=self.store.get('active_run')
                if rid:
                    failure_reason = str(result.get('reason') or 'unknown') if result else 'unknown'
                    self.update_run(rid,message='Check failed at '+str(urlsplit(url).hostname)+
                                    f' ({failure_reason}); retry {attempt}/2 after request spacing')
            result=self.child(url,api=api,limit=limit,stream_bytes=None)
            history.append({k:result.get(k) for k in ('status','reason','bytes_received','sample_seconds','startup_seconds','longest_read_gap_seconds','average_mbps','quality','sample_limit')})
            if result.get('status')=='completed' or result.get('fatal') or str(result.get('reason','')).split(' [',1)[0] not in transient:
                break
        if result is None:
            result={'status':'failed','reason':'worker_error','fatal':False,'local_cleanup_verified':True}
        result['retry_count']=max(0,len(history)-1)
        result['retry_history']=history
        if not api:
            result.setdefault('quality',{})['attempt_bytes_total']=sum(x.get('bytes_received') or 0 for x in history)
        return result

    def api(self, endpoint, action=None, category=None):
        params = dict(self.credentials())
        if action:
            params['action'] = action
        if category is not None:
            params['category_id'] = category
        result = self.request(endpoint.rstrip('/')+'/player_api.php?'+urlencode(params), api=True,
                            limit=16384 if action is None else 524288)
        if result.get('fatal'):
            if result.get('reason')!='http_429' and endpoint!=self.settings.get('reference_endpoint',self.settings.get('initial_test_endpoint')):
                    raise Blocked(result.get('reason','http_403'))
            self.store.set('provider_paused', True)
            self.store.set('alert', REASONS.get(result.get('reason'),'Provider denied request')+'; further testing paused.')
            raise StopRun('Provider denied or rate limited a request. Testing paused.')
        if result['status'] != 'completed':
            raise Blocked(result.get('reason','api_unavailable'))
        data = result.get('data')
        if isinstance(data, dict) and isinstance(data.get('user_info'), dict):
            user = data['user_info']
            if str(user.get('auth')) != '1' or str(user.get('status')) != 'Active':
                if endpoint!=self.settings.get('reference_endpoint',self.settings.get('initial_test_endpoint')):
                    raise Blocked('http_401')
                self.store.set('provider_paused', True)
                self.store.set('alert', 'Authentication denied or account inactive; tests paused.')
                raise StopRun('Authentication denied or account inactive.')
        return data

    def light(self, endpoint):
        params=dict(self.credentials())
        result=self.request(endpoint.rstrip('/')+'/player_api.php?'+urlencode(params),api=True)
        if result.get('status')=='completed':
            data=result.get('data',{})
            user=data.get('user_info',{}) if isinstance(data,dict) else {}
            if not isinstance(user,dict) or str(user.get('auth'))!='1' or str(user.get('status'))!='Active':
                result={'status':'failed','reason':'http_401','fatal':True,'local_cleanup_verified':True}
            else:
                result={k:v for k,v in result.items() if k!='data'}
                result.update(startup_seconds=result.get('response_seconds'),bytes_received=result.get('response_bytes'))
        return result

    def catalog(self, endpoint):
        cache=self.store.get('catalog:'+endpoint)
        if cache and time.time()-cache['at']<86400:
            return cache['channels'],cache['category']
        categories = self.api(endpoint,'get_live_categories')
        if not isinstance(categories,list):
            raise Blocked('api_unavailable')
        exact = [c for c in categories if isinstance(c,dict) and key(c.get('category_name')) == key(self.settings.get('channel_category',''))]
        if not exact:
            exact = [c for c in categories if isinstance(c,dict) and
                     bool(self.settings.get('channel_category_prefix')) and key(c.get('category_name','')).startswith(key(self.settings['channel_category_prefix']))]
        if len(exact) != 1:
            raise Blocked('api_unavailable')
        category = exact[0]
        cid = str(category.get('category_id',''))
        if not cid.isdigit():
            raise Blocked('api_unavailable')
        channels = self.api(endpoint,'get_live_streams',cid)
        if not isinstance(channels,list):
            raise Blocked('api_unavailable')
        result = {}
        for ch in channels:
            if (not isinstance(ch,dict) or str(ch.get('category_id')) != cid
                or not str(ch.get('stream_id','')).isdigit() or not ch.get('name')):
                continue
            ck = key(ch['name'])
            entry = {'name':label(ch['name']), 'stream_id':str(ch['stream_id']), 'key':ck}
            # Never silently conflate duplicate channel names.
            if ck in result:
                result[ck] = None
            else:
                result[ck] = entry
        category_name=label(category.get('category_name'))
        self.store.set('catalog:'+endpoint,dict(at=time.time(),channels=result,category=category_name))
        return result, category_name

    def update_run(self, rid, **values):
        with self.store.db() as c:
            c.execute('UPDATE runs SET '+','.join(k+'=?' for k in values)+' WHERE id=?', (*values.values(),rid))

    def start(self, scope='all', source='manual', mode='hybrid', override_cooldown=False):
        with self.mutex:
            self.reload_inventory()
            if self.shutting_down:
                raise Blocked('Service is stopping.')
            if self.thread and self.thread.is_alive():
                return {'state':'running','run_id':self.store.get('active_run')}
            if self.store.get('cleanup_blocked') or (self.base/'data/cleanup-blocked').exists():
                raise Blocked('Local cleanup needs review; testing blocked.')
            if self.store.get('provider_paused'):
                raise Blocked('Provider denial or rate limit paused tests. Resolve it before resuming.')
            if scope not in ('all','cf','single','retry_incomplete'):
                raise Blocked('Unknown endpoint scope.')
            if mode not in ('light','stream','hybrid'):
                raise Blocked('Unknown test mode.')
            if source=='automatic' and mode=='stream':
                raise Blocked('Standalone stream tests are manual only; routine playback is limited to the small rotating subset.')
            if source == 'manual':
                remaining = self.store.get('manual_available_at',0)-time.time()
                if override_cooldown:
                    if remaining <= 0:
                        raise Blocked('Cooldown has expired; use Check now.')
                    if self.store.get('cooldown_override_used_for',0)==self.store.get('manual_available_at',0):
                        raise Blocked('This cooldown period has already used its one-time override. Wait for its original expiry.')
                elif remaining > 0:
                    raise Blocked('Next manual run available at '+stamp(time.time()+remaining)+'.')
                if self.store.get('retry_at',0)>time.time():
                    raise Blocked('Previous run failed; brief retry backoff is still active.')
            if override_cooldown and source!='manual':
                raise Blocked('Cooldown override is for an explicit manual run only.')
            lock = open(self.base/'data/single-test.lock','a')
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                raise Blocked('A supervised SSH test already owns the stream lock.')
            rid = secrets.token_hex(8)
            try:
                if override_cooldown:
                    source='manual_override'
                with self.store.db() as c:
                    c.execute('INSERT INTO runs(id,started,status,source,scope,mode,message) VALUES (?,?,?,?,?,?,?)',
                              (rid,time.time(),'queued',source,scope,mode,'Preparing lightweight check' if mode=='light' else 'Preparing stream spot check'))
                    if override_cooldown:
                        c.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)',
                                  ('cooldown_override_used_for',json.dumps(self.store.get('manual_available_at',0))))
                self.store.set('active_run',rid)
                self.cancel.clear()
                self.thread = threading.Thread(target=self.run,args=(rid,scope,source,lock,mode),daemon=True)
                self.thread.start()
            except Exception:
                lock.close()
                with self.store.db() as c:
                    if override_cooldown:
                        c.execute('DELETE FROM meta WHERE key=?',('cooldown_override_used_for',))
                    c.execute("UPDATE runs SET status='failed',ended=?,message='Run could not start; cooldown unchanged.' WHERE id=?",(time.time(),rid))
                self.store.set('active_run',None)
                self.thread=None
                raise
            return {'state':'queued','run_id':rid}

    def run(self, rid, scope, source, lock, mode='hybrid'):
        self.run_deadline = time.monotonic()+1800
        usable = 0
        state = 'failed'
        message = ''
        try:
            # Login availability checks must revisit historically rejected hosts.
            # A previous HTTP 401 is not proof the host remains unavailable.
            endpoints = eligible(self.entries,'all' if scope=='retry_incomplete' else scope,self.settings)
            if scope=='retry_incomplete':
                targets=set(self.store.get('retry_targets',[]))
                endpoints=[e for e in endpoints if e in targets]
                if not endpoints: raise StopRun('No eligible targeted retry endpoints.')
            availability_count=len(endpoints)
            seed = self.settings.get('reference_endpoint',self.settings.get('initial_test_endpoint'))
            light_success=[]
            light_results={}
            if mode in ('light','hybrid'):
                self.update_run(rid,status='running',total=len(endpoints),message='Small authenticated requests; no streams open')
                # Confirmed endpoint first; rotate the rest so an early denial does not
                # repeatedly target the same untested URL on subsequent explicit runs.
                others=[e for e in endpoints if e!=seed]
                random.SystemRandom().shuffle(others)
                endpoints=([seed] if seed in endpoints else [])+others
                for endpoint in endpoints:
                    self.update_run(rid,message='Checking availability: '+endpoint)
                    result=self.light(endpoint)
                    light_results[endpoint]=result
                    self.store.record(rid,endpoint,{'name':'Account API availability','stream_id':''},result)
                    if result.get('fatal'):
                        if result.get('reason')!='http_429' and endpoint!=seed:
                            continue
                        self.store.set('provider_paused',True)
                        self.store.set('alert',REASONS.get(result.get('reason'),'Provider rejection')+'; further requests paused.')
                        raise StopRun('Provider rejected or rate limited a request. No stream opened.')
                    if result['status']=='completed':
                        usable+=1
                        light_success.append(endpoint)
                if mode=='light':
                    state='completed'
                    message='Availability check finished. No streams opened; playback quality was not measured.'
                    return
            # Every selected endpoint receives an explicit stream result. An API
            # check alone never masquerades as a stream measurement.
            if mode=='hybrid':
                if seed not in light_success:
                    raise StopRun('Reference API unavailable; playback subset skipped. Availability results saved.')
            self.update_run(rid,status='running',message='Loading cached entertainment category and selecting one channel')
            # Counts are advisory, as explicitly clarified by the account owner.
            if mode!='hybrid':
                account = self.api(seed)
                if not isinstance(account,dict) or str(account.get('user_info',{}).get('auth')) != '1':
                    raise StopRun('Authentication response did not confirm access.')
            catalog, category_name = self.catalog(seed)
            pool = [ch for ck,ch in catalog.items() if ch and ck not in self.store.excluded()]
            if not pool:
                raise StopRun('No unambiguous, eligible entertainment channels.')
            previous = set(self.store.get('last_channel_keys',[]))
            fresh = [ch for ch in pool if ch['key'] not in previous]
            chosen = random.SystemRandom().sample(fresh if fresh else pool,1)
            self.store.set('last_channel_keys',[c['key'] for c in chosen])
            self.update_run(rid,channels=json.dumps(chosen),total=(availability_count if mode=='hybrid' else 0)+len(endpoints),
                            message='Selected one shared channel from '+category_name)
            random.SystemRandom().shuffle(endpoints)
            caches = {seed:catalog}
            for endpoint in endpoints:
                if self.cancel.is_set():
                    raise StopRun('Cancelled by user.')
                self.update_run(rid,message='Measuring '+endpoint)
                prior=light_results.get(endpoint,{})
                if prior.get('reason') in ('dns_error','http_401','http_403','http_429'):
                    self.store.record(rid,endpoint,chosen[0],{'status':'unavailable','reason':prior['reason'],'mapping':'not_opened'})
                    continue
                mapping='catalog'
                try:
                    if endpoint not in caches:
                        caches[endpoint], _ = self.catalog(endpoint)
                    endpoint_catalog = caches[endpoint]
                except Blocked as error:
                    reason=str(error) if str(error) in REASONS else 'api_unavailable'
                    if reason in ('dns_error','http_401','http_403','http_429'):
                        self.store.record(rid,endpoint,chosen[0],{'status':'unavailable','reason':reason,'mapping':'not_opened'})
                        continue
                    # A missing account API does not prove the stream route failed.
                    # The reference ID can test delivery, but identity is unverified
                    # and must not enter strict matched-channel comparisons.
                    endpoint_catalog={ch['key']:ch for ch in chosen}
                    mapping='reference_id'
                for channel in chosen:
                    if self.cancel.is_set():
                        raise StopRun('Cancelled by user.')
                    match = endpoint_catalog.get(channel['key'],'absent')
                    if match == 'absent' or match is None:
                        self.store.record(rid,endpoint,channel,{'status':'unavailable','reason':'missing_channel' if match=='absent' else 'ambiguous_channel'})
                        continue
                    c = self.credentials()
                    url = endpoint.rstrip('/')+'/live/'+quote(c['username'],safe='')+'/'+quote(c['password'],safe='')+'/'+match['stream_id']+'.ts'
                    result = self.request(url)
                    result['mapping']=mapping
                    self.store.record(rid,endpoint,match,result)
                    if result.get('fatal'):
                        if result.get('reason')!='http_429' and endpoint!=seed:
                            continue
                        self.store.set('provider_paused',True)
                        self.store.set('alert',REASONS.get(result.get('reason'),'Provider rejection')+'; all further tests paused.')
                        raise StopRun('Provider rejected or rate limited a stream. Testing paused.')
                    if result['status']=='completed':
                        usable += 1
            state = 'completed'
            stream=[a for a in self.store.attempts(rid) if a['kind']=='stream']
            delivered=sum(a['status']=='completed' for a in stream)
            unavailable=sum(a['status']=='unavailable' for a in stream)
            failed=sum(a['status']=='failed' for a in stream)
            incomplete=sum(a['status']=='incomplete' for a in stream)
            message=f'Finished selected scope: {delivered}/{len(stream)} delivered stream data; {failed} stream requests failed; {incomplete} samples incomplete; {unavailable} could not be opened or matched. All owned workers closed.'
        except StopRun as error:
            if '30-minute run budget' in str(error):
                recorded={a['endpoint'] for a in self.store.attempts(rid) if a['kind']=='stream'}
                if mode!='light' and 'chosen' in locals():
                    for endpoint in endpoints:
                        if endpoint not in recorded:
                            self.store.record(rid,endpoint,chosen[0],{'status':'unavailable','reason':'run_budget','mapping':'not_opened'})
            state = 'cancelled' if self.cancel.is_set() else ('partial' if usable else 'failed')
            message = str(error)
        except Blocked as error:
            message = REASONS.get(str(error),'Initial channel catalog unavailable; no run completed.')
        except Exception:
            state = 'partial' if usable else 'failed'
            message = 'Local operation failed; details suppressed to protect credentials. Check service and storage.'
        finally:
            try:
                ended = time.time()
                self.update_run(rid,status=state,ended=ended,message=message,usable=usable)
                if source in ('manual','manual_override') and usable and state in ('completed','partial'):
                    if source=='manual':
                        self.store.set('manual_available_at',ended+7200)
                    # An override consumes its current window's allowance only.
                    # It must never extend or replace that window's expiry.
                    self.store.set('failed_attempts',0)
                    self.store.set('retry_at',0)
                elif not usable:
                    n = self.store.get('failed_attempts',0)+1
                    self.store.set('failed_attempts',n)
                    self.store.set('retry_at',ended+min(300,30*2**min(n-1,4)))
                self.store.learn()
                self.store.retention()
            finally:
                self.run_deadline=None
                self.store.set('active_run',None)
                lock.close()

    def login_state(self):
        a=self.login_auto
        return dict(a) if a else {'enabled':False,'pass':0,'limit':3,'next_at':None,'run_ids':[]}

    def login_launch(self, auto=False):
        if self.login_auto and self.login_auto.get('enabled') and not auto:
            raise Blocked('Automatic login sequence already active.')
        return self.start('all',source='login_check',mode='light')

    def login_auto_control(self, enabled):
        with self.mutex:
            if not enabled:
                self.login_auto_stop.set()
                if self.login_auto:
                    self.login_auto['enabled']=False
                    self.login_auto['next_at']=None
                return self.login_state()
            if self.login_auto and self.login_auto.get('enabled'):
                raise Blocked('Three-pass login sequence already active.')
            if self.store.get('active_run'):
                raise Blocked('A check is already running. Wait for it to finish.')
            # Continue the most recent completed pass rather than erasing it.
            with self.store.db() as conn:
                previous=conn.execute("SELECT id,started FROM runs WHERE mode='light' AND status='completed' ORDER BY started DESC LIMIT 1").fetchone()
            seed=[previous['id']] if previous else []
            started=previous['started'] if previous else None
            self.login_auto_stop.clear()
            self.login_auto={'enabled':True,'pass':len(seed),'limit':3,'next_at':None,'run_ids':seed,'started_at':started}
            self.login_auto_thread=threading.Thread(target=self._login_auto_loop,daemon=True)
            self.login_auto_thread.start()
            return self.login_state()

    def _login_auto_loop(self):
        try:
            for number in range(self.login_auto['pass']+1,4):
                if self.login_auto_stop.is_set() or self.shutting_down:break
                # No overlap; wait until at least two minutes after the previous pass started.
                if self.login_auto.get('started_at'):
                    due=max(time.time(),self.login_auto['started_at']+120)
                    self.login_auto['next_at']=due
                    if self.login_auto_stop.wait(max(0,due-time.time())):break
                while self.store.get('active_run'):
                    if self.login_auto_stop.wait(0.5):break
                if self.login_auto_stop.is_set() or self.shutting_down:break
                try:
                    run=self.login_launch(auto=True)
                except Blocked as exc:
                    self.login_auto['error']=str(exc)
                    break
                self.login_auto.update(pass_=number,pass_number=number,pass_count=number,started_at=time.time(),next_at=None)
                self.login_auto['pass']=number
                self.login_auto['run_ids'].append(run['run_id'])
                while self.store.get('active_run')==run['run_id']:
                    if self.login_auto_stop.wait(0.5):break
                if self.login_auto_stop.is_set() or self.shutting_down:break
                with self.store.db() as conn:
                    state=conn.execute('SELECT status FROM runs WHERE id=?',(run['run_id'],)).fetchone()
                if not state or state['status']!='completed':
                    self.login_auto['error']='Pass stopped; remaining passes skipped.'
                    break
        finally:
            if self.login_auto:
                self.login_auto['enabled']=False
                self.login_auto['next_at']=None

    def scheduler(self):
        due = max(time.time(),self.store.get('next_scheduled_at',0) or time.time()+21600)
        self.store.set('next_scheduled_at',due)
        while not self.stop_scheduler.wait(1):
            due = self.store.get('next_scheduled_at',due)
            if time.time()<due:
                continue
            due = time.time()+21600
            self.store.set('next_scheduled_at',due)
            if not self.store.get('schedule_enabled',False):
                continue
            try:
                self.start(self.store.get('schedule_scope','all'),'automatic',mode='hybrid')
            except Blocked:
                pass

    def schedule(self, enabled, scope):
        # Owner authorized six-hour unattended checks; failures remain visible in Admin.
        if scope not in ('all','cf','single'):
            raise Blocked('Unknown endpoint scope.')
        self.store.set('schedule_enabled',bool(enabled))
        self.store.set('schedule_scope',scope)

    def report(self, window='latest', mode='light'):
        self.reload_inventory()
        window = window if window in WINDOWS else 'latest'
        with self.store.db() as c:
            runs = [dict(r) for r in c.execute('SELECT * FROM runs ORDER BY started DESC LIMIT 30')]
            availability=self.availability(c,window)
            if mode=='light':
                rows=[]
            elif window=='latest':
                selected = next((r for r in runs if r['mode'] in (mode,'hybrid') and (mode!='stream' or r['channels']!='[]')),None)
                rows = [dict(r) for r in c.execute('SELECT * FROM attempts WHERE run_id=? AND kind=?', (selected['id'],mode))] if selected else []
            else:
                rows = [dict(r) for r in c.execute('SELECT a.* FROM attempts a WHERE a.at>=? AND a.kind=?',(time.time()-WINDOWS[window],mode))]
            exclusions = [dict(r) for r in c.execute('SELECT * FROM channels WHERE excluded=1 ORDER BY excluded_at DESC')]
            recent = [dict(r) for r in c.execute('SELECT a.*,r.status AS run_status FROM attempts a JOIN runs r ON r.id=a.run_id ORDER BY a.id DESC LIMIT 150')]
        rank = availability if mode=='light' else rankings(rows,mode,self.settings.get('reference_endpoint',self.settings.get('initial_test_endpoint')))
        for r in runs:
            r['channels'] = json.loads(r['channels'])
        now=time.time()
        return {'window':window,'mode':mode,'now':now,'rankings':rank,'availability_rankings':availability,'runs':runs,'recent':recent,'excluded':exclusions,
                'active_run':self.store.get('active_run'), 'manual_available_at':self.store.get('manual_available_at',0),
                'cooldown_override_available':self.store.get('manual_available_at',0)>now and self.store.get('cooldown_override_used_for',0)!=self.store.get('manual_available_at',0),
                'cooldown_override_used':self.store.get('manual_available_at',0)>now and self.store.get('cooldown_override_used_for',0)==self.store.get('manual_available_at',0),
                'retry_at':self.store.get('retry_at',0),'schedule_enabled':self.store.get('schedule_enabled',False),
                'next_scheduled_at':self.store.get('next_scheduled_at'),'sample_target_seconds':30,'schedule_interval_seconds':21600,'run_budget_seconds':1800,'stream_connection_cap_seconds':75,'stream_byte_budget':None,
                'alert':self.store.get('alert'),'provider_paused':self.store.get('provider_paused',False),
                'cleanup_blocked':self.store.get('cleanup_blocked',False),
                'scope_counts':{s:len(eligible(self.entries,s,self.settings)) for s in ('all','cf','single')},
                'inventory':[dict(url=e['url'],groups=e.get('groups',[]),
                                  excluded_reason=('Disabled by owner' if e.get('disabled') else 'Hostname spelling not confirmed' if e.get('requires_spelling_confirmation') else 'VPN-only; no VPN route configured' if e.get('groups')==['VPN'] else None)) for e in self.entries],
                'legacy':self.store.get('legacy'), 'csrf':self.token,
                'unattended_gate':'Every selected endpoint gets a bounded stream check (30 seconds each; no media byte ceiling; 30-minute run budget).',
                'channel_health':self.channel_health(), 'login_auto':self.login_state()}

    def availability(self,c,window):
        # Aggregate months of availability data inside SQLite rather than materializing
        # hundreds of thousands of Python row dictionaries on each page refresh.
        if window=='latest':
            latest=c.execute("SELECT a.run_id FROM attempts a JOIN runs r ON r.id=a.run_id WHERE a.kind='light' ORDER BY r.started DESC LIMIT 1").fetchone()
            if not latest:
                return []
            where='run_id=?';params=(latest[0],)
        else:
            where='at>=?';params=(time.time()-WINDOWS[window],)
        rows=c.execute("SELECT endpoint,COUNT(*) AS n,SUM(status='completed') AS ok,AVG(CASE WHEN status='completed' THEN startup END) AS response,MAX(at) AS last_at FROM attempts WHERE kind='light' AND "+where+' GROUP BY endpoint',params)
        result=[]
        for row in rows:
            n=row['n'];ok=row['ok'];response=row['response']
            result.append(dict(endpoint=row['endpoint'],score=round(100*ok/n-min(10,response or 0),1),
                               matched_samples=n,attempts=n,measured=n,successes=ok,success_percent=round(100*ok/n,1),
                               unavailable=0,startup=round(response,3) if response is not None else None,
                               gap=None,mbps=None,last_at=row['last_at'],
                               confidence='Preliminary' if n<9 else 'Growing evidence' if n<30 else 'Established sample',
                               failure_label='Unavailable in sampled checks' if not ok else None))
        return sorted(result,key=lambda r:(-r['score'],r['endpoint']))

    def channel_health(self):
        with self.store.db() as c:
            return [dict(r) for r in c.execute('''SELECT a.channel_key,a.channel_name,COUNT(*) AS attempts,
                 SUM(a.status='completed') AS successes,MAX(a.at) AS last_at
                 FROM attempts a JOIN runs r ON r.id=a.run_id WHERE a.kind='stream' AND a.at>=?
                 GROUP BY a.channel_key ORDER BY last_at DESC''',(time.time()-90*86400,))]


def rankings(rows, mode='stream', reference_endpoint=None):
    # Only compare identical (run, channel) cells. Missing catalog cells are visible,
    # but do not masquerade as measured channel failures.
    groups = {}
    for row in rows:
        groups.setdefault(row['endpoint'],[]).append(row)
    endpoints = list(groups)
    cells = {e:{(r['run_id'],r['channel_key']):r for r in rs if r['status'] in ('completed','failed') and r.get('mapping','catalog')=='catalog'} for e,rs in groups.items()}
    # A single endpoint's own observations are useful but not a comparison.
    # Stream runs contain a fixed reference plus one challenger. Use matched
    # cells against that reference, never unrelated random channel samples.
    reference=reference_endpoint
    reference_cells=cells.get(reference,{})
    result=[]
    for endpoint, samples in groups.items():
        measured=[r for r in samples if r['status'] in ('completed','failed')]
        common=set(cells[endpoint]) & set(reference_cells)
        if endpoint==reference:
            other_cells=set().union(*(set(cells[e]) for e in endpoints if e!=reference))
            common &= other_cells
        matched=[cells[endpoint][k] for k in common] if len(endpoints)>1 else []
        if mode=='stream':
            matched=[r for r in matched if r['status']=='completed' or reference_cells[(r['run_id'],r['channel_key'])]['status']=='completed']
        if mode=='light':
            matched=measured
        successes=[r for r in measured if r['status']=='completed']
        def mean(field, items):
            values=[r[field] for r in items if r.get(field) is not None]
            return round(sum(values)/len(values),3) if values else None
        if matched:
            reliability=sum(r['status']=='completed' for r in matched)/len(matched)
            good=[r for r in matched if r['status']=='completed']
            startup=mean('startup',good) or 0
            gap=mean('gap',good) or 0
            if mode=='stream':
                def quality(row):
                    q=json.loads(row.get('quality') or '{}')
                    return 100*int(row['status']=='completed')-min(10,row.get('startup') or 0)-min(20,q.get('steady_longest_gap_seconds',row.get('gap')) or 0)-min(20,3*q.get('stall_count',0))
                delta=sum(quality(r)-quality(reference_cells[(r['run_id'],r['channel_key'])]) for r in matched)/len(matched)
                score=round(max(0,min(100,50+delta)),1)
            else:
                score=round(100*reliability- min(10,startup)-min(10,gap),1)
        else:
            score=None
        result.append({'endpoint':endpoint,'score':score,'matched_samples':len(matched),
                       'attempts':len(samples),'measured':len(measured),'successes':len(successes),
                       'success_percent':round(100*len(successes)/len(measured),1) if measured else None,
                       'unavailable':sum(r['status']=='unavailable' for r in samples),'incomplete':sum(r['status']=='incomplete' for r in samples),'startup':mean('startup',successes),
                       'gap':mean('gap',successes),'mbps':mean('mbps',successes),
                       'last_at':max(r['at'] for r in samples),
                       'confidence':'No matched comparison' if not matched else 'Preliminary' if len(matched)<9 else 'Growing evidence' if len(matched)<30 else 'Established sample',
                       'failure_label':('Unavailable in sampled checks' if mode=='light' else 'Sampled channel failed; service-wide failure not established') if measured and not successes else None})
    return sorted(result,key=lambda r:(r['score'] is None,-(r['score'] or 0),r['endpoint']))


class Handler(BaseHTTPRequestHandler):
    server_version='IPTVMonitor'
    def log_message(self,*_):
        pass
    def allowed(self):
        address=ipaddress.ip_address(self.client_address[0])
        host=urlsplit('http://'+self.headers.get('Host','')).hostname
        settings=self.server.monitor.settings
        allowed_hosts=set(settings.get('allowed_dashboard_hosts',['127.0.0.1','localhost','::1']))
        networks=settings.get('allowed_client_networks',['127.0.0.0/8','::1/128'])
        return host in allowed_hosts and any(address in ipaddress.ip_network(network,strict=False) for network in networks)
    def send(self,code,data,kind='application/json'):
        raw=data.encode() if isinstance(data,str) else json.dumps(data,ensure_ascii=True).encode()
        self.send_response(code)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(raw)
    def do_GET(self):
        if not self.allowed():
            return self.send(403,{'error':'LAN or VPN access required'})
        parts=urlsplit(self.path)
        if parts.path=='/api/report':
            try:
                query=parse_qs(parts.query)
                return self.send(200,self.server.monitor.report(query.get('window',['latest'])[0],query.get('mode',['light'])[0]))
            except Exception:
                return self.send(500,{'error':'Could not read history'})
        if parts.path=='/api/login-results':
            try:
                with self.server.monitor.store.db() as conn:
                    runs=[dict(x) for x in conn.execute("SELECT id,started,status,message,done,total FROM runs WHERE mode='light' ORDER BY started DESC LIMIT 20")]
                    attempts=[dict(x) for x in conn.execute("SELECT run_id,endpoint,status,reason,startup,at FROM attempts WHERE kind='light' AND run_id IN (SELECT id FROM runs WHERE mode='light' ORDER BY started DESC LIMIT 20) ORDER BY at")]
                auto=self.server.monitor.login_state()
                # Keep historical passes visible, including when auto mode is toggled.
                selected=[r['id'] for r in runs[:3]]
                return self.send(200,{'runs':runs,'attempts':attempts,'selected':selected[-3:],'auto':auto,'active':self.server.monitor.store.get('active_run')})
            except Exception:
                return self.send(500,{'error':'Could not read login results'})
        if parts.path=='/api/servers':
            try:
                from consumer import phone_report
                return self.send(200,phone_report(self.server.monitor))
            except Exception:
                return self.send(500,{'error':'Could not read saved server grades'})
        if parts.path=='/health':
            return self.send(200,{'status':'ok'})
        files={'/':'phone.html','/admin':'dashboard.html','/admin/':'dashboard.html',
               '/dashboard.js':'dashboard.js','/dashboard.css':'dashboard.css',
               '/phone.js':'phone.js','/phone.css':'phone.css','/app-icon.svg':'app-icon.svg',
               '/manifest.webmanifest':'manifest.webmanifest'}
        if parts.path not in files:
            return self.send(404,{'error':'Not found'})
        name=files[parts.path]
        kind=('text/html' if name.endswith('.html') else 'text/css' if name.endswith('.css')
              else 'image/svg+xml' if name.endswith('.svg') else 'application/manifest+json'
              if name.endswith('.webmanifest') else 'text/javascript')
        self.send(200,(self.server.monitor.base/'app'/name).read_text(),kind)
    def do_POST(self):
        if not self.allowed():
            return self.send(403,{'error':'LAN or VPN access required'})
        m=self.server.monitor
        token=self.headers.get('X-Monitor-Token','')
        if not hmac.compare_digest(token,m.token):
            return self.send(403,{'error':'Reload the page before making changes'})
        origin=self.headers.get('Origin')
        if origin and urlsplit(origin).netloc!=self.headers.get('Host'):
            return self.send(403,{'error':'Cross-origin request blocked'})
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<=length<=4096:
                raise Blocked('Request too large')
            body=json.loads(self.rfile.read(length) or b'{}')
            if self.path=='/api/login-once':
                response=m.login_launch()
            elif self.path=='/api/login-auto':
                response=m.login_auto_control(body.get('enabled') is True)
            elif self.path in ('/api/run','/api/run-override'):
                response=m.start(body.get('scope','all'),mode=body.get('mode','hybrid'),
                                 override_cooldown=self.path=='/api/run-override')
            elif self.path=='/api/retry-incomplete':
                response=m.start('retry_incomplete',source='operator_retry',mode='stream')
            elif self.path=='/api/cancel':
                m.cancel.set()
                m.store.set('cancel_requested_run',m.store.get('active_run'))
                response={'state':'cancelling'}
            elif self.path=='/api/restore':
                with m.store.db() as c:
                    c.execute('UPDATE channels SET excluded=0,excluded_at=NULL,reason=NULL,evidence_after=? WHERE key=?',(time.time(),body.get('key','')))
                response={'state':'restored'}
            elif self.path=='/api/schedule':
                m.schedule(bool(body.get('enabled')),body.get('scope','all'))
                response={'state':'updated'}
            elif self.path=='/api/resume':
                # Deliberate user action clears provider pause, never cleanup block.
                m.store.set('provider_paused',False)
                if not m.store.get('cleanup_blocked'):
                    m.store.set('alert',None)
                response={'state':'resumed'}
            else:
                return self.send(404,{'error':'Not found'})
            return self.send(200,response)
        except Blocked as error:
            return self.send(409,{'error':str(error)})
        except Exception:
            return self.send(400,{'error':'Operation did not complete; no secret details displayed'})


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--bind',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=8791)
    args=parser.parse_args()
    os.umask(0o077)
    monitor=Monitor()
    scheduler=threading.Thread(target=monitor.scheduler,daemon=True)
    scheduler.start()
    server=ThreadingHTTPServer((args.bind,args.port),Handler)
    server.monitor=monitor
    def stop(*_):
        monitor.shutting_down=True
        monitor.stop_scheduler.set()
        monitor.login_auto_stop.set()
        monitor.cancel.set()
        threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    try:
        server.serve_forever()
    finally:
        monitor.cancel.set()
        monitor.stop_scheduler.set()
        if monitor.thread:
            monitor.thread.join(timeout=5)
        server.server_close()


if __name__=='__main__':
    main()
