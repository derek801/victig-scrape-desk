// The Inbox Health page: the self-healing dashboard. Draws /api/heal/data (rebuilt nightly) with the ranking in
// heal_rank.js; uses $, esc, fmt, api, ago, dlg, hideable and hiddenLink from index.html.
let healData=null, healDraft=null, healAll=false, healOff=false;
const pct=v=>v==null?"–":(v*100).toFixed(2)+"%";
const md=d=>d?new Date(d.slice(0,10)+"T12:00:00").toLocaleDateString([],{month:"short",day:"numeric"}):"–";
const addDays=(d,n)=>{const x=new Date(d.slice(0,10)+"T12:00:00Z");x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10)};
const nth=n=>n+(["th","st","nd","rd"][n%100>10&&n%100<14?0:n%10]||"th");

async function loadHeal(){
  try{const r=await fetch("/api/heal/data");if(r.status===401){location.href="/login";return}if(!r.ok)throw new Error("status "+r.status);healData=await r.json()}
  catch(e){console.error(e);$("healUpdated").textContent=healData&&healData.date?`Can't refresh. These numbers were updated ${ago(healData.updated_at)}.`:"Could not load. Trying again shortly.";return}
  renderHeal();
}
const healRules=()=>healData.rules.effective;
const parkedInboxes=()=>(healData.rotations||[]).filter(r=>r.status==="parked"||r.status==="rested").reduce((a,r)=>a+(r.inboxes||0),0);
function healRanked(cfg){const ranked=healRank.score(healData.rows||[],cfg,healData.date||healData.today);return {ranked,...healRank.pick(ranked,cfg,parkedInboxes())}}

const windowWords=()=>healData.window_from?"since "+md(healData.window_from):"all time";
const isoDay=d=>new Date(d+"T12:00:00Z").getUTCDay();
function nextParkDate(day,parkDay){let [y,m,d]=day.split("-").map(Number);if(d>=parkDay){m++;if(m>12){m=1;y++}}return `${y}-${String(m).padStart(2,"0")}-${String(parkDay).padStart(2,"0")}`}

function renderHeal(){
  const d=healData;
  $("healUpdated").textContent=d.date?`Updated ${ago(d.updated_at)}.`:"The first numbers are still being read from Bison. This takes a few minutes after an update.";
  const errs=(d.errors||[]).length?[["amber","Some history could not be read from Bison, so parts of this page may be incomplete.",null,"margin-bottom:0"]]:[];
  const hb=hideable(errs);$("healNotes").innerHTML=hb.html+hiddenLink(hb.hidden);
  for(const id of ["healWorkspace","healTrendCard","healDomainsCard","healLogCard","healRulesCard"])$(id).hidden=!d.date;
  const nc=Object.entries(d.not_connected||{});
  $("healCleanup").textContent=nc.length?`To clean up in Bison: ${nc.map(([k,n])=>`${k} has ${n} disconnected inbox${n>1?"es":""} in active campaigns`).join("; ")}.`:"";
  if(!d.date)return;
  const run=healRanked(healRules());
  drawWorkspace(run);drawTrend();drawDomains(run);drawLog();loadPlan();loadApproval();loadAuto();
  // never redraw the form under someone's cursor
  if(healDraft||$("healRules").contains(document.activeElement))drawPreview();else drawRules();
}

function drawWorkspace(run){
  const h=healData.history||[],last=h[h.length-1],before=h[h.length-21],cfg=healRules();
  const change=last&&before?(last.rate-before.rate)*100:null;
  const rotating=(healData.rotations||[]).filter(r=>r.status==="parked").length;
  const cell=(v,l,s)=>`<div class="kpi"><div class="v">${v}</div><div class="l">${l}</div><div class="s">${s}</div></div>`;
  const would=run.picked.length?"Would park: "+run.picked.map(r=>`<button class="link" data-score="${esc(r.domain)}">${esc(r.domain)}</button>`).join(", "):"Nothing would be parked";
  $("healWorkspace").innerHTML=
    cell(last?pct(last.rate):"–","Reply rate, last 7 days",change==null?"Not enough history to compare yet":`${change>=0?"Up":"Down"} ${Math.abs(change).toFixed(2)} percentage points on 4 weeks ago`)+
    cell(rotating,"Domains parked now",`${run.ranked.length} in active campaigns, ${run.ranked.filter(r=>r.z!==null).length} scored`)+
    cell(md(nextParkDate(healData.date,cfg.park_day)),`Next park date (<span id="parkNote">checking</span>)`,would);
}

function events(){
  const out=[],cfg=healRules(),today=healData.date;
  for(const r of healData.rotations||[]){
    const p=r.replacement||{},c=r.cancel||{},add=(date,label)=>date&&out.push({date:date.slice(0,10),label,domain:r.domain,future:date.slice(0,10)>today});
    add(r.parked_at,"parked");add(p.ordered_at,"replacement ordered");add(p.arrived,"replacement in Bison, warming");
    add(p.swapped_at||p.swap_due,p.swapped_at?"replacement swapped in":"replacement due to swap in");
    add(c.at,"cancelled");if(r.status==="parked"&&r.parked_at)add(addDays(r.parked_at,cfg.rest_days),"rest ends");
  }
  return out;
}

function drawTrend(){
  const h=healData.history||[],box=$("healTrend");
  if(h.length<2){box.innerHTML=`<p class="muted">No daily numbers from Bison yet.</p>`;return}
  const W=Math.max(300,box.clientWidth||900),H=200,pl=44,pr=14,pt=22,pb=28;
  const ev=events().filter(e=>e.date>=h[0].date),days=h.map(p=>p.date);
  const end=ev.filter(e=>e.future).map(e=>e.date).sort().pop();
  for(let d=days[days.length-1];end&&d<end;){d=addDays(d,1);if(isoDay(d)%6)days.push(d)}
  const at=d=>{let i=days.findIndex(x=>x>=d);return i<0?days.length-1:i};
  const x=i=>pl+i/(days.length-1)*(W-pl-pr);
  const max=Math.max(...h.map(p=>p.rate))*100,step=max<=1.5?0.5:max<=4?1:2,top=Math.ceil(max*1.1/step)*step||1;
  const y=v=>H-pb-v/top*(H-pb-pt);
  let s=`<svg width="${W}" height="${H}" role="img" aria-label="7-day reply rate by weekday">`;
  for(let v=0;v<=top+1e-9;v+=step)s+=`<line x1="${pl}" x2="${W-pr}" y1="${y(v)}" y2="${y(v)}" class="grid"/><text x="${pl-7}" y="${y(v)+4}" text-anchor="end">${v}%</text>`;
  const every=Math.ceil(days.length/Math.max(3,Math.floor(W/90)));
  days.forEach((d,i)=>{if((i%every===0&&x(days.length-1)-x(i)>=90)||i===days.length-1)s+=`<text x="${x(i)}" y="${H-8}" text-anchor="${i===0?"start":i===days.length-1?"end":"middle"}">${md(d)}</text>`});
  if(days[days.length-1]>healData.date){const from=x(at(healData.date));s+=`<rect x="${from}" y="${pt}" width="${W-pr-from}" height="${H-pb-pt}" class="future"/>`}
  const marks={};ev.forEach(e=>{const i=at(e.date);(marks[i]=marks[i]||[]).push(e)});
  for(const [i,list] of Object.entries(marks)){const X=x(+i),tip=list.map(e=>`${md(e.date)}: ${e.domain} ${e.label}`).join("\n");
    s+=`<g class="mark"><title>${esc(tip)}</title><line x1="${X}" x2="${X}" y1="${pt}" y2="${H-pb}"/><rect x="${X-6}" y="${pt}" width="12" height="${H-pb-pt}" class="hit"/>${list.length>1?`<rect x="${X-10}" y="2" width="20" height="15" rx="7.5" class="badge"/><text x="${X}" y="13" text-anchor="middle" class="badgetext">${list.length}</text>`:""}</g>`}
  s+=`<polyline class="line" points="${h.map(p=>x(days.indexOf(p.date)).toFixed(1)+","+y(p.rate*100).toFixed(1)).join(" ")}"/>`;
  h.forEach(p=>{const X=x(days.indexOf(p.date));s+=`<circle cx="${X}" cy="${y(p.rate*100)}" r="5" class="pt"><title>7 days to ${md(p.date)}: ${pct(p.rate)} (${fmt(p.replies)} replies from ${fmt(p.sends)} sends)</title></circle>`});
  box.innerHTML=s+`</svg>`;
  $("healTrendNote").textContent=ev.length?"Dashed lines are rotation steps. The shaded part shows planned dates.":"No rotations yet, so there are no event lines.";
  const list=ev.slice().sort((a,b)=>a.date<b.date?-1:1);
  $("healEvents").hidden=!list.length;
  $("healEventList").innerHTML=list.map(e=>`<li><b>${md(e.date)}</b>${e.future?" (planned)":""}: ${esc(e.domain)} ${e.label}</li>`).join("");
}

function spark(values,kind,max){
  const v=values.filter(x=>x!=null);if(v.length<2)return `<span class="muted">–</span>`;
  const W=70,H=22;
  if(kind==="bars"){const bw=W/values.length;
    return `<svg width="${W}" height="${H}" aria-hidden="true">${values.map((n,i)=>{const h=Math.max(1,(n||0)/max*H);return `<rect x="${i*bw+0.5}" y="${H-h}" width="${bw-1.5}" height="${h}" class="sbar"/>`}).join("")}</svg>`}
  const y=n=>2+(max-n)/(2*max)*(H-4);
  const pts=values.map((n,i)=>n==null?null:[i/(values.length-1)*W,y(n),n]).filter(Boolean);
  return `<svg width="${W}" height="${H}" aria-hidden="true"><line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" class="zero"/>${pts.slice(1).map((p,i)=>`<line x1="${pts[i][0]}" y1="${pts[i][1]}" x2="${p[0]}" y2="${p[1]}" class="${p[2]<=-2?"below":"above"}"/>`).join("")}</svg>`;
}

// The score as it would have read on each of the last 10 weekdays: today's window minus what was sent after that day.
function scoreHistory(cfg){
  const days=healData.d10_days||[],out={};
  days.forEach((day,k)=>{
    const rows=(healData.rows||[]).map(r=>{const after=a=>a.slice(k+1).reduce((x,y)=>x+y,0);
      return {...r,sent:Math.max(0,r.sent-after(r.d10[0])),rep:Math.max(0,r.rep-after(r.d10[1]))}});
    healRank.score(rows,cfg,day).forEach(r=>{(out[r.domain]=out[r.domain]||[]).push(r.z)});
  });
  return out;
}

function statusOf(r,i,run){
  const rot=(healData.rotations||[]).find(x=>x.domain===r.domain&&x.status==="parked");
  if(rot){
    const sentAfter=(healData.d10_days||[]).some((day,k)=>day>rot.parked_at.slice(0,10)&&((r.d10||[[]])[0][k]||0)>0);
    if(sentAfter)return `<span class="pill critical">Parked but still sending: check its campaigns</span>`;
    const left=Math.max(0,Math.round((Date.parse(addDays(rot.parked_at,healRules().rest_days))-Date.parse(healData.date))/864e5));return `<span class="pill new">Parked, ${left} days of rest left</span>`}
  const repl=(healData.rotations||[]).find(x=>(x.replacement||{}).domain===r.domain&&x.replacement.status==="warming");
  if(repl)return `<span class="pill new">Replacement, day ${warmDay(repl.replacement)} of ${healRules().warm_days}</span>`;
  if(run.picked.some(p=>p.domain===r.domain))return `<span class="pill critical">Would be parked next</span>`;
  if(r.z!==null&&i<5)return `<span class="pill warn">5 weakest</span>`;
  if(r.held==="cancelled at Hypertide")return `<span class="pill critical">Cancelled at Hypertide but still in a campaign</span>`;
  if(r.excluded)return `<span class="why">${esc(r.excluded.charAt(0).toUpperCase()+r.excluded.slice(1))}</span>`;
  return "";
}
const warmDay=p=>Math.round((Date.parse(healData.date)-Date.parse(p.arrived))/864e5);

const TOP=10;
function drawDomains(run){
  const hist=scoreHistory(healRules()),win=windowWords();
  const zMax=Math.max(2,...Object.values(hist).flat().filter(x=>x!=null).map(Math.abs));
  const sMax=Math.max(1,...run.ranked.flatMap(r=>(r.d10||[[]])[0]));
  const rotating=new Set((healData.rotations||[]).filter(x=>x.status==="parked").flatMap(x=>[x.domain,(x.replacement||{}).domain]));
  const name=(d,status)=>`<td class="c-dom"><button class="link" data-domain="${esc(d)}" title="${esc(d)}">${esc(d)}</button><div class="m-status">${status}</div></td>`;
  const row=(r,i)=>{const status=statusOf(r,i,run);return `<tr class="${r.z===null?"off":""}">
    <td class="c-n muted">${r.z===null?"":i+1}</td>${name(r.domain,status)}
    <td class="num">${pct(r.reply_rate)}</td>
    <td class="num c-grp">${r.peer_rate==null?"–":pct(r.peer_rate)}${r.peer_rate==null?"":`<span class="muted"> (${r.peers})</span>`}</td>
    <td class="num">${r.z===null?"–":`<button class="link score ${r.z<=-2?"att":""}" data-score="${esc(r.domain)}" aria-label="Why ${esc(r.domain)} scores ${r.z.toFixed(2)}">${r.z.toFixed(2)}</button>`}</td>
    <td class="c-spark">${spark(hist[r.domain]||[],"line",zMax)}</td>
    <td class="c-spark">${spark((r.d10||[[]])[0],"bars",sMax)}</td>
    <td class="num c-warm">${r.warm10==null?"–":r.warm10}</td>
    <td class="num c-sends">${fmt(r.sent)}</td>
    <td class="num c-inb">${fmt(r.inboxes)}</td>
    <td class="c-status">${status}</td></tr>`};
  const divider=t=>`<tr class="divider"><td colspan="11">${t}</td></tr>`;
  const rows=[];let unranked=false;
  run.ranked.forEach((r,i)=>{
    if(!healAll&&i>=TOP&&!rotating.has(r.domain))return;
    if(r.z===null&&!unranked){unranked=true;rows.push(divider("Not ranked"))}
    rows.push(row(r,i))});
  if(healOff){rows.push(divider("Not sending"));(healData.others||[]).forEach(o=>{const why=`<span class="why">${esc(o.why.charAt(0).toUpperCase()+o.why.slice(1))}</span>`;rows.push(`<tr class="off"><td class="c-n"></td>${name(o.domain,why)}
    <td class="num">–</td><td class="num c-grp">–</td><td class="num">–</td><td class="c-spark"></td><td class="c-spark"></td><td class="num c-warm">–</td><td class="num c-sends">${fmt(o.sent)}</td><td class="num c-inb">${fmt(o.inboxes)}</td><td class="c-status">${why}</td></tr>`)})}
  const focused=document.activeElement&&$("healTable").contains(document.activeElement)?document.activeElement.dataset:null;
  $("healTable").innerHTML=`<thead><tr><th class="c-n">#</th><th class="c-dom">Domain</th><th class="num">Reply rate</th><th class="num c-grp" title="Reply rate of the similar domains. In brackets: how many, including some too small to score">Group rate</th><th class="num">Score</th><th class="c-spark">Score, last 10 weekdays</th><th class="c-spark">Sends, last 10 weekdays</th><th class="num c-warm">Warm-up, 10 days</th><th class="num c-sends">Sends</th><th class="num c-inb">Inboxes</th><th class="c-status">Status</th></tr></thead><tbody>${rows.join("")||`<tr><td colspan="11" class="muted">No sending domains.</td></tr>`}</tbody>`;
  if(focused){const key=focused.score?`[data-score="${focused.score}"]`:focused.domain?`[data-domain="${focused.domain}"]`:null,el=key&&$("healTable").querySelector(key);if(el)el.focus({preventScroll:true})}
  $("healWindow").textContent=`Reply rate, group rate and sends: ${win}${healData.window_from?"":" (until 14 days of nightly records exist)"}. Score: below zero means fewer replies than similar domains. Select a score for the math, a domain for its history.`;
  $("healShowAll").hidden=run.ranked.length<=TOP;
  $("healShowAll").textContent=healAll?`Show the ${TOP} weakest only`:`Show all ${run.ranked.length} domains`;
  $("healShowOff").textContent=healOff?"Hide domains not sending":`Include domains not sending (${(healData.others||[]).length})`;
  $("healShowOff").setAttribute("aria-pressed",healOff);
}

const REPL={awaiting_order:"Not ordered (ordering is off)",ordered:"Ordered",warming:"Warming up",swapped:"Now sending"};
const NOW={parked:"Resting",rested:"Rest over, not cancelled",cancelled:"Cancelled"};
function drawLog(){
  const list=healData.rotations||[],cfg=healRules();
  $("healLog").innerHTML=list.length?`<thead><tr><th>Parked domain</th><th>Parked</th><th class="num c-mid">Rate when parked / group</th><th class="num c-mid">Inboxes</th><th>Rest ends</th><th class="c-mid">Now</th><th>Replacement</th></tr></thead><tbody>${list.slice().reverse().map(r=>{const p=r.replacement||{};
    const progress=p.status==="warming"&&p.arrived?`, day ${warmDay(p)} of ${cfg.warm_days}`+(p.swap_due?`, swaps in ${md(p.swap_due)}`:""):"";
    return `<tr><td><button class="link" data-domain="${esc(r.domain)}">${esc(r.domain)}</button></td><td>${md(r.parked_at)}</td><td class="num c-mid">${pct(r.reply_rate)} / ${pct(r.peer_reply_rate)}</td><td class="num c-mid">${fmt(r.inboxes)}</td><td>${r.parked_at?md(addDays(r.parked_at,cfg.rest_days)):"–"}</td><td class="c-mid">${NOW[r.status]||esc(r.status)}</td><td>${p.domain?esc(p.domain)+": ":""}${REPL[p.status]||"None"}${progress}</td></tr>`}).join("")}</tbody>`
    :`<tbody><tr><td class="muted">Nothing has been parked by this system yet.</td></tr></tbody>`;
}

const RULES=[
  ["domains_per_cycle","Park {} domains each month.","0 pauses parking."],
  ["park_day","Park on day {} of the month.","Used by the automatic monthly rotation."],
  ["compare","Compare each domain with {}.","Different email lists reply at different rates, so compare like with like."],
  ["peer_overlap","Domains are alike when at least {}% of their campaigns are shared.","100% means exactly the same campaigns."],
  ["min_peers","Only score a domain with at least {} others to compare with.","With only a few, the comparison is not reliable."],
  ["min_sends","Skip domains with fewer than {} sends.","Counted over the same period as the table."],
  ["min_domain_age_days","Skip domains younger than {} days.","New domains are still settling."],
  ["min_days_sending","Skip domains sending campaigns for under {} days.","Replies arrive days after a send."],
  ["min_expected_replies","Skip domains expected to get fewer than {} replies.","A few replies either way would swing the score."],
  ["max_park_share","Never have more than {}% of inboxes parked.","A share of all sending inboxes."],
  ["warm_days","Warm a replacement for {} days before it sends.","Used for newly bought replacements; bench domains are already warm."],
  ["rest_days","Rest a parked domain for {} days.","Counted from the day it is parked."],
  ["cancel_after_rest","After the rest, {}.","The Backup Pool keeps warming a cancelled domain at no charge. The first cancel needs your approval."],
];
const CHOICES={compare:[["peers","domains on mostly the same campaigns"],["client","every other domain"]],cancel_after_rest:[["true","cancel it and move it to the Backup Pool"],["false","leave it on the paid plan"]]};
const PERCENT=new Set(["peer_overlap","max_park_share"]);          // stored as a share, typed as a percentage
const shown=(k,v)=>PERCENT.has(k)?Math.round(v*100):v;

function drawRules(){
  const v=healDraft||healRules(),lim=healData.rules.limits;
  $("healRules").innerHTML=RULES.map(([k,sentence,why])=>{
    const [a,b]=sentence.split("{}"),label=esc((a+"…"+b).trim());
    const field=CHOICES[k]?`<select data-rule="${k}" aria-label="${label}">${CHOICES[k].map(([o,t])=>`<option value="${o}" ${String(v[k])===o?"selected":""}>${t}</option>`).join("")}</select>`
      :`<input type="number" data-rule="${k}" aria-label="${label}" value="${shown(k,v[k])}" min="${shown(k,lim[k][0])}" max="${shown(k,lim[k][1])}" step="1">`;
    return `<div class="rule"><div>${esc(a)}${field}${esc(b)}</div><div class="s">${esc(why)}${CHOICES[k]?"":` Allowed: ${shown(k,lim[k][0])} to ${shown(k,lim[k][1])}.`}</div></div>`}).join("");
  drawPreview();
}
function drawPreview(){
  const cfg=healDraft||healRules(),run=healRanked(cfg);
  $("healPreview").innerHTML=`<h3>With these rules, would be parked next</h3>${run.picked.length?`<ol>${run.picked.map(r=>`<li><button class="link" data-score="${esc(r.domain)}">${esc(r.domain)}</button><div class="s">${pct(r.reply_rate)} against ${pct(r.peer_rate)}, score ${r.z.toFixed(2)}, ${r.inboxes} inboxes</div></li>`).join("")}</ol>`:`<p class="muted">Nothing would be parked.</p>`}
    ${run.skipped.length?`<p class="s">Skipped to stay under the parked share: ${esc(run.skipped.join(", "))}.</p>`:""}
    <p class="s">${run.ranked.filter(r=>r.z!==null).length} of ${run.ranked.length} domains in active campaigns are scored.</p>`;
  $("healWould").textContent=healDraft?(run.picked.length?"Would park: "+run.picked.map(r=>r.domain).join(", "):"Would park nothing"):"";
  $("healSave").disabled=$("healDiscard").disabled=!healDraft;
}
function ruleChanged(el){
  const k=el.dataset.rule,lim=healData.rules.limits[k];
  let v=el.value,note="";
  if(k==="cancel_after_rest")v=v==="true";
  else if(k!=="compare"){
    let typed=parseFloat(v);
    if(Number.isNaN(typed))return;
    if(PERCENT.has(k))typed/=100;
    v=Math.min(lim[1],Math.max(lim[0],typed));
    v=PERCENT.has(k)?Math.round(v*100)/100:Math.round(v);
    if(typed>lim[1])note=`Changed to ${shown(k,v)}, the most allowed. `;
    if(typed<lim[0])note=`Changed to ${shown(k,v)}, the least allowed. `;
  }
  healDraft={...(healDraft||healRules()),[k]:v};
  if(RULES.every(([r])=>healDraft[r]===healRules()[r]))healDraft=null;
  $("healRulesNote").textContent=note+(healDraft?"Not saved yet.":"");
  drawPreview();
}
async function saveRules(){
  $("healSave").disabled=true;
  try{healData.rules.effective=await api("/api/heal/rules",healDraft);healDraft=null;renderHeal();drawRules();$("healRulesNote").textContent="Saved."}
  catch(e){$("healRulesNote").textContent="Not saved. Try again.";$("healSave").disabled=false}
}
function discardRules(){healDraft=null;drawRules();$("healRulesNote").textContent=""}

function openDialog(title,html){$("dlgTitle").textContent=title;$("dlgBody").innerHTML=html;if(!dlg.open)dlg.showModal()}

function showScore(domain){
  curDomain=null;
  const r=healRanked(healDraft||healRules()).ranked.find(x=>x.domain===domain);if(!r||r.z===null)return;
  const row=(a,b)=>`<tr><td>${a}</td><td class="num">${b}</td></tr>`;
  openDialog("Why this score: "+domain,`<table class="math"><tbody>
    ${row("Its sends",fmt(r.sent))}
    ${row(`Group rate: ${fmt(r.peer_replies)} replies ÷ ${fmt(r.peer_sends)} sends across ${r.peers} domains`,pct(r.peer_rate))}
    ${row(`Replies expected: ${fmt(r.sent)} × ${pct(r.peer_rate)}`,r.exp.toFixed(1))}
    ${row("Replies it actually got",fmt(r.rep))}
    ${row("Normal up or down from chance, in replies",r.sd.toFixed(2))}
    ${row(`Score: (${fmt(r.rep)} − ${r.exp.toFixed(1)}) ÷ ${r.sd.toFixed(2)}`,`<b>${r.z.toFixed(2)}</b>`)}
    </tbody></table><p class="muted small">Below zero means fewer replies than its group. Under −2 is hard to put down to chance. The lowest scores would be parked first. Counts are ${windowWords()}.</p>`);
}

const chartWidth=()=>Math.max(280,Math.min(840,$("dlgBody").clientWidth-36));
function weeklyChart(t){
  if(!Math.max(0,...t.sent))return `<p class="muted small">No campaign sends yet.</p>`;
  const n=t.sent.length,W=chartWidth(),H=170,pl=40,pr=40,pt=10,pb=22,bw=(W-pl-pr)/n;
  const max=Math.max(1,...t.sent),rates=t.sent.map((s,i)=>s>=50?t.rep[i]/s*100:null),rmax=Math.max(1,Math.ceil(Math.max(0,...rates.map(x=>x||0))));
  const week=i=>addDays(t.w0,i*7),y=v=>H-pb-v/max*(H-pb-pt),ry=v=>H-pb-v/rmax*(H-pb-pt),firstSend=t.totals.first_send;
  const rot=(healData.rotations||[]).find(x=>x.domain===curDomain&&x.parked_at),partial=i=>addDays(week(i),4)>healData.date;
  let s=`<svg width="${W}" height="${H}" role="img" aria-label="weekly sends and reply rate">`,rest="";
  for(let i=0;i<n;i++){const w=week(i);
    if(firstSend&&addDays(w,6)<firstSend)s+=`<rect x="${pl+i*bw}" y="${pt}" width="${bw}" height="${H-pb-pt}" class="warm"/>`;
    if(rot&&addDays(w,6)>=rot.parked_at.slice(0,10)&&w<addDays(rot.parked_at,healRules().rest_days))rest+=`<rect x="${pl+i*bw}" y="${pt}" width="${bw}" height="${H-pb-pt}" class="rest"/>`;
    if(t.sent[i])s+=`<rect x="${pl+i*bw+1}" y="${y(t.sent[i])}" width="${Math.max(1,bw-2)}" height="${H-pb-y(t.sent[i])}" class="sbar${partial(i)?" part":""}"><title>Week of ${md(w)}${partial(i)?" (so far)":""}: ${fmt(t.sent[i])} sends, ${fmt(t.rep[i])} replies, ${fmt(t.int[i])} interested, ${fmt(t.bnc[i])} bounced</title></rect>`}
  s+=rest;
  const runs=[[]];rates.forEach((r,i)=>{if(r==null)runs.push([]);else runs[runs.length-1].push(`${(pl+i*bw+bw/2).toFixed(1)},${ry(r).toFixed(1)}`)});
  runs.filter(r=>r.length).forEach(r=>{s+=r.length>1?`<polyline class="line" points="${r.join(" ")}"/>`:`<circle cx="${r[0].split(",")[0]}" cy="${r[0].split(",")[1]}" r="2.5" class="okpt"/>`});
  const any=rates.some(r=>r!=null);
  s+=`<text x="${pl-6}" y="${pt+8}" text-anchor="end">${fmt(max)}</text><text x="${pl-6}" y="${H-pb}" text-anchor="end">0</text>${any?`<text x="${W-pr+6}" y="${pt+8}">${rmax}%</text><text x="${W-pr+6}" y="${H-pb}">0%</text>`:""}<text x="${pl}" y="${H-6}">${md(week(0))}</text><text x="${W-pr}" y="${H-6}" text-anchor="end">${partial(n-1)?"This week so far":md(week(n-1))}</text></svg>`;
  return s+(any?"":`<p class="muted small">Under 50 sends a week, too few for a weekly reply rate.</p>`);
}
function warmChart(t){
  const n=t.wscore.length,have=t.wscore.filter(x=>x!=null);if(!have.length)return `<p class="muted small">No warm-up history yet.</p>`;
  const W=chartWidth(),H=100,pl=40,pr=40,pt=8,pb=20,lo=Math.min(85,Math.floor(Math.min(...have))),bw=(W-pl-pr)/n;
  const y=v=>H-pb-(v-lo)/(100-lo)*(H-pb-pt),label=v=>`<text x="${pl-6}" y="${y(v)+4}" text-anchor="end">${v}</text>`;
  return `<svg width="${W}" height="${H}" role="img" aria-label="weekly warm-up score"><line x1="${pl}" x2="${W-pr}" y1="${y(90)}" y2="${y(90)}" class="zero"/>${label(100)}${label(90)}${label(lo)}<text x="${pl}" y="${H-4}">${md(t.w0)}</text><text x="${W-pr}" y="${H-4}" text-anchor="end">${md(addDays(t.w0,(n-1)*7))}</text>${t.wscore.map((v,i)=>v==null?"":`<circle cx="${pl+i*bw+bw/2}" cy="${y(v)}" r="3" class="${v<90?"lowpt":"okpt"}"><title>Week of ${md(addDays(t.w0,i*7))}: ${v} from ${fmt(t.wsent[i])} warm-up emails</title></circle>`).join("")}</svg>`;
}
let curDomain=null;
async function showDomain(domain){
  curDomain=domain;
  openDialog(domain,`<p class="muted">Loading…</p>`);
  let t;
  let status=0;
  try{const r=await fetch("/api/heal/domain/"+encodeURIComponent(domain));status=r.status;if(!r.ok)throw new Error("status "+status);t=await r.json()}
  catch(e){if(curDomain===domain)$("dlgBody").innerHTML=`<p class="muted">${status===404?"No history for this domain yet. It appears after the next nightly read.":"Couldn't load the history. Close this and try again."}</p>`;return}
  if(curDomain!==domain)return;
  const a=t.totals,rot=(healData.rotations||[]).find(x=>x.domain===domain&&x.parked_at),cfg=healRules();
  // [label, date, what to say when there is no date]
  const steps=[["Bought",a.bought,"No date on record"],["Inboxes made, warm-up starts",a.created,"No date on record"],["First campaign email",a.first_send,a.sent?"No date on record":"Not yet"],["Parked",rot&&rot.parked_at,"Not parked"],["Rest ends",rot&&addDays(rot.parked_at,cfg.rest_days),"Not parked"],["Replaced",rot&&(rot.replacement||{}).swapped_at,"Not yet"]];
  $("dlgBody").innerHTML=`<ol class="life">${steps.map(([l,d,none])=>{const past=d&&d.slice(0,10)<=healData.date;return `<li class="${past?"done":""}"><b>${d?md(d):none}</b><span>${l}${d&&!past?" (planned)":""}</span></li>`}).join("")}</ol>
    <p class="small">Lifetime: ${fmt(a.sent)} sends, ${fmt(a.replies)} replies (${pct(a.sent?a.replies/a.sent:null)}), ${fmt(a.interested)} interested, ${fmt(a.bounced)} bounced. ${a.connected} of ${a.inboxes} inboxes connected.</p>
    ${t.sent&&t.sent.length?`<h3 class="sub3">Weekly sends (bars) and reply rate (line)</h3>${weeklyChart(t)}<p class="muted small">Grey weeks are warm-up before the first campaign email. Orange weeks are rest.</p>
    <h3 class="sub3">Weekly warm-up score</h3>${warmChart(t)}<p class="muted small">Under 90 is worth a look.</p>`:`<p class="muted small">Weekly history is only kept for domains that are sending or parked.</p>`}`;
}

document.addEventListener("click",e=>{
  const s=e.target.closest&&e.target.closest("[data-score]");if(s){showScore(s.dataset.score);return}
  const d=e.target.closest&&e.target.closest("[data-domain]");if(d)showDomain(d.dataset.domain);
});
document.addEventListener("change",e=>{const k=e.target.dataset&&e.target.dataset.rule;if(k){ruleChanged(e.target);e.target.value=String(shown(k,(healDraft||healRules())[k]))}});
addEventListener("beforeunload",e=>{if(healDraft)e.preventDefault()});
addEventListener("resize",()=>{clearTimeout(window._hr);window._hr=setTimeout(()=>{if(healData&&healData.date&&!$("inboxMain").hidden)drawTrend()},200)});

// ---- the dry run: what a park would do (reads Bison, changes nothing) ----
let planTimer=null;
async function loadPlan(){
  let p;try{const r=await fetch("/api/heal/plan");if(!r.ok)return;p=await r.json()}catch(e){return}
  drawPlan(p);
  if(p.running&&!planTimer)planTimer=setInterval(loadPlan,5000);
  if(!p.running&&planTimer){clearInterval(planTimer);planTimer=null}
}
async function runPlan(){
  $("healPlanBtn").disabled=true;$("healPlanNote").textContent="Reading Bison. This takes a minute or two.";
  try{await api("/api/heal/plan/run",{})}catch(e){$("healPlanBtn").disabled=false;return}
  loadPlan();
}
let planNow={entries:[]};
function drawPlan(p){
  planNow=p;
  $("healPlanBtn").disabled=!!p.running;
  if(p.running)$("healPlanNote").textContent="Reading Bison. This takes a minute or two.";
  else if(p.error)$("healPlanNote").textContent=p.error;
  else $("healPlanNote").textContent=p.at?`Last checked ${ago(p.at)}. Nothing was changed in Bison or at the provider.`:"Reads Bison and takes a minute or two. Changes nothing.";
  if(!p.at){$("healPlan").innerHTML="";return}
  const names=e=>e.sender_names.map(n=>`${n.first_name} ${n.last_name}`.trim()).join(", ")||"the same names";
  $("healPlan").innerHTML=(p.entries.length?"":`<p class="muted">No domain would be parked.</p>`)+p.entries.map(e=>`<div class="entry"><h3>Would park <button class="link" data-domain="${esc(e.domain)}">${esc(e.domain)}</button></h3>
    <div class="small">${pct(e.reply_rate)} against ${pct(e.peer_reply_rate)} for ${e.peers} similar domains (${fmt(e.replies)} replies from ${fmt(e.sends)} sends), score ${e.score.toFixed(2)}. ${e.inboxes} inboxes, daily limit ${e.daily_limit==null?"unknown":e.daily_limit}.</div>
    <ul class="small">${e.leaves.map(c=>`<li>Leaves <b>${esc(c.name||"campaign "+c.id)}</b> (${esc(c.status)}, ${c.inboxes} inboxes; ${c.pauses?"paused for about a minute, then resumed":"not running, no pause needed"}). ${fmt(c.senders_left)} inboxes remain.</li>`).join("")||"<li>Not in any open campaign.</li>"}
    <li class="plan-go"><button class="danger" data-park="${esc(e.domain)}">Park this domain now…</button> <button data-approve="${esc(e.domain)}">Approve for tonight…</button> <span class="muted">Approving lets the desk park it and swap in a ready bench domain at night by itself.</span></li>
    <li class="plan-go"><button data-ordercheck="${esc(e.domain)}">Check the order with Hypertide (dry run)</button> <span class="muted">Nothing is bought or created.</span></li>
    <li>Replacement to order: 1 domain with ${e.replacement.inboxes} inboxes named ${esc(names(e))}, warm-up limit ${e.replacement.warmup_limit}, forwarding to ${esc(e.replacement.forwarding_domain)}, tagged <code>${esc(e.replacement.tag)}</code>. Ordering is off, so a person buys it.</li></ul></div>`).join("")+
    (p.warnings.length?`<ul class="small warn">${p.warnings.map(w=>`<li>${esc(w)}</li>`).join("")}</ul>`:"");
}

// ---- parking one domain: the person types its name, then it runs in the background ----
let parkTimer=null;
document.addEventListener("click",ev=>{
  const b=ev.target.closest("[data-park]");if(!b)return;
  const e=(planNow.entries||[]).find(x=>x.domain===b.dataset.park);if(!e)return;
  const names=e.leaves.map(c=>`<li><b>${esc(c.name||"campaign "+c.id)}</b> (${esc(c.status)}, ${c.inboxes} inboxes${c.pauses?"; paused for about a minute, then resumed":""})</li>`).join("");
  openDialog("Park "+e.domain,`<p>This changes Bison for real. ${e.inboxes} inboxes of <b>${esc(e.domain)}</b> come out of:</p><ul>${names}</ul>
    ${(planNow.warnings||[]).filter(w=>w.startsWith(e.domain+":")).map(w=>`<p class="warn small"><b>This will be refused:</b> ${esc(w)}</p>`).join("")}<p class="small">Warm-up stays on. Nothing is bought or cancelled. If a step fails the desk resumes the campaigns it paused and tells you what to finish.</p>
    <p><label>Type <b>${esc(e.domain)}</b> to confirm<br><input id="parkConfirm" autocomplete="off" spellcheck="false" style="width:100%"></label></p>
    <p><button class="danger" id="parkGo" disabled>Park now</button></p><div id="parkOut" class="small" role="status"></div>`);
  $("parkConfirm").oninput=()=>{$("parkGo").disabled=$("parkConfirm").value.trim().toLowerCase()!==e.domain};
  $("parkGo").onclick=async()=>{
    $("parkGo").disabled=true;$("parkConfirm").disabled=true;$("parkOut").textContent="Starting…";
    try{await api("/api/heal/park",{domain:e.domain,confirm:$("parkConfirm").value})}catch(x){$("parkOut").textContent="Not started. "+(x.message||"");return}
    pollPark();parkTimer=setInterval(pollPark,4000);
  };
});
async function pollPark(){
  let p;try{const r=await fetch("/api/heal/park");if(!r.ok)return;p=await r.json()}catch(e){return}
  const out=$("parkOut");if(!out)return;
  out.innerHTML=(p.running?"Running…":p.error?esc(p.error):"Finished. Reload the page to see it in the log.")+
    `<ul>${p.actions.map(a=>`<li>${esc(a.replace(/^\S+ /,""))}</li>`).join("")}</ul>`;
  if(!p.running&&parkTimer){clearInterval(parkTimer);parkTimer=null}
}

// ---- the replacement order check (Hypertide validates the request; nothing is bought) ----
document.addEventListener("click",async ev=>{
  const b=ev.target.closest("[data-ordercheck]");if(!b)return;
  b.disabled=true;
  try{await api("/api/heal/order-check",{domain:b.dataset.ordercheck})}catch(e){b.disabled=false;return}
  const t=setInterval(async()=>{
    const r=await fetch("/api/heal/order-check");if(!r.ok)return;const o=await r.json();
    if(o.running)return;clearInterval(t);b.disabled=false;
    openDialog("Replacement order check",`<p><b>${o.ok?"Hypertide accepted the order as valid.":"Not valid, or not sent."}</b> Nothing was bought or created.</p>
      <p class="small">${esc(o.domain?"Name tried: "+o.domain+". ":"")}${esc(o.message||"")}</p>
      <p class="small">Inboxes: the order would give ${o.inboxes_given}; ${o.inboxes_wanted} were parked.</p>
      ${(o.warnings||[]).map(w=>`<p class="warn small">${esc(w)}</p>`).join("")}`);
  },3000);
});

// ---- an approved park: a person approves one domain, the desk runs it at night by itself ----
let apprNow=null;
async function loadApproval(){
  let j;try{const r=await fetch("/api/heal/approval");if(!r.ok)return;j=await r.json()}catch(e){return}
  apprNow=j;const a=j.approval,el=$("healApproval");if(!a||a.status==="cancelled"){el.innerHTML="";return}
  const when=t=>new Date(t).toLocaleString([], {weekday:"short",hour:"numeric",minute:"2-digit",timeZone:j.timezone,timeZoneName:"short"});
  const bad=["stopped","failed","interrupted"].includes(a.status),wait=a.status==="pending"||a.status==="running";
  const head={pending:`Approved by ${esc(a.approved_by)}: the desk will park <b>${esc(a.domain)}</b> and swap in a ready bench domain at ${esc(when(a.run_at))}.`,
    running:`Running now: parking ${esc(a.domain)}.`,done:`Done. ${esc(a.result)}`,
    stopped:`Did not finish. ${esc(a.result)}`,failed:`Failed. ${esc(a.result)}`,interrupted:`Interrupted. ${esc(a.result)}`,
    expired:`Expired without running. ${esc(a.result)}`}[a.status]||esc(a.status);
  el.innerHTML=`<div class="approval ${bad?"bad":wait?"wait":""}">${head}${a.status==="pending"?` <button data-appr-cancel>Cancel</button>`:""}</div>`;
}
document.addEventListener("click",async ev=>{
  if(ev.target.closest("[data-appr-cancel]")){try{await api("/api/heal/approval",{action:"cancel"})}catch(e){}loadApproval();return}
  const b=ev.target.closest("[data-approve]");if(!b)return;
  const e=(planNow.entries||[]).find(x=>x.domain===b.dataset.approve);if(!e)return;
  await loadApproval();
  const j=apprNow||{},ready=j.bench_ready,names=e.leaves.map(c=>`<li><b>${esc(c.name||"campaign "+c.id)}</b> (${esc(c.status)}, ${c.inboxes} inboxes)</li>`).join("");
  const benchLine=ready==null?"The bench could not be read just now.":ready.length?`Ready on the bench now: <b>${ready.map(esc).join(", ")}</b>.`:"<b>No bench domain is ready right now.</b> The desk would do nothing.";
  openDialog("Approve "+e.domain+" for tonight",`<p>At <b>${esc(j.nightly_time||"23:45")} ${esc(j.timezone||"")}</b> the desk itself will:</p>
    <ol><li>Take the ${e.inboxes} inboxes of <b>${esc(e.domain)}</b> out of:<ul>${names}</ul></li><li>Put a ready bench domain into those campaigns.</li></ol>
    <p class="small">${benchLine} It checks again at that time and does nothing if the ranking, the campaigns or the bench have changed, or if there is no ready bench domain. It runs once. If the desk is down then, it still tries for up to ${j.catchup_hours||1} hour${(j.catchup_hours||1)===1?"":"s"}, then gives up. Nothing is bought. If it stops, the page and the daily check say so.</p>
    <p><label>Type <b>${esc(e.domain)}</b> to approve<br><input id="apprConfirm" autocomplete="off" spellcheck="false" style="width:100%"></label></p>
    <p><button id="apprGo" disabled>Approve for tonight</button></p><div id="apprOut" class="small" role="status"></div>`);
  $("apprConfirm").oninput=()=>{$("apprGo").disabled=$("apprConfirm").value.trim().toLowerCase()!==e.domain};
  $("apprGo").onclick=async()=>{
    $("apprGo").disabled=true;
    try{await api("/api/heal/approval",{domain:e.domain,confirm:$("apprConfirm").value})}catch(x){$("apprOut").textContent="Not approved. "+(x.message||"");return}
    $("apprOut").textContent="Approved. You can close this page: the desk runs it by itself.";loadApproval();
  };
});

// ---- the monthly rotation switch, and cancelling rested domains ----
let autoNow=null,autoTimer=null;
async function loadAuto(){
  let j;try{const r=await fetch("/api/heal/auto");if(!r.ok)return;j=await r.json()}catch(e){return}
  autoNow=j;
  const note=$("parkNote");if(note)note.textContent=j.on?"automatic":"automatic is off";
  const day=d=>new Date(d+"T12:00:00").toLocaleDateString([], {month:"short",day:"numeric"});
  const resting=j.resting.map(r=>`<div class="small">${esc(r.domain)}: ${r.over?"rest is over.":"resting until "+day(r.due)+"."}
    ${r.cancel==="failed"||r.cancel==="requested"?`<span class="warn">Cancel ${r.cancel==="failed"?"failed":"sent with no answer"}: ${esc(r.note||"check Hypertide")}</span>`:""}
    ${r.over&&r.cancel!=="requested"&&j.cancel_after_rest?`<button data-cancel="${esc(r.domain)}">Cancel to Backup Pool…</button>`:""}</div>`).join("");
  const run=j.cancel_run||{},said=run.running?`Cancelling ${esc(run.domain)}…`:esc(run.error||run.done||"");
  const last=j.last&&j.last.lines&&j.last.lines.length?`<div class="small muted">Last automatic run: ${esc(j.last.lines.join(" "))}</div>`:"";
  $("healAuto").innerHTML=`<div class="approval ${j.on?"":"wait"}"><div><b>Automatic monthly rotation: ${j.on?"On":"Off"}.</b>
    <span class="small">${j.on?`On day ${j.park_day} at ${esc(j.nightly_time)} ${esc(j.timezone)} the desk parks up to ${j.per_month} and swaps in bench domains by itself.`:"Nothing runs by itself."}</span>
    <button data-auto="${j.on?"off":"on"}">${j.on?"Turn off":"Turn on…"}</button></div>${j.alert?`<div class="small"><span class="warn">${esc(j.alert)}</span> <button data-resolve>Mark resolved</button></div>`:""}${resting}${said?`<div class="small">${said}</div>`:""}${last}</div>`;
  if(run.running&&!autoTimer)autoTimer=setInterval(loadAuto,4000);
  if(!run.running&&autoTimer){clearInterval(autoTimer);autoTimer=null}
}
function typedDialog(title,body,word,button,send){
  openDialog(title,`${body}<p><label>Type <b>${esc(word)}</b> to confirm<br><input id="typed" autocomplete="off" spellcheck="false" style="width:100%"></label></p><p><button id="typedGo" disabled>${esc(button)}</button></p>`);
  $("typed").oninput=()=>{$("typedGo").disabled=$("typed").value.trim().toLowerCase()!==word};
  $("typedGo").onclick=async()=>{$("typedGo").disabled=true;try{await send($("typed").value)}catch(e){return}dlg.close();loadAuto()};
}
document.addEventListener("click",async ev=>{
  if(ev.target.closest("[data-resolve]")){try{await api("/api/heal/resolve",{})}catch(e){}loadAuto();return}
  const sw=ev.target.closest("[data-auto]"),c=ev.target.closest("[data-cancel]"),j=autoNow;
  if(sw&&sw.dataset.auto==="off"){try{await api("/api/heal/auto",{on:false})}catch(e){}loadAuto();return}
  if(sw&&j)typedDialog("Turn on the monthly rotation",`<p>Every month on day <b>${j.park_day}</b> at <b>${esc(j.nightly_time)} ${esc(j.timezone)}</b> the desk will, by itself:</p>
    <ol><li>Park up to <b>${j.per_month}</b> of the weakest domains, taking their inboxes out of their campaigns.</li><li>Put a ready bench domain into those campaigns for each. With no ready bench domain it parks nothing and says one needs buying.</li>
    <li>After a domain's rest, cancel it into the Backup Pool. ${j.cancel_approved?"":"<b>The first cancel waits for your approval.</b>"}</li></ol>
    <p class="small">Nothing is bought. It stops at the first problem, shows it here and tells the daily check. You can turn it off at any time.</p>`,"on","Turn on",v=>api("/api/heal/auto",{on:true,confirm:v}));
  if(c)typedDialog("Cancel "+c.dataset.cancel,`<p>This cancels <b>${esc(c.dataset.cancel)}</b> at Hypertide for real and asks for it to go to the Backup Pool, where it keeps warming at no charge. Its mailbox billing stops.</p>
    <p class="small">The domain's registration still needs to stay renewed, or there is nothing to bring back.</p>`,c.dataset.cancel,"Cancel the domain",v=>api("/api/heal/cancel",{domain:c.dataset.cancel,confirm:v}));
});
