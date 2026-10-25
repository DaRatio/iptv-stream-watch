"""Local-only 30-second media clock, gap and run-budget checks."""
import json,sys,subprocess,threading,time,unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from unittest.mock import patch
import test_monitor
from monitor import StopRun
class LongSample(unittest.TestCase):
 def test_real_30_second_sample_and_media_clock(self):
  class Handler(BaseHTTPRequestHandler):
   def log_message(self,*a):pass
   def do_GET(self):
    self.send_response(200);self.send_header('Content-Type','video/mp2t');self.end_headers()
    start=time.monotonic();paused=False
    try:
     while time.monotonic()-start<35:
      elapsed=time.monotonic()-start
      if elapsed>=8 and not paused:time.sleep(6);paused=True
      ticks=int((time.monotonic()-start)*90000);p=bytearray(188);p[0:6]=bytes([0x47,0x01,0,0x30,7,0x10])
      p[6:12]=bytes([(ticks>>25)&255,(ticks>>17)&255,(ticks>>9)&255,(ticks>>1)&255,((ticks&1)<<7)|0x7e,0])
      self.wfile.write(bytes(p)*20);self.wfile.flush();time.sleep(.05)
    except (BrokenPipeError,ConnectionResetError):pass
  server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
  thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
  try:
   payload=json.dumps({'url':'http://127.0.0.1:'+str(server.server_port)})+'\n'
   process=subprocess.run([sys.executable,str(Path(__file__).with_name('stream_worker.py'))],input=payload,text=True,capture_output=True,timeout=40)
   r=json.loads(process.stdout);self.assertEqual(r['status'],'completed',r);self.assertTrue(29.9<=r['sample_seconds']<30.3,r)
   q=r['quality'];self.assertGreaterEqual(q['stall_count'],1,q);self.assertGreaterEqual(q['steady_longest_gap_seconds'],5,q)
   self.assertTrue(.9<q['media_pace_ratio']<1.1,q);self.assertGreaterEqual(q['steady_seconds'],24.9)
   print('30-second local measurement:',json.dumps(r))
  finally:server.shutdown();server.server_close()
 def test_six_hour_scheduler(self):
  f=test_monitor.Fixture();f.setUp()
  try:
   from unittest.mock import Mock
   f.m.store.set('next_scheduled_at',1000);f.m.store.set('schedule_enabled',True)
   f.m.stop_scheduler=Mock();f.m.stop_scheduler.wait.side_effect=[False,True]
   f.m.start=Mock()
   with patch('monitor.time.time',return_value=1000):f.m.scheduler()
   self.assertEqual(f.m.store.get('next_scheduled_at'),22600)
   f.m.start.assert_called_once_with('all','automatic',mode='hybrid')
   self.assertEqual(f.m.report()['schedule_interval_seconds'],21600)
  finally:f.tearDown()
 def test_budget_prevents_request(self):
  f=test_monitor.Fixture();f.setUp()
  try:
   f.m.run_deadline=time.monotonic()-1
   with self.assertRaises(StopRun):f.m.pause()
  finally:f.tearDown()
 def test_budget_kills_and_reaps_worker(self):
  f=test_monitor.Fixture();f.setUp()
  try:
   p=f.base/'app/stream_worker.py';p.write_text('import time;time.sleep(60)')
   f.m.run_deadline=time.monotonic()+.3;start=time.monotonic()
   with self.assertRaises(StopRun):f.m.child('http://unused.invalid/')
   self.assertLess(time.monotonic()-start,3)
   self.assertFalse(f.m.store.get('cleanup_blocked',False))
  finally:f.tearDown()
if __name__=='__main__':unittest.main()
