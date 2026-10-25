"""Regression checks: one override per original cooldown window. Synthetic only."""
import sys,time
from unittest.mock import patch
sys.path.insert(0,str(__import__('pathlib').Path(__file__).resolve().parent))
from test_monitor import Fixture
from monitor import Monitor,Blocked,fcntl
class InlineThread:
 def __init__(self,target,args,**kw):self.target=target;self.args=args
 def start(self):self.target(*self.args)
 def is_alive(self):return False
class FailedThread(InlineThread):
 def start(self):raise RuntimeError('synthetic start failure')
f=Fixture();f.setUp()
try:
 m=f.m;deadline=time.time()+3600;m.store.set('manual_available_at',deadline)
 m.light=lambda endpoint:{'status':'completed','startup_seconds':.1,'bytes_received':100,'local_cleanup_verified':True}
 with patch('monitor.threading.Thread',InlineThread):
  m.start(mode='light',override_cooldown=True)
 assert m.store.get('manual_available_at')==deadline,'Override extended original cooldown'
 assert m.store.get('cooldown_override_used_for')==deadline
 assert not m.report()['cooldown_override_available']
 try:m.start(mode='light',override_cooldown=True);raise AssertionError('Second override accepted')
 except Blocked:pass
 reloaded=Monitor(f.base)
 assert not reloaded.report()['cooldown_override_available'],'Reload restored used allowance'
 # A normal run after expiry creates a genuinely new cooldown window.
 m.store.set('manual_available_at',time.time()-1)
 with patch('monitor.threading.Thread',InlineThread):m.start(mode='light')
 next_deadline=m.store.get('manual_available_at')
 assert next_deadline>time.time()+7100
 assert m.report()['cooldown_override_available']
 with patch('monitor.threading.Thread',InlineThread):m.start(mode='light',override_cooldown=True)
 assert m.store.get('manual_available_at')==next_deadline
 assert not m.report()['cooldown_override_available']
 # A failed start must not spend a new window's allowance.
 m.store.set('manual_available_at',next_deadline+1)
 with patch('monitor.threading.Thread',FailedThread):
  try:m.start(mode='light',override_cooldown=True);raise AssertionError('Start unexpectedly passed')
  except RuntimeError:pass
 assert m.report()['cooldown_override_available']
 with open(f.base/'data/single-test.lock','a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  try:m.start(mode='light',override_cooldown=True);raise AssertionError('Bypassed stream lock')
  except Blocked:pass
 assert m.report()['cooldown_override_available']
 print('PASS: one override per cooldown, original expiry unchanged, shared/reload-persistent lockout, allowance in next normal window, failed-start refund, stream-lock protection. No provider requests.')
finally:f.tearDown()
