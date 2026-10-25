import unittest,json
from consumer import graded_server,peer_scores
class Grades(unittest.TestCase):
 def access(self,successes=1,startup=.3,at=1000):return dict(last_at=at,successes=successes,measured=1,startup=startup)
 def playback(self,**changes):
  p=dict(runs=3,samples=3,successes=3,startup=.6,gap=.1,max_gap=.2,stall_count=0,pace=1,min_pace=1,pace_samples=3,full_samples=3,verified_full_samples=3,incomplete=0)
  p.update(changes);return p
 def grade(self,p):return graded_server('http://one/',self.access(),p,1100)
 def test_login_only_is_not_a_playback_grade(self):self.assertEqual(self.grade(None)['grade'],'—')
 def test_known_failure_is_F(self):
  a=self.access(0);a['reason']='http_403';self.assertEqual(graded_server('x',a,None,1100)['grade'],'F')
 def test_unknown_and_stale_are_not_good_grades(self):
  self.assertEqual(graded_server('x',None,None,1100)['grade'],'—')
  self.assertEqual(graded_server('x',self.access(),None,90000)['grade'],'—')
 def test_one_failed_channel_is_uncertain_but_repeated_failure_is_F(self):
  p=self.playback(runs=1,samples=1,successes=0)
  self.assertEqual(self.grade(p)['grade'],'—')
  p.update(runs=3,samples=3);self.assertEqual(self.grade(p)['grade'],'F')
 def test_continuous_quality_scores_and_letter_bands(self):
  self.assertEqual(self.grade(self.playback())['grade'],'A')
  self.assertEqual(self.grade(self.playback(startup=3,gap=2,pace=.95))['grade'],'B')
  self.assertEqual(self.grade(self.playback(startup=4,gap=5,stall_count=5,pace=.85))['grade'],'D')
  scores=[self.grade(self.playback(startup=x))['score'] for x in (.5,1,1.5,2,3)]
  self.assertEqual(scores,sorted(scores,reverse=True));self.assertEqual(len(set(scores)),5)
  self.assertLess(self.grade(self.playback(retries=1))['score'],self.grade(self.playback())['score'])
 def test_reliability_scales_score_continuously(self):
  a=self.grade(self.playback());b=self.grade(self.playback(successes=2))
  self.assertAlmostEqual(b['score']/a['score'],2/3,places=3)
 def test_confidence_does_not_create_pass_count_grade_gate(self):
  p=self.playback(runs=1,samples=1,successes=1,full_samples=1,verified_full_samples=1)
  self.assertEqual(self.grade(p)['grade'],'A');self.assertTrue(self.grade(p)['provisional'])
 def test_incomplete_has_no_quality_grade(self):
  self.assertEqual(self.grade(self.playback(samples=1,successes=0,runs=1,incomplete=1))['grade'],'—')
 def observation(self,endpoint,run='r',channel='c',startup=.5,gap=.1,rate=8):
  return dict(endpoint=endpoint,run_id=run,channel_key=channel,status='completed',mapping='catalog',duration=30,startup=startup,
              quality=json.dumps(dict(target_seconds=30,steady_longest_gap_seconds=gap,steady_mbps=rate,stall_count=0,media_pace_ratio=1)))
 def test_peer_comparison_uses_same_channel_and_run(self):
  rows=[self.observation('fast'),self.observation('slow',startup=2,gap=.8,rate=4),self.observation('unmatched',run='other')]
  scores=peer_scores(rows);self.assertGreater(scores['fast'],scores['slow']);self.assertNotIn('unmatched',scores)
  a=self.grade(self.playback(peer_score=scores['fast']));b=self.grade(self.playback(peer_score=scores['slow']))
  self.assertGreater(a['score'],b['score']);self.assertNotEqual(a['grade'],b['grade'])
 def test_weaker_delivery_rate_gets_progressively_fewer_points(self):
  rows=[self.observation('a',rate=8),self.observation('b',rate=6),self.observation('c',rate=4)]
  s=peer_scores(rows);self.assertGreater(s['a'],s['b']);self.assertGreater(s['b'],s['c'])
 def test_bursty_delivery_is_not_automatic_failure_when_media_keeps_pace(self):
  p=self.playback(startup=1,gap=6,stall_count=5,pace=1.2,peer_score=85)
  self.assertGreater(self.grade(p)['score'],45)
 def test_slow_group_is_not_forced_to_have_A(self):
  p=self.playback(startup=4,gap=2,stall_count=3,pace=.85,peer_score=100)
  self.assertNotEqual(self.grade(p)['grade'],'A')
if __name__=='__main__':unittest.main()
