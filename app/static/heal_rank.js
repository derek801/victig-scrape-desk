// The ranking, in the browser: a line-for-line copy of app/heal/rank.py (score and pick), so changing a rule on the
// page shows who would be parked. scripts/heal_test.py checks the two agree.
(function(root){
  const days=(a,b)=>Math.round((Date.parse(a.slice(0,10))-Date.parse(b.slice(0,10)))/864e5);
  const overlap=(a,b)=>{const A=new Set(a),B=new Set(b);let both=0;A.forEach(x=>{if(B.has(x))both++});return both/(A.size+B.size-both)};
  function score(input,cfg,today){
    const rows=input.filter(r=>r.inboxes).map(r=>({...r,excluded:null,reply_rate:r.sent?r.rep/r.sent:0,peers:0,peer_rate:null,peer_sends:0,peer_replies:0,exp:null,sd:null,z:null}));
    const cand=[];
    for(const r of rows){
      if(r.held)r.excluded=r.held;
      else if(!r.created||days(today,r.created)<cfg.min_domain_age_days)r.excluded=`younger than ${cfg.min_domain_age_days} days`;
      else if(r.sent<cfg.min_sends)r.excluded=`fewer than ${cfg.min_sends} sends in the window`;
      else if(cfg.min_days_sending){
        if(!r.first_send)r.excluded="no campaign email on record";
        else if(days(today,r.first_send)<cfg.min_days_sending)r.excluded=`sending campaigns for under ${cfg.min_days_sending} days`;
      }
      if(!r.excluded)cand.push(r);
    }
    for(const r of cand){
      const peers=cand.filter(p=>p!==r&&(cfg.compare==="client"||(p.camps.length&&overlap(r.camps,p.camps)>=cfg.peer_overlap)));
      r.peers=peers.length;
      const sends=peers.reduce((a,x)=>a+x.sent,0),replies=peers.reduce((a,x)=>a+x.rep,0);
      if(peers.length<cfg.min_peers||!replies||!sends){
        r.excluded=peers.length<cfg.min_peers?`fewer than ${cfg.min_peers} comparable domains`:"its comparable domains have no replies";continue}
      const p=replies/sends,exp=r.sent*p;
      Object.assign(r,{peer_rate:p,exp,peer_sends:sends,peer_replies:replies});
      if(exp<cfg.min_expected_replies||p>=1){r.excluded=`only ${exp.toFixed(1)} replies expected (needs ${cfg.min_expected_replies})`;continue}
      r.sd=Math.sqrt(exp*(1-p));
      r.z=(r.rep-exp)/r.sd;
    }
    const k=r=>r.z===null?1:0;
    return rows.sort((a,b)=>k(a)-k(b)||(a.z||0)-(b.z||0)||(a.domain<b.domain?-1:a.domain>b.domain?1:0));
  }
  function pick(ranked,cfg,parked=0){
    const total=ranked.reduce((a,r)=>a+r.inboxes,0)+parked,picked=[],skipped=[];let taken=parked;
    for(const r of ranked){
      if(r.z===null||picked.length>=cfg.domains_per_cycle)continue;
      if(total&&(taken+r.inboxes)/total>cfg.max_park_share){skipped.push(r.domain);continue}
      picked.push(r);taken+=r.inboxes;
    }
    return {picked,skipped};
  }
  const api={score,pick};
  if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.healRank=api;
})(this);
