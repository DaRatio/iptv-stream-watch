"""Small, read-only consumer report; no provider requests or secret access."""
import time
import json
import statistics


def graded_server(url, availability, playback, now):
    row={'url':url,'grade':'—','score':None,'checked_at':None,'provisional':True,'reason':'Stream not checked yet'}
    access_fresh=bool(availability and now-availability['last_at']<=86400)
    row.update(reply_seconds=availability.get('startup') if access_fresh else None,
               stream_successes=playback['successes'] if playback else None,
               stream_samples=playback['samples'] if playback else None,
               read_gap_seconds=playback.get('max_gap',playback.get('gap')) if playback and playback['successes'] else None)
    row['checked_at']=max(availability['last_at'] if availability else 0,playback.get('last_at',0) if playback else 0) or None
    if not playback or not playback['samples']:
        if access_fresh and availability.get('reason') in ('dns_error','http_401','http_403','connection_refused'):
            row.update(grade='F',score=0,reason='Endpoint unreachable or access denied; no stream could open')
        return row
    n=playback['samples'];success=playback['successes'];runs=playback['runs']
    incomplete=playback.get('incomplete',0)
    if incomplete==n:
        row['reason']='Previous samples incomplete; awaiting a full retest'
        return row
    if not success and runs<3 and access_fresh and availability['successes']:
        row['reason']='Stream sample failed; more evidence needed'
        return row
    reliability=success/n
    startup=playback.get('startup')
    gap=playback.get('gap')
    stalls=playback.get('stall_count') or 0
    pace=playback.get('pace')
    retries=playback.get('retries') or 0
    def ramp(v,excellent,poor):
        if v is None:return .5
        return max(0.0,min(1.0,(poor-v)/(poor-excellent)))
    # Continuous physical scales: no pass count or all-or-nothing A criteria.
    timing=20*ramp(startup,.25,6)+25*ramp(gap,.1,10)
    timing+=15/(1+.2*stalls)
    timing+=40*max(0,min(1,(pace-.7)/.3)) if pace is not None else 20
    timing=max(0,timing-min(15,3*retries/max(1,n)))
    peer=playback.get('peer_score')
    score=reliability*timing*(1 if peer is None else .6+.4*peer/100)
    full=playback.get('full_samples') or 0
    verified=playback.get('verified_full_samples') or 0
    if not full:score*=.85  # short historical bursts provide weaker evidence
    grade=next((g for minimum,g in ((85,'A'),(70,'B'),(55,'C'),(40,'D')) if score>=minimum),'F')
    reason=('Score %.1f/100: delivery reliability %.0f%%; startup %s; post-startup gap %s; average gaps ≥1s %.1f'
            %(score,100*reliability,'unknown' if startup is None else '%.2fs'%startup,
              'unknown' if gap is None else '%.2fs'%gap,stalls))
    if peer is not None:reason+='; same-channel peer score %.1f/100'%peer
    if not full:reason+='; provisional short-sample evidence'
    row.update(grade=grade,score=round(score,3),absolute_quality_score=round(timing,3),
               peer_score=round(peer,3) if peer is not None else None,
               provisional=runs<3 or (success>0 and (full<3 or verified<n)),reason=reason)
    return row


def peer_scores(observations):
    groups={}
    for r in observations:
        if r['status']!='completed' or r.get('mapping')!='catalog' or (r.get('duration') or 0)<29.5:
            continue
        q=json.loads(r.get('quality') or '{}')
        if q.get('target_seconds')!=30:continue
        item=dict(endpoint=r['endpoint'],startup=r.get('startup'),
                  gap=q.get('steady_longest_gap_seconds'),rate=q.get('steady_mbps'),
                  stalls=q.get('stall_count'),pace=q.get('media_pace_ratio'))
        groups.setdefault((r['run_id'],r['channel_key']),[]).append(item)
    values={}
    for rows in groups.values():
        if len({r['endpoint'] for r in rows})<2:continue
        # Median of the best quarter reduces dependence on one extreme sample.
        benchmarks={}
        for field,lower in (('startup',True),('gap',True),('rate',False),('stalls',True),('pace',False)):
            numbers=sorted((r[field] for r in rows if r[field] is not None),reverse=not lower)
            if numbers:benchmarks[field]=statistics.median(numbers[:max(1,(len(numbers)+3)//4)])
        for r in rows:
            points=weights=0
            for field,weight,lower,offset in (('startup',25,True,.25),('gap',35,True,.1),
                                            ('rate',20,False,0),('stalls',10,True,1),('pace',10,False,0)):
                actual=r[field];best=benchmarks.get(field)
                if actual is None or best is None:continue
                if lower:ratio=(best+offset)/(actual+offset)
                else:ratio=actual/best if best>0 else 1
                points+=weight*max(0,min(1,ratio));weights+=weight
            if weights:values.setdefault(r['endpoint'],[]).append(100*points/weights)
    return {endpoint:statistics.mean(scores) for endpoint,scores in values.items()}


def phone_report(monitor):
    from monitor import eligible
    now=time.time()
    entries=monitor.reload_inventory()
    with monitor.store.db() as c:
        # Keep each endpoint's most recent observation, even when the newest run
        # covered a smaller scope. A spot check must not erase other saved grades.
        access={r['endpoint']:dict(last_at=r['at'],successes=int(r['status']=='completed'),
                                  measured=1,startup=r['startup'],reason=r['reason']) for r in c.execute('''
          SELECT endpoint,at,status,startup,reason FROM attempts a WHERE kind='light'
          AND id=(SELECT MAX(b.id) FROM attempts b WHERE b.kind='light' AND b.endpoint=a.endpoint)''')}
        playback={r['endpoint']:dict(r) for r in c.execute('''
          SELECT endpoint,COUNT(*) AS samples,COUNT(DISTINCT run_id) AS runs,
          SUM(status='completed') AS successes,MAX(at) AS last_at,SUM(mapping='catalog') AS verified_samples,
          AVG(CASE WHEN status='completed' THEN startup END) AS startup,
          AVG(CASE WHEN status='completed' THEN COALESCE(json_extract(quality,'$.steady_longest_gap_seconds'),gap) END) AS gap,
          MAX(CASE WHEN status='completed' THEN COALESCE(json_extract(quality,'$.steady_longest_gap_seconds'),gap) END) AS max_gap,
          AVG(json_extract(quality,'$.stall_count')) AS stall_count,SUM(retry_count) AS retries,
          AVG(CASE WHEN status='completed' THEN json_extract(quality,'$.media_pace_ratio') END) AS pace,
          MIN(CASE WHEN status='completed' THEN json_extract(quality,'$.media_pace_ratio') END) AS min_pace,
          SUM(status='completed' AND json_extract(quality,'$.media_pace_ratio') IS NOT NULL) AS pace_samples,
          SUM(status='completed' AND duration>=29.5 AND json_extract(quality,'$.target_seconds')=30) AS full_samples,
          SUM(status='completed' AND duration>=29.5 AND mapping='catalog' AND json_extract(quality,'$.target_seconds')=30) AS verified_full_samples,
          SUM(status='incomplete') AS incomplete
          FROM attempts a WHERE kind='stream' AND at>=? AND status IN ('completed','failed','incomplete')
          AND (json_extract(quality,'$.target_seconds')=30 OR NOT EXISTS (SELECT 1 FROM attempts n WHERE n.endpoint=a.endpoint AND n.kind='stream' AND n.at>=? AND json_extract(n.quality,'$.target_seconds')=30))
          GROUP BY endpoint''',(now-86400,now-86400))}
    with monitor.store.db() as c:
        peers=peer_scores([dict(r) for r in c.execute("SELECT * FROM attempts WHERE kind='stream' AND at>=?",(now-86400,))])
    for endpoint,score in peers.items():
        if endpoint in playback:playback[endpoint]['peer_score']=score
    rows=[graded_server(e,access.get(e),playback.get(e),now) for e in eligible(entries,'all')]
    order={'A':0,'B':1,'C':2,'D':3,'—':4,'F':5}
    rows.sort(key=lambda r:(order[r['grade']],-(r['score'] or 0),r['url']))
    return dict(servers=rows,updated_at=max((r['checked_at'] or 0 for r in rows),default=0),
                provisional=any(r['provisional'] for r in rows if r['grade']!='—'),
                paused=bool(monitor.store.get('provider_paused') or monitor.store.get('cleanup_blocked')))
