import contextlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import monitor


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.base=Path(self.tmp.name)
        for p in ('app','config','data'):
            (self.base/p).mkdir()
        self.endpoints=['http://reference.invalid/','http://two.invalid/','http://three.invalid/']
        entries=[dict(url=e,groups=['example-group']) for e in self.endpoints]
        (self.base/'config/providers.json').write_text(json.dumps({'entries':entries}))
        (self.base/'config/settings.json').write_text(json.dumps({'initial_test_endpoint':self.endpoints[0],'reference_endpoint':self.endpoints[0],'endpoint_group':'example-group','channel_category':'Sample Channels','channel_category_prefix':'Sample'}))
        self.m=monitor.Monitor(self.base)
        self.m.retry_delay=0
    def tearDown(self):
        self.tmp.cleanup()
    def run_sync(self,mode='light',child=None,catalog=None,light=None):
        rid=str(time.time_ns())
        with self.m.store.db() as c:
            c.execute('INSERT INTO runs(id,started,status,source,scope,mode) VALUES (?,?,?,?,?,?)',
                      (rid,time.time(),'queued','manual','all',mode))
        self.m.light=light or (lambda endpoint:{'status':'completed','startup_seconds':.2,'bytes_received':400,'local_cleanup_verified':True})
        self.m.api=lambda *a,**k:{'user_info':{'auth':1,'status':'Active','active_cons':1,'max_connections':1}}
        pool={str(i):dict(key=str(i),name=str(i),stream_id=str(i)) for i in range(5)}
        self.m.catalog=catalog or (lambda endpoint:(pool,'Sample Channels'))
        self.m.credentials=lambda:{'username':'synthetic-user','password':'synthetic-password'}
        self.m.child=child or (lambda *a,**k:{'status':'completed','startup_seconds':.2,'sample_seconds':.03,'average_mbps':3,'longest_read_gap_seconds':.01,'bytes_received':2000,'local_cleanup_verified':True})
        with open(self.base/'data/single-test.lock','a') as lock:
            self.m.run(rid,'all','manual',lock,mode)
        return rid

    def test_light_never_streams_or_fetches_catalog(self):
        self.m.catalog=lambda *a: self.fail('catalog requested')
        rid=self.run_sync(catalog=self.m.catalog)
        rows=self.m.store.attempts(rid)
        self.assertEqual(len(rows),3)
        self.assertTrue(all(r['channel_key']=='account api availability' for r in rows))
        self.assertGreater(self.m.store.get('manual_available_at'),time.time())
        self.assertEqual(self.m.report('latest','light')['rankings'][0]['success_percent'],100)

    def test_stream_covers_all_endpoints_same_channel_and_fresh_next_run(self):
        rid=self.run_sync('stream')
        rows=self.m.store.attempts(rid)
        self.assertEqual(len(rows),3)
        self.assertEqual(len({r['channel_key'] for r in rows}),1)
        second=self.run_sync('stream')
        self.assertNotEqual(rows[0]['channel_key'],self.m.store.attempts(second)[0]['channel_key'])

    def test_hybrid_preserves_availability_and_shared_playback(self):
        rid=self.run_sync('hybrid')
        rows=self.m.store.attempts(rid)
        light=[r for r in rows if r['kind']=='light']
        stream=[r for r in rows if r['kind']=='stream']
        self.assertEqual(len(light),3)
        self.assertEqual(len(stream),3)
        self.assertEqual(len({r['channel_key'] for r in stream}),1)
        self.assertEqual(len(self.m.report('latest','light')['rankings']),3)
        self.assertEqual(len(self.m.report('latest','stream')['rankings']),3)

    def test_hybrid_covers_all_selected_endpoints(self):
        self.m.entries += [dict(url='http://host'+str(i)+'.invalid/',groups=[]) for i in range(4)]
        rid=self.run_sync('hybrid')
        first=[r for r in self.m.store.attempts(rid) if r['kind']=='stream']
        self.assertEqual(len(first),7)
        second=self.run_sync('hybrid')
        after=[r for r in self.m.store.attempts(second) if r['kind']=='stream']
        self.assertEqual(len(after),7)
        reference=self.endpoints[0]
        self.assertEqual({r['endpoint'] for r in first},{r['endpoint'] for r in after})
        self.assertEqual(len({r['channel_key'] for r in first}),1)

    def test_stream_failure_does_not_consume_cooldown(self):
        rid=self.run_sync('stream',child=lambda *a,**k:{'status':'failed','reason':'early_end','local_cleanup_verified':True})
        self.assertEqual(self.m.store.get('manual_available_at',0),0)
        self.assertGreater(self.m.store.get('retry_at'),time.time())

    def test_fatal_provider_denial_stops_after_one_stream(self):
        rid=self.run_sync('stream',child=lambda *a,**k:{'status':'failed','reason':'http_429','fatal':True,'local_cleanup_verified':True})
        self.assertEqual(len(self.m.store.attempts(rid)),1)
        self.assertTrue(self.m.store.get('provider_paused'))

    def test_lock_and_automatic_stream_guard(self):
        with self.assertRaises(monitor.Blocked):
            self.m.start(source='automatic',mode='stream')
        with open(self.base/'data/single-test.lock','a') as lock:
            monitor.fcntl.flock(lock,monitor.fcntl.LOCK_EX|monitor.fcntl.LOCK_NB)
            with self.assertRaises(monitor.Blocked):
                self.m.start()

    def test_explicit_exclusions_and_dns_names_preserved(self):
        entries=[dict(url='http://x/',groups=['VPN']),dict(url='http://y/',disabled=True),dict(url='http://z/',requires_spelling_confirmation=True),dict(url='http://a/'),dict(url='http://b/')]
        self.assertEqual(monitor.eligible(entries,'all'),['http://a/','http://b/'])

    def test_coordinator_caps_and_reaps_unresponsive_worker(self):
        p=self.base/'app/stream_worker.py'
        p.write_text('import time;time.sleep(60)')
        self.assertEqual(self.m.stream_connection_cap,75)
        self.m.stream_connection_cap=.5
        start=time.monotonic()
        result=self.m.child('http://unused.invalid/')
        self.assertLess(time.monotonic()-start,3)
        self.assertEqual(result['reason'],'hard_timeout')
        self.assertTrue(result['local_cleanup_verified'])

    def test_dead_channel_requires_independent_success_evidence(self):
        now=time.time()
        for i in range(6):
            rid='r'+str(i)
            when=now-(40-i*7)*86400
            with self.m.store.db() as c:
                c.execute("INSERT INTO runs(id,started,ended,status,mode) VALUES (?,?,?,'completed','stream')",(rid,when,when))
            endpoint=self.endpoints[i%2]
            self.m.store.record(rid,endpoint,{'name':'dead','stream_id':'1'},dict(status='failed',reason='early_end'))
            self.m.store.record(rid,endpoint,{'name':'good','stream_id':'2'},dict(status='completed'))
            with self.m.store.db() as c:
                c.execute('UPDATE attempts SET at=? WHERE run_id=?',(when,rid))
        self.m.store.learn(now)
        self.assertIn('dead',self.m.store.excluded())
        self.assertNotIn('good',self.m.store.excluded())
        # Removal of all supporting successful channel evidence must prevent exclusion.
        with self.m.store.db() as c:
            c.execute("DELETE FROM attempts WHERE channel_key='good'")
            c.execute('UPDATE channels SET excluded=0')
        self.m.store.learn(now)
        self.assertNotIn('dead',self.m.store.excluded())

    def test_health_endpoint_and_csrf(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),monitor.Handler)
        server.monitor=self.m
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        from urllib.request import urlopen,Request
        from urllib.error import HTTPError
        url='http://127.0.0.1:'+str(server.server_port)
        try:
            self.assertEqual(json.load(urlopen(url+'/health'))['status'],'ok')
            report=json.load(urlopen(url+'/api/report'))
            self.assertIn('csrf',report)
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(url+'/api/run',data=b'{}',method='POST'))
            self.assertEqual(caught.exception.code,403)
            with self.assertRaises(HTTPError) as caught:
                urlopen(url+'/../config/iptv-login.cred')
            self.assertEqual(caught.exception.code,404)
        finally:
            server.shutdown();server.server_close()


class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def do_GET(self):
                if self.path=='/denied':
                    self.send_response(429);self.end_headers();return
                self.send_response(200)
                self.send_header('Content-Type','video/mp2t');self.end_headers()
                if self.path=='/stall':
                    time.sleep(20);return
                packet=b'\x47'+bytes(187)
                try:
                    for i in range(200):
                        self.wfile.write(packet*(512 if self.path=='/fast' else 4));self.wfile.flush()
                        time.sleep(.001 if self.path=='/fast' else .2)
                except (ConnectionResetError,BrokenPipeError): pass
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close()
    def worker(self,route):
        url='http://127.0.0.1:'+str(self.server.server_port)+route
        result=subprocess.run([sys.executable,str(Path(__file__).with_name('stream_worker.py'))],input=json.dumps({'url':url,'sample_seconds':2,'max_bytes':131072})+'\n',capture_output=True,text=True,timeout=20)
        return json.loads(result.stdout)
    def test_byte_cap(self):
        r=self.worker('/fast')
        self.assertEqual(r['status'],'incomplete');self.assertLessEqual(r['bytes_received'],131072)
        self.assertEqual(r['sample_limit'],'byte_cap')
    def test_sample_timer(self):
        r=self.worker('/slow')
        self.assertEqual(r['status'],'completed');self.assertTrue(1.9<=r['sample_seconds']<2.5,r)
    def test_rate_limit_stops(self):
        r=self.worker('/denied')
        self.assertTrue(r['fatal']);self.assertEqual(r['reason'],'http_429')
    def test_stall_exits(self):
        r=self.worker('/stall')
        self.assertEqual(r['status'],'failed')


if __name__=='__main__':
    unittest.main(verbosity=2)
