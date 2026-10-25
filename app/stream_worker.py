#!/usr/bin/env python3
"""One bounded stream. Secret URL arrives on stdin, never argv or logs."""
import json
import signal
import socket
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class SampleDone(Exception):
    pass

class APIRedirectBlocked(Exception):
    pass

def connection_reason(error):
    reason=getattr(error,'reason',error)
    if isinstance(reason,socket.gaierror):
        kind='dns_temporary' if reason.errno==socket.EAI_AGAIN else 'dns_error'
    elif isinstance(reason,ConnectionRefusedError): kind='connection_refused'
    elif isinstance(reason,(socket.timeout,TimeoutError)): kind='connect_timeout'
    else: kind='connection_error'
    number=getattr(reason,'errno',None)
    if isinstance(number,int):
        import errno
        symbol=errno.errorcode.get(number,'EAI_'+str(number) if number<0 else 'UNKNOWN')
        return f'{kind} [errno {number} {symbol}]'
    return kind


class RedirectPolicy(HTTPRedirectHandler):
    max_redirections = 3
    max_repeats = 1

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme not in ('http', 'https') or target.username or target.password:
            raise ValueError('unsafe redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class APIRedirectPolicy(RedirectPolicy):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise APIRedirectBlocked()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def api(url, limit=16384):
    start = time.monotonic()
    try:
        opener = build_opener(ProxyHandler({}), APIRedirectPolicy())
        with opener.open(Request(url, headers={'User-Agent': 'IPTV-Delivery-Monitor/1.0'}), timeout=10) as r:
            data = r.read(limit+1)
        if len(data) > limit:
            return {'status':'failed','reason':'api_response_too_large','fatal':False}
        return {'status': 'completed', 'data': json.loads(data),
                'response_seconds': round(time.monotonic()-start,3), 'response_bytes': len(data)}
    except HTTPError as error:
        code = error.code
        error.close()
        return {'status': 'failed', 'reason': 'http_'+str(code), 'fatal': code in (401, 403, 429)}
    except APIRedirectBlocked:
        return {'status':'failed','reason':'api_redirect_blocked','fatal':False}
    except json.JSONDecodeError:
        return {'status':'failed','reason':'invalid_api_json','fatal':False}
    except (URLError,socket.timeout,TimeoutError) as error:
        return {'status':'failed','reason':connection_reason(error),'fatal':False}
    except Exception:
        return {'status': 'failed', 'reason': 'api_unavailable', 'fatal': False}


def measure(url, sample=30, max_bytes=None):
    start = time.monotonic()
    first = previous = None
    count = 0
    longest = 0.0
    sync_checks = sync_hits = 0
    carry = b''
    steady_bytes = 0
    steady_longest = 0.0
    gaps = []
    clocks = {}
    def metrics(end):
        elapsed = max(0.0, end-first) if first is not None else 0.0
        tail = max(0.0,end-previous) if previous is not None else 0.0
        steady_tail = min(tail,max(0.0,elapsed-5))
        observed = gaps + ([steady_tail] if steady_tail else [])
        spans = [v for v in clocks.values() if v[3]-v[2]>=5 and not v[4]]
        clock = max(spans,key=lambda v:v[3]-v[2]) if spans else None
        return dict(target_seconds=sample,warmup_seconds=5,
                    steady_seconds=round(max(0,elapsed-5),3),
                    steady_mbps=round(steady_bytes*8/max(.001,elapsed-5)/1e6,3) if elapsed>5 else None,
                    steady_longest_gap_seconds=round(max(steady_longest,steady_tail),3),
                    stall_count=sum(g>=1 for g in observed),
                    stall_seconds=round(sum(g for g in observed if g>=1),3),
                    media_pace_ratio=round(clock[1]/(clock[3]-clock[2]),3) if clock else None,
                    media_pace_note='PCR media seconds per wall second; not decoded playback')
    def finished(*_):
        raise SampleDone()
    old_handler = signal.signal(signal.SIGALRM, finished)
    result = {}
    try:
        opener = build_opener(ProxyHandler({}), RedirectPolicy())
        with opener.open(Request(url, headers={'User-Agent': 'IPTV-Delivery-Monitor/1.0',
                                               'Connection': 'close'}), timeout=15) as response:
            content_type = response.headers.get('Content-Type', '').lower()
            if any(x in content_type for x in ('text/', 'json', 'mpegurl')):
                return {'status': 'failed', 'reason': 'unexpected_content', 'fatal': False}
            try:
                while True:
                    if max_bytes is not None and count >= max_bytes:
                        raise SampleDone()
                    chunk = response.read1(65536 if max_bytes is None else min(65536,max_bytes-count))
                    now = time.monotonic()
                    if not chunk:
                        return {'status': 'failed', 'reason': 'early_end', 'fatal': False,
                                'bytes_received': count,'sample_seconds':round(now-first,3) if first is not None else 0,'quality':metrics(now)}
                    if first is None:
                        first = now
                        signal.setitimer(signal.ITIMER_REAL, sample)
                        # The sample alarm bounds later stalls; the connect timeout
                        # must not abort a long sample after five seconds.
                        response.fp.raw._sock.settimeout(sample+1)
                    if previous is not None:
                        longest = max(longest, now - previous)
                        gap = max(0.0,now-max(previous,first+5))
                        if gap:
                            gaps.append(gap)
                            steady_longest = max(steady_longest,gap)
                    previous = now
                    count += len(chunk)
                    if now-first>=5:
                        steady_bytes += len(chunk)
                    # Find TS synchronization without storing media or claiming decoding.
                    data = carry + chunk
                    if sync_checks == 0:
                        offset = next((i for i in range(min(188, max(0, len(data)-376)))
                                       if data[i] == data[i+188] == data[i+376] == 0x47), None)
                        if offset is not None:
                            data = data[offset:]
                        else:
                            carry = data[-564:]
                            continue
                    full = len(data) // 188
                    sync_checks += full
                    sync_hits += sum(data[i*188] == 0x47 for i in range(full))
                    # Read MPEG-TS PCR clock progression; no video/audio decoding.
                    if now-first>=5:
                        for i in range(full):
                            packet=data[i*188:(i+1)*188]
                            if packet[0]!=0x47 or not packet[3]&0x20 or packet[4]<7 or not packet[5]&0x10:
                                continue
                            pid=((packet[1]&31)<<8)|packet[2]
                            value=(packet[6]<<25)|(packet[7]<<17)|(packet[8]<<9)|(packet[9]<<1)|(packet[10]>>7)
                            if pid not in clocks:
                                clocks[pid]=[value,0.0,now,now,bool(packet[5]&0x80)]
                            else:
                                c=clocks[pid];delta=(value-c[0])%(1<<33)
                                if delta>900000 or packet[5]&0x80:
                                    c[4]=True
                                else:
                                    c[1]+=delta/90000
                                c[0]=value;c[3]=now
                    carry = data[full*188:]
                    if max_bytes is not None and count >= max_bytes:
                        raise SampleDone()
            except SampleDone:
                end = time.monotonic()
                longest = max(longest, end - previous)
                duration = end - first
                ts_ok = sync_checks >= 3 and sync_hits / sync_checks >= .95
                result = {'status': ('incomplete' if max_bytes is not None and count>=max_bytes else 'completed') if ts_ok else 'failed',
                          'reason': ('byte_cap' if max_bytes is not None and count>=max_bytes else None) if ts_ok else 'invalid_ts', 'fatal': False,
                          'bytes_received': count, 'sample_seconds': round(duration, 3),
                          'startup_seconds': round(first-start, 3),
                          'longest_read_gap_seconds': round(longest, 3),
                          'average_mbps': round(count*8/duration/1e6, 3),
                          'ts_sync_valid': ts_ok, 'quality':metrics(end),
                          'sample_limit': 'byte_cap' if max_bytes is not None and count >= max_bytes else 'time_cap'}
    except HTTPError as error:
        status = error.code
        error.close()
        result = {'status': 'failed', 'reason': 'http_'+str(status),
                  'fatal': status in (401, 403, 429)}
    except (socket.timeout, TimeoutError):
        result = {'status': 'failed', 'reason': 'read_timeout', 'fatal': False}
    except URLError as error:
        result = {'status': 'failed', 'reason': connection_reason(error), 'fatal': False}
    except Exception:
        result = {'status': 'failed', 'reason': 'stream_error', 'fatal': False}
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
    result.setdefault('bytes_received',count)
    if first is not None:
        result.setdefault('quality',metrics(time.monotonic()))
        result.setdefault('sample_seconds',round(time.monotonic()-first,3))
        result.setdefault('startup_seconds',round(first-start,3))
        result.setdefault('longest_read_gap_seconds',round(max(longest,time.monotonic()-previous),3))
    return result


if __name__ == '__main__':
    # Independent cap also closes sockets if the coordinator dies.
    cap = threading.Timer(15 if sys.argv[1:]==['--api'] else 75, lambda: __import__('os')._exit(124))
    cap.daemon = True
    cap.start()
    try:
        data = json.loads(sys.stdin.buffer.readline(16384))
        result = api(data['url'], min(int(data.get('limit',16384)),16*1024*1024)) if sys.argv[1:] == ['--api'] else measure(data['url'],sample=max(.1,min(float(data.get('sample_seconds',30)),30)),max_bytes=None if data.get('max_bytes') is None else max(1,int(data['max_bytes'])))
    except Exception:
        result = {'status': 'failed', 'reason': 'worker_input_error', 'fatal': True}
    print(json.dumps(result), flush=True)
