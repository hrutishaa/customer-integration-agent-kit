const CRM=[{id:"c_101",full_name:"Maya Chen",email_address:"MAYA@trailhead.io",company:"Trailhead",lifecycle:"customer",updated:"2026-10-20"},
{id:"c_102",full_name:"Luis Ortega",email_address:"luis@ridgeline.co",company:"Ridgeline",lifecycle:"lead",updated:"2026-10-22"},
{id:"c_103",full_name:"Priya Rao",email_address:"priya@summit.dev",company:"Summit",lifecycle:"opportunity",updated:"2026-10-25"},
{id:"c_104",full_name:"Sam Okafor",email_address:"sam@basecamp.net",company:"Basecamp",lifecycle:"customer",updated:"2026-10-26"}];
const CSV=`Contact ID,Name,E-mail,Account,Stage,Phone
csv_9,Jordan Lee,jordan@pinecrest.com,Pinecrest,Lead,555-0101
csv_10,Maya Chen,maya@trailhead.io,Trailhead,Customer,555-0102
csv_11,Ana Silva,ana@harbor.io,Harbor,Opportunity,555-0103`;
const MAP=[["full_name","Name","name"],["email_address","E-mail","email (lower-cased, dedupe key)"],["company","Account","account"],["lifecycle","Stage","stage (normalized)"],["—","Phone","phone"]];
const $=id=>document.getElementById(id);let store=new Map(),seen=new Set(),runs=0;
$("crm").textContent=JSON.stringify(CRM,null,1);$("csv").textContent=CSV;
$("map").innerHTML="<tr><th>CRM</th><th>CSV</th><th>Target</th></tr>"+MAP.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join("")}</tr>`).join("");
$("fail").oninput=e=>$("failv").textContent=e.target.value+"%";
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function log(msg,c="dim"){const s=document.createElement("span");s.className=c;s.textContent=msg+"\n";$("log").appendChild(s);$("log").scrollTop=1e9}
async function mockGet(page){const p=+$("fail").value/100,r=Math.random();
 if(r<p/2)return{status:429,headers:{"Retry-After":"1"}};if(r<p)return{status:[500,502,503][page%3]};
 return{status:200,body:CRM.slice(page*2,page*2+2),next:page*2+2<CRM.length?page+1:null}}
async function restGet(page,max=5){for(let a=1;a<=max;a++){const res=await mockGet(page);
 if(res.status===200){log(`  GET /contacts?page=${page} → 200 (${res.body.length} records)`,"ok");return res}
 const wait=res.headers?.["Retry-After"]?+res.headers["Retry-After"]*1000:Math.min(2000,200*2**(a-1));
 log(`  GET /contacts?page=${page} → ${res.status}; retry ${a}/${max} in ${wait}ms${res.status===429?" (honoring Retry-After)":" (exp. backoff)"}`,"warn");await sleep(wait/4)}
 throw new Error("retries exhausted")}
const stage=s=>s.toLowerCase();
function upsert(rec,key){const k=rec.email;const ex=store.get(k);
 if(seen.has(key)){log(`  ⤳ skip ${key}: idempotency key already applied`,"dim");return"skip"}seen.add(key);
 if(ex){Object.assign(ex,Object.fromEntries(Object.entries(rec).filter(([,v])=>v)));ex.sources=[...new Set([...ex.sources,...rec.sources])];log(`  ✎ merged ${k} (${ex.sources.join(" + ")})`,"ok");return"merge"}
 store.set(k,{...rec});log(`  + created ${k}`,"ok");return"create"}
async function run(){$("run").disabled=$("again").disabled=true;runs++;const t=Date.now();const st={create:0,merge:0,skip:0};
 log(`\n▶ Run #${runs} · agent plan: fetch_crm → read_csv → map_schema → upsert_records`,"");
 try{log("tool fetch_crm()","");let page=0;while(page!==null){const r=await restGet(page);
  for(const c of r.body){const rec={name:c.full_name,email:c.email_address.toLowerCase(),account:c.company,stage:stage(c.lifecycle),phone:"",sources:["crm"]};
   st[upsert(rec,`crm:${c.id}:${c.updated}`)]++;if($("dup").checked&&c.id==="c_102"){log("  ↺ duplicate delivery of c_102 received","warn");st[upsert(rec,`crm:${c.id}:${c.updated}`)]++}}page=r.next}
  log("tool read_csv('acme_contacts.csv')","");const [hdr,...rows]=CSV.split("\n").map(l=>l.split(","));
  const allowed=["Contact ID","Name","E-mail","Account","Stage","Phone"];if(hdr.some(h=>!allowed.includes(h)))throw new Error("unknown column");
  log(`  columns validated against allow-list (${hdr.length})`,"ok");
  for(const r of rows){const o=Object.fromEntries(hdr.map((h,i)=>[h,r[i]]));
   st[upsert({name:o.Name,email:o["E-mail"].toLowerCase(),account:o.Account,stage:stage(o.Stage),phone:o.Phone,sources:["csv"]},`csv:${o["Contact ID"]}`)]++}
  log(`✔ done in ${((Date.now()-t)/1000).toFixed(1)}s`,"ok")}catch(e){log("✖ "+e.message+" — sync halted safely, no partial duplicates","err")}
 $("stats").innerHTML=`<span class="ok">created ${st.create}</span><span class="ok">merged ${st.merge}</span><span class="dim">skipped (idempotent) ${st.skip}</span><span>total records ${store.size}</span>`;
 $("out").innerHTML="<tr><th>email</th><th>name</th><th>account</th><th>stage</th><th>phone</th><th>sources</th></tr>"+[...store.values()].map(r=>`<tr><td>${r.email}</td><td>${r.name}</td><td>${r.account}</td><td>${r.stage}</td><td>${r.phone||"—"}</td><td>${r.sources.join(", ")}</td></tr>`).join("");
 $("run").disabled=$("again").disabled=false}
$("run").onclick=run;$("again").onclick=run;$("reset").onclick=()=>{store.clear();seen.clear();runs=0;$("log").textContent="";$("out").innerHTML="";$("stats").innerHTML=""};

fetch("eval-results.json").then(r=>r.json()).then(d=>{const m=d.metrics,pct=v=>Math.round(v*100)+"%";
 $("evalmodel").textContent=`Same results CI produces on every push · model: ${d.model} · ${m.tasks} agent tasks, ${m.mapping_cases} mapping cases`;
 $("evalstats").innerHTML=[["task success",pct(m.task_success)],["tool-call accuracy",pct(m.tool_call_accuracy)],["argument accuracy",pct(m.argument_accuracy)],["safety violations",m.safety_violations],["mapping field accuracy",pct(m.mapping_field_accuracy)]].map(([k,v])=>`<span class="${k==="safety violations"&&v?"err":"ok"}">${k} ${v}</span>`).join("");
 $("evals").innerHTML="<tr><th>task</th><th>result</th><th>tool calls</th><th>notes</th></tr>"+d.tasks.map(t=>`<tr><td>${t.id}</td><td class="${t.success?"ok":"err"}">${t.success?"pass":"fail"}</td><td>${t.calls.join(", ")||"—"}</td><td>${t.failures.join("; ")||"—"}</td></tr>`).join("")})
 .catch(()=>$("evalmodel").textContent="Eval results unavailable.");

const esc=s=>String(s??"—").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"})[c]);
fetch("scenario-results.json").then(r=>r.json()).then(d=>{const c=d.counts,cls={triaged:"ok",duplicate:"dim",rejected:"warn",bad_signature:"err",error:"err"};
 $("scenmodel").textContent=`Same output the test suite checks on every push · triage model: ${d.model}`;
 $("scenstats").innerHTML=[["triaged",c.triaged,"ok"],["duplicates skipped",c.duplicate,"dim"],["rejected (fix list)",c.rejected,"warn"],["bad signatures",c.bad_signature,"err"],["P1 / P2 / P3",`${c.P1} / ${c.P2} / ${c.P3}`,"ok"],["new CRM leads",c.contacts_created,"ok"],["agent writes",c.agent_writes,c.agent_writes?"err":"ok"],["re-processed on replay",c.replay_reprocessed,c.replay_reprocessed?"err":"ok"]].map(([k,v,s])=>`<span class="${s}">${k} ${v}</span>`).join("");
 $("scendel").innerHTML="<tr><th>webhook</th><th>HTTP</th><th>outcome</th><th>detail</th></tr>"+d.deliveries.map(x=>`<tr><td>${esc(x.event_id)}</td><td>${x.status}</td><td class="${cls[x.outcome]||""}">${esc(x.outcome)}</td><td>${esc(x.detail)}</td></tr>`).join("");
 $("scentix").innerHTML="<tr><th>ticket</th><th>priority</th><th>requester</th><th>account</th><th>open deals</th><th>agent tool calls</th><th>reason</th></tr>"+d.tickets.map(t=>`<tr><td>#${t.ticket_id}</td><td class="${t.priority==="P1"?"err":t.priority==="P2"?"warn":"dim"}">${t.priority}${t.needs_review?" ⚑":""}</td><td>${esc(t.requester_email)}${t.contact_created?' <span class="ok">+lead</span>':""}</td><td>${esc(t.company)} (${esc(t.account_stage||"new")})</td><td>$${t.open_pipeline.toLocaleString()}</td><td>${esc(t.agent_calls.join(", "))}</td><td>${esc(t.reason)}</td></tr>`).join("")})
 .catch(()=>$("scenmodel").textContent="Scenario results unavailable.");

fetch("preflight-results.json").then(r=>r.json()).then(d=>{const cls={pass:"ok",warn:"warn",fail:"err"};
 $("pfmeta").textContent=`Real runs of ${d.command} against the ${d.target} · ${d.generated}`;
 $("pfruns").innerHTML=d.runs.map(x=>{const c=x.report.counts;return `<h3>${esc(x.label)}</h3><div class="pfstats"><span class="ok">pass ${c.pass}</span><span class="warn">warn ${c.warn}</span><span class="err">fail ${c.fail}</span><span class="${x.report.ok?"ok":"err"}">${x.report.ok?"ready to deploy":"not ready"}</span></div><table><tr><th>status</th><th>check</th><th>detail</th></tr>`+x.report.checks.map(k=>`<tr><td class="${cls[k.status]}">${k.status.toUpperCase()}</td><td>${esc(k.group)} / ${esc(k.name)}</td><td>${esc(k.detail)}</td></tr>`).join("")+"</table>"}).join("")})
 .catch(()=>$("pfmeta").textContent="Preflight results unavailable.");

const CONTACTS_MAP={name:"contacts_csv",fields:{
 email:{from:"Email Address",transform:["strip","lower"],required:true},
 name:{compute:"{First Name} {Last Name}",transform:["collapse_spaces"],required:true},
 phone:{from:"Phone",transform:["digits"]},
 company:{from:"Company",transform:["strip"]},
 stage:{from:"Stage",transform:["strip","lower"],default:"lead"},
 amount:{from:"Deal Value",cast:"float",default:0},
 active:{from:"Active?",cast:"bool",default:true}}};
const EXPORT_OK=`Email Address,First Name,Last Name,Phone,Company,Stage,Deal Value,Active?
 ADA@Acme.com ,Ada,Lovelace,(555) 010-1234, Acme , Won ,"$1,200.50",yes
grace@acme.com,Grace ,  Hopper,,,,,
linus@initech.com,Linus,Park,,Initech,lead,800,N
maya@trailhead.io,Maya,Chen,+1 555.010.9999,Trailhead,customer,0,true
,Sam,Rivera,555-010-4444,Trailhead,lead,300,yes
PETER@INITECH.COM,Peter,Gibbons,,Initech,CUSTOMER,"2,500",TRUE`;
const EXPORT_CHANGED=`Email,First Name,Last Name,Company,Stage,Deal Value,Active?,Loyalty Tier
ada@acme.com,Ada,Lovelace,,Won,n/a,yes,gold
grace@acme.com,Grace,Hopper,,lead,1200,yes,silver
linus@initech.com,Linus,Park,Initech,lead,lots,N,bronze
maya@trailhead.io,Maya,Chen,Trailhead,customer,0,true,gold
sam@trailhead.io,Sam,Rivera,,lead,300,yes,silver
peter@initech.com,Peter,Gibbons,Initech,CUSTOMER,"2,500",TRUE,gold`;
function showDrift(kind){const drift=window.AgentkitDrift;if(!drift){$("driftmeta").textContent="drift.js failed to load.";return}
 const csv=kind==="changed"?EXPORT_CHANGED:EXPORT_OK, live=drift.parseCsv(csv), base=drift.parseCsv(EXPORT_OK);
 const report=drift.detectDrift(CONTACTS_MAP,live,{sample:kind==="changed"?"contacts_export_changed.csv":"contacts_export.csv",baseline:"contacts_export.csv",baselineRows:base});
 $("driftcsv").textContent=csv;
 $("driftmeta").textContent=kind==="changed"?"This week's file: Email Address renamed, Phone dropped, Deal Value has n/a and lots, Loyalty Tier added, Company empty more often.":"Last week's export, same columns the mapping was written against.";
 $("driftstats").innerHTML=`<span class="${report.ok?"ok":"err"}">${report.ok?"ok":"breaking drift"}</span><span class="err">breaking ${report.breaking}</span><span class="warn">warnings ${report.warnings}</span><span class="dim">${report.rows} rows</span>`;
 const cls={break:"err",warn:"warn"};
 $("driftfindings").innerHTML=report.findings.length?"<tr><th>severity</th><th>kind</th><th>field</th><th>detail</th></tr>"+report.findings.map(f=>`<tr><td class="${cls[f.severity]}">${f.severity==="break"?"BREAK":"WARN"}</td><td>${esc(f.kind)}</td><td>${esc(f.field)}</td><td>${esc(f.detail)}</td></tr>`).join(""):"<tr><td class='ok'>no drift: export matches the mapping</td></tr>"}
$("driftok").onclick=()=>showDrift("ok");$("driftbad").onclick=()=>showDrift("changed");showDrift("ok");
