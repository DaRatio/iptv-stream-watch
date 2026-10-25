#!/usr/bin/env python3
"""Interactive single-endpoint diagnostic. No schedule or automatic retry."""
import fcntl,json,os,signal,subprocess,sys,threading,time
from pathlib import Path
from urllib.parse import urlencode,urlsplit,quote
from urllib.request import Request,build_opener,HTTPRedirectHandler,ProxyHandler
BASE=Path('/srv/iptv-monitor')
class SafeError(Exception): pass
class RedirectPolicy(HTTPRedirectHandler):
    def __init__(self,stream=False): self.stream=stream
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        a,b=urlsplit(req.full_url),urlsplit(newurl)
        if b.scheme not in ('http','https') or b.username or b.password:
            raise SafeError('Unsafe redirect blocked.')
        if not self.stream and (a.scheme,a.netloc)!=(b.scheme,b.netloc):
            raise SafeError('Cross-origin account API redirect blocked.')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
def fetch_api(base,credentials,action=None):
    params=dict(credentials)
    if action: params['action']=action
    url=base.rstrip('/')+'/player_api.php?'+urlencode(params)
    opener=build_opener(ProxyHandler({}),RedirectPolicy())
    with opener.open(Request(url,headers={'User-Agent':'IPTV-Single-Diagnostic/1.0'}),timeout=15) as r:
        raw=r.read(16*1024*1024+1)
    if len(raw)>16*1024*1024: raise SafeError('API response exceeds diagnostic size limit.')
    return json.loads(raw)
def visible_text(value,limit=200):
    """Keep provider-supplied labels safe for a terminal and result file."""
    text=str(value)
    text=''.join(c if c.isprintable() and c not in '\x1b\r\n' else '?' for c in text)
    return text[:limit] or 'Unnamed'
def worker():
    payload=json.loads(sys.stdin.buffer.readline())
    url=payload['url']; start=time.monotonic(); first=None; previous=None; longest=0; count=0
    opener=build_opener(ProxyHandler({}),RedirectPolicy(stream=True))
    try:
        with opener.open(Request(url,headers={'User-Agent':'IPTV-Single-Diagnostic/1.0','Connection':'close'}),timeout=5) as response:
            ctype=response.headers.get('Content-Type','').lower()
            if any(t in ctype for t in ('text/','json','mpegurl')):
                raise SafeError('Endpoint returned a text, error, or playlist response rather than the requested TS stream.')
            class SampleComplete(Exception): pass
            def sample_complete(signum,frame):
                raise SampleComplete()
            previous_handler=signal.signal(signal.SIGALRM,sample_complete)
            try:
                while True:
                    now=time.monotonic()
                    if now-start>=29: raise SafeError('Connection deadline reached.')
                    chunk=response.read1(65536)
                    now=time.monotonic()
                    if not chunk: raise SafeError('Stream ended before the sample completed.')
                    if first is None:
                        first=now
                        signal.setitimer(signal.ITIMER_REAL,10)
                    if previous is not None: longest=max(longest,now-previous)
                    previous=now;count+=len(chunk)
            except SampleComplete:
                now=time.monotonic()
                if previous is not None: longest=max(longest,now-previous)
            finally:
                signal.setitimer(signal.ITIMER_REAL,0)
                signal.signal(signal.SIGALRM,previous_handler)
        result=dict(status='completed',bytes_received=count,sample_seconds=round(now-first,3),
                    startup_seconds=round(first-start,3),longest_read_gap_seconds=round(longest,3),
                    average_mbps=round(count*8/max(now-first,.001)/1e6,3))
        print(json.dumps(result),flush=True)
    except Exception:
        print(json.dumps(dict(status='failed',reason='Stream failed, stalled, ended early, or returned an unexpected response. Sensitive URLs suppressed.')),flush=True)
        sys.exit(1)
def choose(items,label):
    for i,item in enumerate(items,1): print(str(i)+'. '+visible_text(label(item)))
    try: index=int(input('Number: '))-1
    except ValueError: raise SafeError('Enter a listed number. Nothing started.')
    if not 0<=index<len(items): raise SafeError('Selection outside the list. Nothing started.')
    return items[index]
def category_key(value):
    # Categories are labels, so tolerate only harmless case/whitespace formatting.
    return ''.join(str(value).casefold().split())
def choose_category_channel(base,credentials,channels):
    category_name=input('Exact category name: ').strip()
    if not category_name: raise SafeError('Category name was empty. No stream opened.')
    print('Fetching category list once...',flush=True)
    categories=fetch_api(base,credentials,'get_live_categories')
    if not isinstance(categories,list): raise SafeError('Unexpected category list.')
    found=[c for c in categories if isinstance(c,dict) and category_key(c.get('category_name',''))==category_key(category_name)]
    if len(found)!=1: raise SafeError('Category was missing or ambiguous. No stream opened.')
    category_id=str(found[0].get('category_id',''))
    if not category_id: raise SafeError('Category identifier was missing. No stream opened.')
    candidates=[c for c in channels if isinstance(c,dict) and str(c.get('category_id',''))==category_id]
    if not candidates: raise SafeError('Category contains no channels in the fetched list. No stream opened.')
    print('First '+str(min(5,len(candidates)))+' channels in '+visible_text(found[0].get('category_name',''))+':')
    return choose(candidates[:5],lambda c:str(c.get('name','Unnamed')))
def account_summary(user):
    # Only allow bounded numeric and recognized enum values into visible output.
    if not isinstance(user,dict): user={}
    def count(key):
        value=str(user.get(key,''))
        return int(value) if value.isdigit() and len(value)<10 else 'not reported or unrecognized'
    status=str(user.get('status',''))
    return dict(authenticated=str(user.get('auth'))=='1',
                account_status=status if status in ('Active','Disabled','Banned','Expired') else 'not reported or unrecognized',
                active_connections=count('active_cons'),maximum_connections=count('max_connections'))
def account_status():
    if os.geteuid()!=0: raise SafeError('Run with sudo.')
    sys.path.insert(0,str(BASE/'app'))
    from configure_credentials import read_saved
    settings=json.loads((BASE/'config/settings.json').read_text())
    endpoint=settings.get('initial_test_endpoint')
    entries=__import__('inventory').load(BASE)
    if not any(e['url']==endpoint and not e.get('disabled') and not e.get('requires_spelling_confirmation') for e in entries):
        raise SafeError('First endpoint is not eligible.')
    c=read_saved()
    print('One account-status request to '+endpoint+'; no stream will open.',flush=True)
    response=fetch_api(endpoint,{k:c[k] for k in ('username','password')})
    print(json.dumps(account_summary(response.get('user_info',{})),indent=2))
    print('No stream opened; no retries or schedule started.')
def run():
    if os.geteuid()!=0: raise SafeError('Run with sudo.')
    if not sys.stdin.isatty(): raise SafeError('Use an interactive SSH terminal.')
    os.umask(0o077)
    with open(BASE/'data/single-test.lock','a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SafeError('Another single test is already running.')
        if (BASE/'data/cleanup-blocked').exists(): raise SafeError('Previous cleanup needs review; testing is blocked.')
        print('One supervised test. No schedule, retries, or multi-host scan.')
        entries=__import__('inventory').load(BASE)
        entries=[e for e in entries if not e.get('disabled') and not e.get('requires_spelling_confirmation')]
        settings=json.loads((BASE/'config/settings.json').read_text())
        endpoint=settings.get('initial_test_endpoint')
        if endpoint:
            if not any(e['url']==endpoint for e in entries):
                raise SafeError('Configured first endpoint is not in the eligible inventory.')
            print('First test endpoint: '+endpoint)
        else:
            print('Select the exact URL you already use successfully:')
            endpoint=choose(entries,lambda e:e['url'])['url']
        print('Only continue with an unused paid login; this opens one stream.')
        if input('Type TEST to authenticate and fetch the channel list: ')!='TEST':
            print('Canceled. No provider requests made.');return
        sys.path.insert(0,str(BASE/'app'))
        from configure_credentials import read_saved
        credentials=read_saved()
        credentials={k:credentials[k] for k in ('username','password')}
        print('Checking authentication once...',flush=True)
        account=fetch_api(endpoint,credentials)
        user=account.get('user_info',{})
        if str(user.get('auth'))!='1': raise SafeError('Authentication denied. No stream opened; no retry.')
        counts=account_summary(user)
        print(json.dumps(counts,indent=2),flush=True)
        if counts['account_status']!='Active':
            raise SafeError('Provider account is not Active. No stream opened; no retry.')
        print('WARNING: provider-reported connection count is informational for this explicitly authorized one-stream test. No parallel stream will open.',flush=True)
        print('Fetching channel list once...',flush=True)
        channels=fetch_api(endpoint,credentials,'get_live_streams')
        if not isinstance(channels,list): raise SafeError('Unexpected channel list.')
        mode=input('Type NAME to search channel names, or CATEGORY to select from a category: ').strip().upper()
        if mode=='CATEGORY':
            channel=choose_category_channel(endpoint,credentials,channels)
        elif mode=='NAME':
            term=input('Channel name to search: ').strip().lower()
            if not term: raise SafeError('Search was empty. No stream opened.')
            matches=[c for c in channels if term in str(c.get('name','')).lower()]
            if not matches: raise SafeError('No matching channels. No stream opened.')
            if len(matches)>40: raise SafeError('More than 40 matches. Rerun with a more specific channel name.')
            channel=choose(matches,lambda c:str(c.get('name','Unnamed')))
        else: raise SafeError('Choose NAME or CATEGORY. No stream opened.')
        streamid=str(channel.get('stream_id',''))
        if not streamid.isdigit(): raise SafeError('Invalid stream identifier.')
        streamurl=endpoint.rstrip('/')+'/live/'+quote(credentials['username'],safe='')+'/'+quote(credentials['password'],safe='')+'/'+streamid+'.ts'
        print('Opening one TS stream: 10 seconds of receipt, hard 30-second connection cap.',flush=True)
        child=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--worker'],
                               stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                               start_new_session=True)
        result=None;cleanup=False;watchdog_fired=threading.Event()
        def watchdog():
            # Separate timer is intentionally shorter than the stated 30-second cap.
            if child.poll() is None:
                watchdog_fired.set()
                try: os.killpg(child.pid,signal.SIGKILL)
                except ProcessLookupError: pass
        guard=threading.Timer(29,watchdog)
        guard.daemon=True
        guard.start()
        try:
            output,_=child.communicate((json.dumps({'url':streamurl})+'\n').encode(),timeout=31)
            try: result=json.loads(output)
            except (ValueError,TypeError): result=dict(status='failed',reason='Worker returned no usable result.')
        except subprocess.TimeoutExpired:
            result=dict(status='failed',reason='Connection-cap watchdog reached; worker stopped.')
        finally:
            guard.cancel()
            # Worker creates no descendants. Reaping it confirms its socket descriptors are closed.
            if child.poll() is None:
                os.killpg(child.pid,signal.SIGTERM)
                try: child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid,signal.SIGKILL)
                    try: child.wait(timeout=2)
                    except subprocess.TimeoutExpired: pass
            cleanup=child.poll() is not None
            if not cleanup:
                (BASE/'data/cleanup-blocked').write_text('Stream worker could not be reaped; manual review required.\n')
                print('CRITICAL: cleanup unverified. Further tests blocked.',flush=True)
            else: print('Cleanup verified locally: worker exited and was reaped; OS closed its owned descriptors.',flush=True)
        if result is None: raise SafeError('Test interrupted; cleanup performed.')
        if watchdog_fired.is_set():
            result=dict(status='failed',reason='Connection-cap watchdog reached; worker stopped.')
        result.update(endpoint=endpoint,channel_id=streamid,channel=visible_text(channel.get('name','')),timestamp_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),local_cleanup_verified=cleanup)
        target=BASE/'data'/('single-test-'+str(time.time_ns())+'.json')
        target.write_text(json.dumps(result,indent=2)+'\n')
        print(json.dumps(result,indent=2));print('Saved:',target)
        print('Receipt metrics measure stream delivery; they do not verify video decoding or guarantee playback.')
        if result['status']!='completed' or not cleanup: sys.exit(1)
if __name__=='__main__':
    if len(sys.argv)==2 and sys.argv[1]=='--worker': worker()
    else:
        try:
            if sys.argv[1:]==['--account-status']: account_status()
            elif sys.argv[1:]: raise SafeError('Unknown option.')
            else: run()
        except KeyboardInterrupt: print('\nCanceled; no further tests scheduled.');sys.exit(130)
        except SafeError as exc: print('STOP:',exc);sys.exit(1)
        except Exception: print('STOP: request or local operation failed. Sensitive details suppressed; no automatic retry.');sys.exit(1)
