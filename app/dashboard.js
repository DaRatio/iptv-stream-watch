'use strict';
let report=null, filter=null, busy=false;
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const host=s=>{try{return new URL(s).hostname}catch{return s}};
const num=(v,d=2)=>v===null||v===undefined?'—':Number(v).toFixed(d);
const date=t=>t?new Date(t*1000).toLocaleString(undefined,{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'}):'—';
const age=t=>{const n=Math.max(0,Date.now()/1000-t);return n<60?'Just now':n<3600?Math.floor(n/60)+'m ago':n<86400?Math.floor(n/3600)+'h ago':Math.floor(n/86400)+'d ago'};
const seconds=v=>v===null||v===undefined?'—':num(v)+'s';
const bytes=v=>v===null||v===undefined?'—':v<1024?v+' B':v<1048576?num(v/1024,1)+' KiB':num(v/1048576,2)+' MiB';
const badge=s=>`<span class="badge ${esc(s)}">${esc(s)}</span>`;
const empty=(n,text)=>`<tr><td colspan="${n}" class="empty">${esc(text)}</td></tr>`;

const tableSorts={};
const tableColumns={
 rankings:['endpoint','score','ratio','startup','gap','mbps','confidence','last_at'],
 availabilityRows:['endpoint','ratio','startup','last_at'],
 samples:['endpoint','channel_name','status','duration','startup','gap','cleanup','at'],
 channelHistory:['channel_name','attempts','ratio','last_at'],
 endpoints:['url','groups','eligibility']
};
function sortValue(row,key){
 if(key==='ratio'){const total=row.measured??row.attempts;return total?row.successes/total:null}
 if(key==='endpoint')return host(row.endpoint);
 if(key==='groups')return row.groups.join(' · ');
 if(key==='eligibility')return row.excluded_reason||'Eligible';
 return row[key];
}
function sortedRows(id,rows){
 const state=tableSorts[id];if(!state)return rows;
 return rows.map((row,index)=>({row,index})).sort((a,b)=>{
  const x=sortValue(a.row,state.key),y=sortValue(b.row,state.key);
  if(x===null||x===undefined)return y===null||y===undefined?a.index-b.index:1;
  if(y===null||y===undefined)return -1;
  const difference=typeof x==='number'&&typeof y==='number'?x-y:String(x).localeCompare(String(y),undefined,{numeric:true,sensitivity:'base'});
  return difference*(state.direction==='asc'?1:-1)||a.index-b.index;
 }).map(item=>item.row);
}
function updateSortHeaders(){
 for(const [id,keys]of Object.entries(tableColumns)){
  const heads=$(id).closest('table').querySelectorAll('thead th'),state=tableSorts[id];
  heads.forEach((th,index)=>{const active=state&&state.key===keys[index];th.setAttribute('aria-sort',active?(state.direction==='asc'?'ascending':'descending'):'none');const icon=th.querySelector('.sort-arrow');if(icon)icon.textContent=active?(state.direction==='asc'?'↑':'↓'):'↕'});
 }
}
function setupSortHeaders(){
 for(const [id,keys]of Object.entries(tableColumns)){
  const heads=$(id).closest('table').querySelectorAll('thead th');
  heads.forEach((th,index)=>{const name=th.textContent,key=keys[index];if(!key)return;
   const button=document.createElement('button');button.className='table-sort';button.type='button';
   const text=document.createElement('span');text.textContent=name;const icon=document.createElement('span');icon.className='sort-arrow';icon.setAttribute('aria-hidden','true');icon.textContent='↕';button.append(text,icon);
   button.setAttribute('aria-label','Sort by '+name);button.addEventListener('click',()=>{const old=tableSorts[id];tableSorts[id]={key,direction:old&&old.key===key?(old.direction==='asc'?'desc':'asc'):['endpoint','url','channel_name','status','confidence','groups','eligibility'].includes(key)?'asc':'desc'};if(report)render();else updateSortHeaders()});
   th.replaceChildren(button);
  });
 }
 updateSortHeaders();
}

const reasons={run_budget:'Not tested · 30-minute run budget reached',byte_cap:'Incomplete · emergency byte ceiling reached',dns_temporary:'Temporary DNS failure',dns_error:'Hostname cannot be resolved',connection_refused:'Connection refused',connect_timeout:'Connection timed out',invalid_api_json:'API returned a non-JSON response',api_redirect_blocked:'API redirect blocked; credentials not forwarded',api_response_too_large:'API response exceeded size cap',http_401:'Authentication denied',http_403:'Provider denied access',http_429:'Rate limited',http_404:'Channel or route missing',http_500:'Provider server error',http_502:'Gateway error',http_503:'Provider unavailable',http_504:'Gateway timeout',read_timeout:'Stream stopped delivering',early_end:'Stream ended early',invalid_ts:'TS data validation failed',unexpected_content:'Unexpected response format',connection_error:'Connection failed',hard_timeout:'Connection cap reached',worker_error:'Worker returned no usable data',stream_error:'Stream measurement failed',api_unavailable:'API unavailable or response invalid',missing_channel:'Matching channel absent',ambiguous_channel:'Channel name ambiguous',cancelled:'Cancelled'};
async function action(path,body={}){
  if(!report)return;busy=true;renderControls();
  try{const response=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Monitor-Token':report.csrf},body:JSON.stringify(body)});const data=await response.json();if(!response.ok)throw Error(data.error||'Operation failed');$('error').hidden=true;await refresh()}
  catch(e){$('error').textContent=e.message;$('error').hidden=false}
  finally{busy=false;renderControls()}
}
function renderControls(){
  if(!report)return;
  const active=report.runs.find(r=>r.id===report.active_run),running=active&&['running','queued'].includes(active.status);
  const cooldown=Math.max(report.manual_available_at||0,report.retry_at||0)>Date.now()/1000;
  $('run').disabled=busy||running||cooldown||report.provider_paused||report.cleanup_blocked;
  const override=$('overrideCooldown'),inCooldown=(report.manual_available_at||0)>Date.now()/1000;
  override.hidden=false;
  override.disabled=busy||running||!report.cooldown_override_available||(report.retry_at||0)>Date.now()/1000||report.provider_paused||report.cleanup_blocked;
  override.textContent=!inCooldown?'Override · no active cooldown':report.cooldown_override_available?'Override cooldown once':'Override used · wait for expiry';
  $('scope').disabled=!!running||busy;$('cancel').hidden=!running;$('cancel').disabled=busy;
  $('manualState').textContent=running?'Run in progress':cooldown?'Cooling down':'Ready';
  $('manualDetail').textContent=cooldown?'Available '+date(Math.max(report.manual_available_at,report.retry_at)):'Two-hour limit follows saved usable results';
  const scope=$('scope').value,count=report.scope_counts[scope]||0,stream=$('mode').value==='stream',hybrid=$('mode').value==='hybrid';
  $('mode').disabled=!!running||busy;
  $('schedule').textContent=report.schedule_enabled?'Pause scheduled routine checks':'Enable routine checks every 6 hours';
  $('scopeNote').textContent=stream||hybrid?count+' servers · one shared random channel on every selected server · 30 seconds each · no media byte ceiling · next test starts after verified cleanup. Warm catalogs reduce runtime; first-time catalog checks take longer.':count+' API-only checks; no playback measurement.';
}
function sampleQuality(r){
 let q;try{q=JSON.parse(r.quality||'{}')}catch{return ''}
 if(!q.target_seconds)return '';
 return '<small>'+esc(q.stall_count??0)+' delivery gaps ≥1s after startup · '+esc(seconds(q.steady_longest_gap_seconds))+' longest</small><small>Steady '+esc(num(q.steady_mbps))+' Mbps · Media pace '+(q.media_pace_ratio==null?'unavailable':esc(num(q.media_pace_ratio))+'×')+'</small>';
}
function samples(){
  const rows=sortedRows('samples',report.recent.filter(r=>(!filter||r.endpoint===filter)&&r.kind===report.mode));
  $('sampleLabel').textContent=(report.mode==='stream'?'Stream delivery results':'Account API results')+(filter?' for '+host(filter):'; API and stream observations are kept separate.');
  $('clearFilter').hidden=!filter;
  $('samples').innerHTML=rows.map(r=>`<tr><td>${esc(host(r.endpoint))}</td><td>${esc(r.channel_name)}<small>${r.channel_id?'ID '+esc(r.channel_id):''}${r.mapping==='reference_id'?' · Channel mapping unverified':''}</small></td><td>${badge(r.status)}${r.retry_count?'<small>'+r.retry_count+' retries</small>':''}<small>${esc(reasons[r.reason]||r.reason||(r.channel_key==='account api availability'?'Authentication confirmed':'TS data received'))}</small></td><td>${r.duration?num(r.duration)+'s':'—'}<small>${r.bytes?bytes(r.bytes):''}</small>${sampleQuality(r)}</td><td>${seconds(r.startup)}</td><td>${seconds(r.gap)}</td><td>${r.channel_key==='account api availability'?'No stream opened':r.status==='unavailable'?'Could not open / match':r.cleanup?'Worker closed':'⚠ Unverified'}</td><td>${date(r.at)}</td></tr>`).join('')||empty(8,'No samples recorded yet.');

}
function render(){
  const latest=report.runs[0],active=report.runs.find(r=>r.id===report.active_run),leader=report.rankings.find(r=>r.score!==null);
  $('connection').textContent='● Connected to server';$('updated').textContent='Updated '+new Date().toLocaleTimeString();
  $('alert').hidden=!report.alert;$('alert').textContent=report.alert||'';
  if(report.provider_paused&&!report.cleanup_blocked){const btn=document.createElement('button');btn.textContent='Resume after resolving provider issue';btn.className='secondary';btn.addEventListener('click',()=>{if(confirm('Resume testing after resolving the provider rejection or rate limit? This does not start a run.'))action('resume')});$('alert').append(document.createElement('br'),btn)}
  $('runState').textContent=active?active.status:latest?latest.status:'No comparison yet';
  $('runDetail').textContent=active?`${active.done} / ${active.total||'…'} observations`:latest?date(latest.ended||latest.started):'Single-point baseline available below';
  $('leader').textContent=leader?host(leader.endpoint):'Awaiting comparison';
  $('leaderDetail').textContent=leader?leader.confidence+' · '+leader.matched_samples+' samples':'Run a comparison to build rankings';
  $('scheduleState').textContent=report.schedule_enabled?'Every 6 hours':'Off';
  $('scheduleDetail').textContent=report.unattended_gate||'Next slot '+date(report.next_scheduled_at);
  $('progressWrap').hidden=!active;if(active){$('progress').style.width=(active.total?Math.min(100,active.done/active.total*100):3)+'%';$('progressText').textContent=active.message}
  $('rankings').innerHTML=sortedRows('rankings',report.rankings).map(r=>`<tr><td><button class="endpoint-btn" data-endpoint="${esc(r.endpoint)}">${esc(host(r.endpoint))}</button><small>${esc(r.failure_label||'Click to inspect channel samples')}</small></td><td><span class="score">${num(r.score,1)}</span><small>${r.matched_samples} ${report.mode==='light'?'checks':'matched'}</small></td><td>${r.successes}/${r.measured}<small>${r.incomplete?r.incomplete+' incomplete':r.unavailable?r.unavailable+' unavailable':num(r.success_percent,0)+'% delivered'}</small></td><td>${seconds(r.startup)}</td><td>${seconds(r.gap)}</td><td>${num(r.mbps)} Mbps</td><td>${esc(r.confidence)}</td><td title="${esc(date(r.last_at))}">${age(r.last_at)}</td></tr>`).join('')||empty(8,'No samples of this type in this window. Availability-only results appear in that test view; your initial stream baseline is preserved below.');
  $('availabilityPanel').hidden=report.mode==='light';$('availabilityRows').innerHTML=sortedRows('availabilityRows',report.availability_rankings||[]).map(r=>`<tr><td>${esc(host(r.endpoint))}</td><td>${r.successes}/${r.measured} succeeded</td><td>${seconds(r.startup)}</td><td>${age(r.last_at)}</td></tr>`).join('')||empty(4,'No availability observations yet.');
  $('legacy').hidden=!report.legacy;if(report.legacy){const l=report.legacy;$('legacy').textContent=`Initial single-channel baseline: ${host(l.endpoint)} · ${l.channel} · startup ${l.startup_seconds}s · ${l.average_mbps} Mbps · longest gap ${l.longest_read_gap_seconds}s · ${l.sample_seconds}s received. Cleanup verified locally. This historical sample is separate from comparison rankings.`}
  $('runs').innerHTML=report.runs.map(r=>`<article class="run-item"><div><b>${date(r.started)}</b>${badge(r.status)}</div><p>${esc(r.message)}</p><p>${r.done}/${r.total} observations · ${r.usable} successful observations · ${esc(r.scope)} scope · ${esc(r.mode)} · ${esc(r.source)} · ${r.ended?num((r.ended-r.started)/60,1)+' min':'In progress'}</p><div class="channel-list">${r.channels.map(ch=>`<span class="chip">${esc(ch.name)}</span>`).join('')}</div></article>`).join('')||'<div class="empty">No comparison runs yet.</div>';
  $('excluded').innerHTML=report.excluded.map(c=>`<article class="run-item"><div><b>${esc(c.name)}</b><button class="secondary restore" data-key="${esc(c.key)}">Restore to pool</button></div><p>Excluded ${date(c.excluded_at)} · ${esc(c.reason)}</p></article>`).join('')||'<div class="empty">No channels permanently excluded. Evidence will accumulate as comparisons run.</div>';
  $('channelHistory').innerHTML=sortedRows('channelHistory',report.channel_health).map(c=>`<tr><td>${esc(c.channel_name)}</td><td>${c.attempts}</td><td>${c.successes}</td><td>${date(c.last_at)}</td></tr>`).join('')||empty(4,'No new stream spot checks yet. Availability-only checks do not classify channel health.');
  $('endpoints').innerHTML=sortedRows('endpoints',report.inventory).map(e=>`<tr><td>${esc(e.url)}</td><td>${esc(e.groups.join(' · '))}</td><td>${e.excluded_reason?esc(e.excluded_reason):'<span class="badge">Eligible</span>'}</td></tr>`).join('');
  renderControls();samples();updateSortHeaders();
}
async function refresh(){try{const r=await fetch('/api/report?window='+$('window').value+'&mode='+($('mode').value==='light'?'light':'stream'));if(!r.ok)throw Error('Reporting service unavailable');report=await r.json();render()}catch(e){$('connection').textContent='● Disconnected';$('error').textContent=e.message;$('error').hidden=false}}
$('refresh').addEventListener('click',refresh);$('window').addEventListener('change',refresh);$('scope').addEventListener('change',renderControls);$('mode').addEventListener('change',refresh);
$('run').addEventListener('click',()=>{const n=report.scope_counts[$('scope').value],mode=$('mode').value;const message=mode==='light'?`Check APIs on ${n} servers? No streams will open.`:`Test the same requested channel across ${n} servers? Each stream sample lasts up to 30 seconds, with at least 10 seconds between requests, sequentially.`;if(confirm(message))action('run',{scope:$('scope').value,mode})});
$('schedule').addEventListener('click',()=>{if(confirm(report.schedule_enabled?'Pause scheduled checks?':'Enable the routine every 6 hours? API checks plus one bounded stream sample per selected server, using the same channel.'))action('schedule',{enabled:!report.schedule_enabled,scope:$('scope').value})});
$('overrideCooldown').addEventListener('click',()=>action('run-override',{scope:$('scope').value,mode:$('mode').value}));
$('cancel').addEventListener('click',()=>action('cancel'));
$('clearFilter').addEventListener('click',()=>{filter=null;samples()});
document.addEventListener('click',e=>{const tab=e.target.closest('[data-tab]');if(tab){document.querySelectorAll('.tab').forEach(t=>t.classList.toggle('active',t===tab));document.querySelectorAll('.tab-page').forEach(p=>p.hidden=p.id!==tab.dataset.tab)}const endpoint=e.target.closest('[data-endpoint]');if(endpoint){filter=endpoint.dataset.endpoint;samples();$('samples').closest('.table-wrap').scrollIntoView({behavior:'smooth',block:'start'})}const restore=e.target.closest('.restore');if(restore&&confirm('Restore this channel to the test pool? New exclusion evidence will start from now.'))action('restore',{key:restore.dataset.key})});
$('export').addEventListener('click',()=>{if(!report)return;const {csrf,...redacted}=report;const blob=new Blob([JSON.stringify(redacted,null,2)],{type:'application/json'});const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='stream-watch-'+new Date().toISOString().slice(0,10)+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)});
setupSortHeaders();refresh();setInterval(refresh,5000);
