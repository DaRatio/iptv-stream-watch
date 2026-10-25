import socket
import unittest
from urllib.error import URLError
from unittest.mock import patch
from test_monitor import Fixture
from monitor import Blocked,StopRun
import stream_worker


class Coverage(unittest.TestCase):
    setUp=Fixture.setUp
    tearDown=Fixture.tearDown
    run_sync=Fixture.run_sync
    def test_dns_failure_is_explicit_and_does_not_open_stream(self):
        bad=self.endpoints[1]
        def light(endpoint):
            return {'status':'failed','reason':'dns_error'} if endpoint==bad else {'status':'completed','startup_seconds':.1}
        calls=[]
        def child(url,**kw):
            calls.append(url)
            return {'status':'completed','bytes_received':1000,'sample_seconds':.1,'local_cleanup_verified':True}
        rid=self.run_sync('hybrid',light=light,child=child)
        self.assertFalse(any(url.startswith(bad) for url in calls))
        row=next(r for r in self.m.store.attempts(rid) if r['kind']=='stream' and r['endpoint']==bad)
        self.assertEqual((row['status'],row['reason']),('unavailable','dns_error'))
        self.assertEqual(len([r for r in self.m.store.attempts(rid) if r['kind']=='stream']),3)

    def test_missing_api_still_checks_stream_but_labels_mapping(self):
        bad=self.endpoints[1]
        pool={str(i):dict(key=str(i),name=str(i),stream_id=str(i)) for i in range(5)}
        def catalog(endpoint):
            if endpoint==bad:raise Blocked('http_404')
            return pool,'Sample Channels'
        rid=self.run_sync('hybrid',catalog=catalog)
        row=next(r for r in self.m.store.attempts(rid) if r['kind']=='stream' and r['endpoint']==bad)
        self.assertEqual(row['status'],'completed')
        self.assertEqual(row['mapping'],'reference_id')
        ranked=next(r for r in self.m.report('latest','stream')['rankings'] if r['endpoint']==bad)
        self.assertIsNone(ranked['score'])

    def test_alternate_denial_is_held_not_account_wide_pause(self):
        self.m.credentials=lambda:{'username':'synthetic','password':'synthetic'}
        self.m.child=lambda *a,**k:{'status':'failed','reason':'http_403','fatal':True}
        with self.assertRaises(Blocked):self.m.api(self.endpoints[1])
        self.assertFalse(self.m.store.get('endpoint_holds',{}))
        self.assertFalse(self.m.store.get('provider_paused',False))
        with self.assertRaises(StopRun):self.m.api(self.endpoints[0])
        self.assertTrue(self.m.store.get('provider_paused'))


class FailureReasons(unittest.TestCase):
    def test_dns_error_is_not_generic_api_failure(self):
        opener=unittest.mock.Mock()
        opener.open.side_effect=URLError(socket.gaierror(-2,'synthetic'))
        with patch.object(stream_worker,'build_opener',return_value=opener):
            result=stream_worker.api('http://synthetic.invalid/')
        self.assertEqual(result['reason'],'dns_error')


del Fixture

if __name__=='__main__':unittest.main()
