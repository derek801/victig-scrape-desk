// The Inbox Health page: the self-healing dashboard. Draws /api/heal/data (rebuilt nightly) with the ranking in
// heal_rank.js; uses $, esc, fmt, api, ago, dlg, hideable and hiddenLink from index.html.
let healData=null, healDraft=null, healAll=false;
const pct=v=>v==null?"–":(v*100).toFixed(2)+"%";
const md=d=>d?new Date(d.slice(0,10)+"T12:00:00").toLocaleDateString([],{month:"short",day:"numeric"}):"–";
const addDays=(d,n)=>{const x=new Date(d.slice(0,10)+"T12:00:00Z");x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10)};
const nth=n=>n+(["th","st","nd","rd"][n%100>10&&n%100<14?0:n%10]||"th");

async function loadHeal(){
  try{healData=await api("/api/heal/data")}catch(e){$("healUpdated").textContent="Could not load. Trying again shortly.";return}
  renderHeal();
}
const healRules=()=>healData.rules.effective;
const parkedInboxes=()=>(healData.rotations||[]).filter(r=>r.status==="parked"||r.status==="rested").reduce((a,r)=>a+(r.inboxes||0),0);
function healRanked(cfg){const ranked=healRank.score(healData.rows||[],cfg,healData.date||healData.today);return {ranked,...healRank.pick(ranked,cfg,parkedInboxes())}}

function renderHeal(){
  const d=healData;
  $("healUpdated").textContent=d.date?`Updated ${ago(d.updated_at)}. Reply rates use ${d.basis}.`:"The first numbers are still being read from Bison. This takes a few minutes after an update.";
  const errs=(d.errors||[]).map(e=>["amber",e,null,"margin-bottom:0"]);
  const nc=Object.entries(d.not_connected||{});
  if(nc.length)errs.push(["amber",`Clean up: ${nc.map(([k,n])=>`${k} has ${n} disconnected inbox${n>1?"es":""} in active campaigns`).join("; ")}.`]);
  const hb=hideable(errs);$("healNotes").innerHTML=hb.html+hiddenLink(hb.hidden);
  for(const id of ["healWorkspace","healTrendCard","healDomainsCard","healLogCard","healRulesCard"])$(id).hidden=!d.date;
  if(!d.date)return;
  const run=healRanked(healRules());
  drawWorkspace(run);drawTrend();drawDomains(run);drawLog();if(!healDraft)drawRules();
}

function drawWorkspace(run){
  const h=healData.history||[],last=h[h.length-1],before=h[h.length-21],cfg=healRules();
  const change=last&&before?(last.rate-before.rate)*100:null;
  const rotating=(healData.rotations||[]).filter(r=>r.status==="parked").length;
  const cell=(v,l,s)=>`<div class="fig"><div class="v">${v}</div><div class="l">${l}</div><div class="s">${s}</div></div>`;
  $("healWorkspace").innerHTML=`<h2>VICTIG</h2><div class="figs">
    ${cell(last?pct(last.rate):"–","Reply rate, last 7 days",change==null?"Not enough history to compare yet":`${change>=0?"Up":"Down"} ${Math.abs(change).toFixed(2)} points on 4 weeks ago`)}
    ${cell(rotating,"Domains parked right now",`${run.ranked.length} sending, ${run.ranked.filter(r=>r.z!==null).length} scored`)}
    ${cell("Off","Next park",`Parking is not switched on yet. Planned for the ${nth(cfg.park_day)}.`)}</div>`;
}

function events(){
  const out=[],cfg=healRules(),today=healData.date;
  for(const r of healData.rotations||[]){
    const p=r.replacement||{},c=r.cancel||{},add=(date,label)=>date&&out.push({date:date.slice(0,10),label,domain:r.domain,future:date.slice(0,10)>today});
    add(r.parked_at,"pulled out");add(p.ordered_at,"replacement ordered");add(p.arrived,"replacement in Bison, warming");
    add(p.swapped_at||p.swap_due,p.swapped_at?"replacement swapped in":"replacement due to swap in");
    add(c.at,"cancelled");if(r.status==="parked"&&r.parked_at)add(addDays(r.parked_at,cfg.rest_days),"rest ends");
  }
  return out;
}

function drawTrend(){
  const h=healData.history||[],box=$("healTrend");
  if(h.length<2){box.innerHTML=`<p class="muted">No daily numbers from Bison yet.</p>`;return}
  const W=Math.max(300,box.clientWidth||900),H=240,pl=44,pr=14,pt=22,pb=28;
  const ev=events(),days=h.map(p=>p.date);
  ev.filter(e=>e.future).forEach(e=>{if(!days.includes(e.date))days.push(e.date)});days.sort();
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
  $("healTrendNote").textContent=ev.length?"Dashed lines are rotation steps; the shaded part is scheduled.":"No rotations yet, so there are no event lines.";
}

function spark(values,kind){
  const v=values.filter(x=>x!=null);if(v.length<2)return `<span class="muted">–</span>`;
  const W=70,H=22;
  if(kind==="bars"){const max=Math.max(1,...values.map(x=>x||0)),bw=W/values.length;
    return `<svg width="${W}" height="${H}" aria-hidden="true">${values.map((n,i)=>`<rect x="${i*bw+0.5}" y="${H-Math.max(1,(n||0)/max*H)}" width="${bw-1.5}" height="${Math.max(1,(n||0)/max*H)}" class="sbar"/>`).join("")}</svg>`}
  const lo=Math.min(0,...v),hi=Math.max(0,...v),r=hi-lo||1,y=n=>2+(hi-n)/r*(H-4);
  const pts=values.map((n,i)=>n==null?null:[i/(values.length-1)*W,y(n),n]).filter(Boolean);
  return `<svg width="${W}" height="${H}" aria-hidden="true"><line x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}" class="zero"/>${pts.slice(1).map((p,i)=>`<line x1="${pts[i][0]}" y1="${pts[i][1]}" x2="${p[0]}" y2="${p[1]}" class="${p[2]<0?"below":"above"}"/>`).join("")}</svg>`;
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
  if(rot){const left=Math.max(0,Math.round((Date.parse(addDays(rot.parked_at,healRules().rest_days))-Date.parse(healData.date))/864e5));return `<span class="pill new">Parked, ${left} days of rest left</span>`}
  const repl=(healData.rotations||[]).find(x=>(x.replacement||{}).domain===r.domain&&x.replacement.status==="warming");
  if(repl){const day=Math.round((Date.parse(healData.date)-Date.parse(repl.replacement.arrived))/864e5);return `<span class="pill new">Replacement, day ${day} of ${healRules().warm_days}</span>`}
  if(run.picked.some(p=>p.domain===r.domain))return `<span class="pill critical">Would park next</span>`;
  if(r.z!==null&&i<5)return `<span class="pill warn">Hot seat</span>`;
  if(r.excluded)return `<span class="why">Not scored: ${esc(r.excluded)}</span>`;
  return "";
}

function drawDomains(run){
  const hist=scoreHistory(healRules());
  const rows=run.ranked.map((r,i)=>`<tr>
    <td class="c-n muted">${r.z===null?"":i+1}</td>
    <td class="c-dom"><button class="link" data-domain="${esc(r.domain)}" title="${esc(r.domain)}">${esc(r.domain)}</button></td>
    <td class="num">${pct(r.reply_rate)}</td>
    <td class="num c-grp">${r.peer_rate==null?"–":pct(r.peer_rate)}${r.peer_rate==null?"":`<span class="muted"> (${r.peers})</span>`}</td>
    <td class="num">${r.z===null?"–":`<button class="link score ${r.z<0?"att":""}" data-score="${esc(r.domain)}" aria-label="Why ${esc(r.domain)} scores ${r.z.toFixed(2)}">${r.z.toFixed(2)}</button>`}</td>
    <td class="c-spark">${spark(hist[r.domain]||[])}</td>
    <td class="c-spark">${spark((r.d10||[[]])[0],"bars")}</td>
    <td class="num c-warm">${r.warm10==null?"–":r.warm10}</td>
    <td class="num c-sends">${fmt(r.sent)}</td>
    <td class="num c-inb">${fmt(r.inboxes)}</td>
    <td class="c-status">${statusOf(r,i,run)}</td></tr>`);
  if(healAll)(healData.others||[]).forEach(o=>rows.push(`<tr class="off"><td class="c-n"></td><td class="c-dom"><button class="link" data-domain="${esc(o.domain)}" title="${esc(o.domain)}">${esc(o.domain)}</button></td>
    <td class="num">–</td><td class="num c-grp">–</td><td class="num">–</td><td class="c-spark"></td><td class="c-spark"></td><td class="num c-warm">–</td><td class="num c-sends">${fmt(o.sent)}</td><td class="num c-inb">${fmt(o.inboxes)}</td><td class="c-status"><span class="why">Not sending: ${esc(o.why)}</span></td></tr>`));
  $("healTable").innerHTML=`<thead><tr><th class="c-n">#</th><th class="c-dom">Domain</th><th class="num">Reply rate</th><th class="num c-grp" title="Reply rate of the domains on mostly the same campaigns (how many)">Group rate</th><th class="num" title="How far below (or above) its group, allowing for chance">Score</th><th class="c-spark">Score, 10 days</th><th class="c-spark">Sends, 10 days</th><th class="num c-warm" title="Warm-up score over the last 10 days">Warm-up</th><th class="num c-sends">Sends</th><th class="num c-inb">Inboxes</th><th class="c-status">Status</th></tr></thead><tbody>${rows.join("")||`<tr><td colspan="11" class="muted">No sending domains.</td></tr>`}</tbody>`;
  $("healShowAll").textContent=healAll?"Hide domains not sending":`Include domains not sending (${(healData.others||[]).length})`;
  $("healShowAll").setAttribute("aria-pressed",healAll);
}

function drawLog(){
  const list=healData.rotations||[],cfg=healRules();
  $("healLog").innerHTML=list.length?`<thead><tr><th>Parked domain</th><th>Parked</th><th class="num c-mid">Its rate / group</th><th class="num c-mid">Inboxes</th><th>Rest ends</th><th>Replacement</th></tr></thead><tbody>${list.slice().reverse().map(r=>{const p=r.replacement||{};
    return `<tr><td><button class="link" data-domain="${esc(r.domain)}">${esc(r.domain)}</button></td><td>${md(r.parked_at)}</td><td class="num c-mid">${pct(r.reply_rate)} / ${pct(r.peer_reply_rate)}</td><td class="num c-mid">${fmt(r.inboxes)}</td><td>${r.parked_at?md(addDays(r.parked_at,cfg.rest_days)):"–"}</td><td>${p.domain?esc(p.domain)+", ":""}${esc(String(p.status||"none").replace(/_/g," "))}</td></tr>`}).join("")}</tbody>`
    :`<tbody><tr><td class="muted">Nothing has been parked by this system yet.</td></tr></tbody>`;
}

const RULES=[
  ["domains_per_cycle","Park {} domains each month.","0 pauses parking."],
  ["park_day","Park on day {} of the month.","Used once parking is switched on."],
  ["compare","Compare each domain with {}.","Reply rate follows the list a domain mails more than its reputation."],
  ["peer_overlap","Domains are alike when they share at least {} of their active campaigns.","1 means exactly the same campaigns."],
  ["min_peers","Only score a domain with at least {} others to compare with.","Fewer makes the comparison noise."],
  ["min_sends","Skip domains with fewer than {} sends.","Too few sends to judge."],
  ["min_domain_age_days","Skip domains younger than {} days.","New domains are still settling."],
  ["min_days_sending","Skip domains sending campaigns for under {} days.","Replies arrive days after a send."],
  ["min_expected_replies","Skip domains expected to get fewer than {} replies.","A few replies either way would swing the score."],
  ["max_park_share","Never have more than {} of inboxes parked.","As a share: 0.15 is 15%."],
  ["warm_days","Warm a replacement for {} days before it sends.","Used once replacements are switched on."],
  ["rest_days","Rest a parked domain for {} days.","Used once parking is switched on."],
  ["cancel_after_rest","After the rest, {}.","The Backup Pool keeps warming it at no charge. Used once cancelling is switched on."],
];
const CHOICES={compare:[["peers","domains on mostly the same campaigns"],["client","every other domain"]],cancel_after_rest:[["true","cancel it and move it to the Backup Pool"],["false","leave it on the paid plan"]]};

function drawRules(){
  const v=healDraft||healRules(),lim=healData.rules.limits;
  $("healRules").innerHTML=RULES.map(([k,sentence,why])=>{
    const [a,b]=sentence.split("{}"),label=esc((a+"…"+b).trim());
    const field=CHOICES[k]?`<select data-rule="${k}" aria-label="${label}">${CHOICES[k].map(([o,t])=>`<option value="${o}" ${String(v[k])===o?"selected":""}>${t}</option>`).join("")}</select>`
      :`<input type="number" data-rule="${k}" aria-label="${label}" value="${v[k]}" min="${lim[k][0]}" max="${lim[k][1]}" step="${Number.isInteger(lim[k][1])&&lim[k][1]>1?1:0.01}">`;
    return `<div class="rule"><div>${esc(a)}${field}${esc(b)}</div><div class="s">${esc(why)}${CHOICES[k]?"":` Allowed: ${lim[k][0]} to ${lim[k][1]}.`}</div></div>`}).join("");
  drawPreview();
}
function drawPreview(){
  const cfg=healDraft||healRules(),run=healRanked(cfg);
  $("healPreview").innerHTML=`<h3>With these rules, next park</h3>${run.picked.length?`<ol>${run.picked.map(r=>`<li><button class="link" data-score="${esc(r.domain)}">${esc(r.domain)}</button><div class="s">${pct(r.reply_rate)} against ${pct(r.peer_rate)}, score ${r.z.toFixed(2)}, ${r.inboxes} inboxes</div></li>`).join("")}</ol>`:`<p class="muted">Nothing would be parked.</p>`}
    ${run.skipped.length?`<p class="s">Skipped to stay under the parked share: ${esc(run.skipped.join(", "))}.</p>`:""}
    <p class="s">${run.ranked.filter(r=>r.z!==null).length} of ${run.ranked.length} sending domains are scored.</p>`;
  $("healSave").disabled=$("healDiscard").disabled=!healDraft;
}
function ruleChanged(el){
  const k=el.dataset.rule,lim=healData.rules.limits[k];
  let v=el.value;
  if(k==="cancel_after_rest")v=v==="true";
  else if(k!=="compare"){v=parseFloat(v);if(Number.isNaN(v))return;v=Math.min(lim[1],Math.max(lim[0],v));if(Number.isInteger(lim[1])&&lim[1]>1)v=Math.round(v)}
  healDraft={...(healDraft||healRules()),[k]:v};
  $("healRulesNote").textContent="Not saved yet.";
  drawPreview();
}
async function saveRules(){
  $("healSave").disabled=true;
  try{healData.rules.effective=await api("/api/heal/rules",healDraft);healDraft=null;renderHeal();$("healRulesNote").textContent="Saved."}
  catch(e){$("healRulesNote").textContent="Not saved. Try again.";$("healSave").disabled=false}
}
function discardRules(){healDraft=null;drawRules();$("healRulesNote").textContent=""}

function openDialog(title,html){$("dlgTitle").textContent=title;$("dlgBody").innerHTML=html;if(!dlg.open)dlg.showModal()}

function showScore(domain){
  const r=healRanked(healDraft||healRules()).ranked.find(x=>x.domain===domain);if(!r||r.z===null)return;
  const row=(a,b)=>`<tr><td>${a}</td><td class="num">${b}</td></tr>`;
  openDialog("Why this score: "+domain,`<table class="math"><tbody>
    ${row("Its sends",fmt(r.sent))}
    ${row(`Group rate: ${fmt(r.peer_replies)} replies ÷ ${fmt(r.peer_sends)} sends across ${r.peers} domains`,pct(r.peer_rate))}
    ${row(`Replies expected: ${fmt(r.sent)} × ${pct(r.peer_rate)}`,r.exp.toFixed(1))}
    ${row("Replies it actually got",fmt(r.rep))}
    ${row("Normal swing from chance (standard deviation)",r.sd.toFixed(2))}
    ${row(`Score: (${fmt(r.rep)} − ${r.exp.toFixed(1)}) ÷ ${r.sd.toFixed(2)}`,`<b>${r.z.toFixed(2)}</b>`)}
    </tbody></table><p class="muted small">Below zero means fewer replies than its group. Under −2 is hard to put down to chance. The lowest scores are parked first. Counts: ${esc(healData.basis)}.</p>`);
}

function weeklyChart(t){
  const n=t.sent.length,W=Math.max(300,Math.min(840,$("dlgBody").clientWidth-4)),H=170,pl=40,pr=40,pt=10,pb=22,bw=(W-pl-pr)/n;
  const max=Math.max(1,...t.sent),rates=t.sent.map((s,i)=>s>=50?t.rep[i]/s*100:null),rmax=Math.max(1,Math.ceil(Math.max(0,...rates.map(x=>x||0))));
  const week=i=>addDays(t.w0,i*7),y=v=>H-pb-v/max*(H-pb-pt),ry=v=>H-pb-v/rmax*(H-pb-pt),firstSend=t.totals.first_send;
  const rot=(healData.rotations||[]).find(x=>x.domain===curDomain&&x.parked_at);
  let s=`<svg width="${W}" height="${H}" role="img" aria-label="weekly sends and reply rate">`;
  for(let i=0;i<n;i++){const w=week(i),warm=!firstSend||addDays(w,6)<firstSend,rest=rot&&w>=rot.parked_at.slice(0,10)&&w<addDays(rot.parked_at,healRules().rest_days);
    if(warm||rest)s+=`<rect x="${pl+i*bw}" y="${pt}" width="${bw}" height="${H-pb-pt}" class="${rest?"rest":"warm"}"/>`;
    if(t.sent[i])s+=`<rect x="${pl+i*bw+1}" y="${y(t.sent[i])}" width="${Math.max(1,bw-2)}" height="${H-pb-y(t.sent[i])}" class="sbar"><title>Week of ${md(w)}: ${fmt(t.sent[i])} sends, ${fmt(t.rep[i])} replies, ${fmt(t.int[i])} interested, ${fmt(t.bnc[i])} bounced</title></rect>`}
  const pts=rates.map((r,i)=>r==null?null:`${(pl+i*bw+bw/2).toFixed(1)},${ry(r).toFixed(1)}`).filter(Boolean);
  s+=`<polyline class="line" points="${pts.join(" ")}"/><text x="${pl-6}" y="${pt+8}" text-anchor="end">${fmt(max)}</text><text x="${pl-6}" y="${H-pb}" text-anchor="end">0</text><text x="${W-pr+6}" y="${pt+8}">${rmax}%</text><text x="${W-pr+6}" y="${H-pb}">0%</text><text x="${pl}" y="${H-6}">${md(week(0))}</text><text x="${W-pr}" y="${H-6}" text-anchor="end">${md(week(n-1))}</text></svg>`;
  return s;
}
function warmChart(t){
  const n=t.wscore.length,have=t.wscore.filter(x=>x!=null);if(!have.length)return `<p class="muted small">No warm-up history yet.</p>`;
  const W=Math.max(300,Math.min(840,$("dlgBody").clientWidth-4)),H=90,pl=40,pr=40,pt=8,pb=8,lo=Math.min(80,Math.floor(Math.min(...have))),bw=(W-pl-pr)/n;
  const y=v=>H-pb-(v-lo)/(100-lo)*(H-pb-pt);
  return `<svg width="${W}" height="${H}" role="img" aria-label="weekly warm-up score"><line x1="${pl}" x2="${W-pr}" y1="${y(90)}" y2="${y(90)}" class="zero"/><text x="${pl-6}" y="${y(90)+4}" text-anchor="end">90</text>${t.wscore.map((v,i)=>v==null?"":`<circle cx="${pl+i*bw+bw/2}" cy="${y(v)}" r="3" class="${v<90?"lowpt":"okpt"}"><title>Week of ${md(addDays(t.w0,i*7))}: ${v} from ${fmt(t.wsent[i])} warm-up emails</title></circle>`).join("")}</svg>`;
}
let curDomain=null;
async function showDomain(domain){
  curDomain=domain;
  openDialog(domain,`<p class="muted">Loading…</p>`);
  let t;
  try{const r=await fetch("/api/heal/domain/"+encodeURIComponent(domain));if(!r.ok)throw 0;t=await r.json()}catch(e){if(curDomain===domain)$("dlgBody").innerHTML=`<p class="muted">No history for this domain yet. It appears after the next nightly read.</p>`;return}
  if(curDomain!==domain)return;
  const a=t.totals,rot=(healData.rotations||[]).find(x=>x.domain===domain&&x.parked_at),cfg=healRules();
  const steps=[["Bought",a.bought],["Inboxes made, warm-up starts",a.created],["First campaign email",a.first_send],["Parked",rot&&rot.parked_at],["Rest ends",rot&&addDays(rot.parked_at,cfg.rest_days)],["Replaced",rot&&(rot.replacement||{}).swapped_at]];
  $("dlgBody").innerHTML=`<ol class="life">${steps.map(([l,d])=>`<li class="${d?"done":""}"><b>${d?md(d):"Not yet"}</b><span>${l}</span></li>`).join("")}</ol>
    <p class="small">Lifetime: ${fmt(a.sent)} sends, ${fmt(a.replies)} replies (${pct(a.sent?a.replies/a.sent:null)}), ${fmt(a.interested)} interested, ${fmt(a.bounced)} bounced. ${a.connected} of ${a.inboxes} inboxes connected.</p>
    ${t.sent&&t.sent.length?`<h3 class="sub3">Weekly sends (bars) and reply rate (line)</h3>${weeklyChart(t)}<p class="muted small">Shaded weeks are warm-up before the first campaign email, or rest.</p>
    <h3 class="sub3">Weekly warm-up score</h3>${warmChart(t)}<p class="muted small">Under 90 is worth a look.</p>`:`<p class="muted small">Weekly history is only kept for domains that are sending or parked.</p>`}`;
}

document.addEventListener("click",e=>{
  const s=e.target.closest&&e.target.closest("[data-score]");if(s){showScore(s.dataset.score);return}
  const d=e.target.closest&&e.target.closest("[data-domain]");if(d)showDomain(d.dataset.domain);
});
document.addEventListener("change",e=>{if(e.target.dataset&&e.target.dataset.rule){ruleChanged(e.target);e.target.value=String(healDraft[e.target.dataset.rule])}});
addEventListener("resize",()=>{clearTimeout(window._hr);window._hr=setTimeout(()=>{if(healData&&healData.date&&!$("inboxMain").hidden)drawTrend()},200)});
