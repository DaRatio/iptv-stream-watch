import unittest,json,time
from unittest.mock import Mock
from pathlib import Path
import test_monitor
from monitor import Monitor,fcntl
from consumer import phone_report

class RepairChecks(unittest.TestCase):
 def setUp(self):
  self.f=test_monitor.Fixture();self.f.setUp();self.m=self.f.m
 def tearDown(self):self.f.tearDown()
 def test_two_spaced_retries_then_success(self):
  self.m.retry_delay=20;self.m.cancel=Mock();self.m.cancel.wait.return_value=False
  self.m.child=Mock(side_effect=[{'status':'failed','reason':'http_503'},{'status':'failed','reason':'read_timeout'},{'status':'completed','bytes_received':1000}])
  r=self.m.request('http://synthetic.invalid/')
  self.assertEqual(r['retry_count'],2)
  self.assertEqual(self.m.child.call_count,3)
  self.assertEqual([c.args for c in self.m.cancel.wait.call_args_list],[(20,),(20,)])
 def test_retry_is_not_shortened_by_previous_media_bytes(self):
  self.m.child=Mock(side_effect=[{'status':'failed','reason':'early_end','bytes_received':20000},{'status':'completed','bytes_received':111072}])
  r=self.m.request('http://synthetic.invalid/')
  self.assertEqual([c.kwargs['stream_bytes'] for c in self.m.child.call_args_list],[None,None])
  self.assertEqual(sum(x['bytes_received'] for x in r['retry_history']),131072)
 def test_denials_and_permanent_failures_are_not_retried(self):
  for reason in ['http_401','http_403','http_429','http_404','dns_error','invalid_api_json','api_redirect_blocked']:
   self.m.child=Mock(return_value={'status':'failed','reason':reason,'fatal':reason in ['http_401','http_403','http_429']})
   self.m.request('http://synthetic.invalid/')
   self.assertEqual(self.m.child.call_count,1,reason)
 def test_inventory_updates_without_service_restart(self):
  before=phone_report(self.m)
  path=self.f.base/'config/providers.json';d=json.loads(path.read_text());d['entries']=d['entries'][:1];path.write_text(json.dumps(d))
  after=phone_report(self.m)
  self.assertEqual(len(before['servers']),3);self.assertEqual(len(after['servers']),1)
  self.assertEqual(len(self.m.report()['inventory']),1)
 def test_live_external_run_survives_web_initialization(self):
  with self.m.store.db() as c:c.execute("INSERT INTO runs(id,started,status,source,scope,mode) VALUES ('live',?,'running','diagnosis','all','hybrid')",(time.time(),))
  self.m.store.set('active_run','live')
  with open(self.f.base/'data/single-test.lock','a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   reloaded=Monitor(self.f.base)
   with reloaded.store.db() as c:self.assertEqual(c.execute("SELECT status FROM runs WHERE id='live'").fetchone()[0],'running')
   self.assertEqual(reloaded.store.get('active_run'),'live')
if __name__=='__main__':unittest.main()
