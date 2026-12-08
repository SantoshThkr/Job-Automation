"use client";

import { ManualHandoff } from "@/components/ManualHandoff";
import { FormEvent, useEffect, useState } from "react";
import { api, DIAGNOSTIC_UI_REVISION } from "@/lib/api";
import { useAction, usePoll } from "@/lib/hooks";
import { safeHref } from "@/lib/format";

const PORTALS = ["naukri", "linkedin", "instahyre"];
const BUCKETS = ["0-24h", "24-72h", "72-168h"];
const ACTIVE = ["RUNNING", "WAITING_FOR_SOURCE", "PAUSED", "RESOURCE_PAUSED"];
const METRICS: [string,string][] = [
  ["raw_sightings","Raw sightings"],["unique_listings","Unique listings"],["repeated_listings","Repeated listings"],
  ["fresh_jobs","Fresh dated listings"],["old_jobs","Old listings"],["date_uncertain","Date uncertain"],
  ["jd_success","JD text received"],["jd_failure","JD missing"],["relevant_jobs","Relevant / eligible"],
  ["eligibility_passed","Eligibility passed"],["title_skips","Title skips"],["matching_skips","Matching skips"],
  ["manual_reviews","Manual reviews"],["resume_ready","Resume ready"],["screening_ready","Screening ready"],
  ["permission_holds","Permission / authorization holds"],["preparation_attempts","Offline preparation attempts"],
  ["preparation_completed","Live preparation completed"],["submission_attempts","Actual submission attempts"],
  ["confirmed_applications","Confirmed applications"],["errors","Errors"],["timeouts","Timeouts"],
];

export default function DiagnosticsPage() {
  const state = usePoll(api.diagnosticState, 1000);
  const runtime = usePoll(api.diagnosticRuntime, 0);
  const historical = usePoll(api.diagnosticRun131, 0);
  const { busy, error, run } = useAction();
  const [detail, setDetail] = useState<Record<string, any> | null>(null);
  const [now, setNow] = useState(Date.now());
  const [baseline,setBaseline]=useState("diag-20261207T191235Z-38ccde21");
  const [scope, setScope] = useState("manual_fresh");
  const d = state.data?.run;
  const jobs = state.data?.jobs ?? [];
  const events = state.data?.events ?? [];
  const counts = scope === "all" ? d?.counters : d?.counters_by_source?.[scope];
  const progress = Object.values(d?.coverage ?? {}).reduce((n: number, cells: any) => n + Object.values(cells).reduce((a: number, v: any) => a + Number(v), 0), 0);
  const active = !!d && ACTIVE.includes(d.status);
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);
  const control = async (action: "start" | "pause" | "resume" | "stop") => {
    const result = await run(() => api.diagnosticControl(action));
    if (result) { setDetail(null); state.refresh(); }
  };
  const inspect = async (id: string) => { const x = await run(() => api.diagnosticDetail(id)); if (x) setDetail(x); };
  const elapsed = d ? Math.max(0, Math.floor(((d.ended_at ? new Date(d.ended_at).getTime() : now) - new Date(d.started_at).getTime()) / 1000)) : 0;
  return <>
    <div className="page-head"><div><h1>Live diagnostic</h1><p className="sub">Actual backend events · private evidence · fresh target 135</p></div></div>
    <div className="alert info"><strong>Manual fresh listings / JDs</strong><p>This monitor evaluates evidence you supply. It does not open portals or authorize submissions. Historical cases and localhost checks never count toward fresh coverage. Instahyre date windows are local recency checks; no supported portal-side date parameter is claimed.</p></div>
    <div className="card">
      <div className="row">
        <button className="btn ok" disabled={busy || active} onClick={() => control("start")}>Start Diagnostic</button>
        <button className="btn" disabled={busy || !d || !["RUNNING","WAITING_FOR_SOURCE"].includes(d.status)} onClick={() => control("pause")}>Pause</button>
        <button className="btn" disabled={busy || !d || !["PAUSED","RESOURCE_PAUSED"].includes(d.status)} onClick={() => control("resume")}>Resume</button>
        <button className="btn danger" disabled={busy || !active} onClick={() => control("stop")}>Stop</button>
        {d && <a className="btn" href="/api/diagnostics/export">Export Results</a>}
      </div>
      <div className="row" style={{marginTop:12}}><label>Saved regression baseline <input aria-label="Regression baseline" value={baseline} onChange={e=>setBaseline(e.target.value)}/></label><button className="btn" disabled={busy || active} onClick={async()=>{const x=await run(()=>api.diagnosticRegression(baseline));if(x){setScope("historical");state.refresh();}}}>Replay retained cases · before / after</button></div>
      {(error || state.error || runtime.error) && <p className="lvl-error" role="alert">{error || state.error || runtime.error}</p>}
      {d ? <>
        <p><strong>{d.status}</strong> · <code>{d.id}</code> · elapsed {Math.floor(elapsed/60)}m {elapsed%60}s · pending {d.pending}</p>
        <p><strong>{progress} / 135 fresh jobs evaluated</strong> · {d.counters.evaluated_historical} historical · {d.counters.evaluated_fixture} localhost fixtures</p>
        <progress max={135} value={progress} style={{width:"100%"}} aria-label="Fresh diagnostic coverage" />
        {d.blocker && <p className="alert warn small">{d.blocker}</p>}
        <div className="grid grid-2 small">
          <div>Website: <strong>{d.current.portal ?? "Not reached"}</strong><br/>Query: {d.current.query || "Not observed / not supplied"}<br/>Location filter: {d.current.location || "Not supplied"}<br/>Date filter: {d.current.date_filter ? `${d.current.date_filter} day(s), manually reported` : "Not observed"}<br/>Page: {d.current.page ?? "Not observed"}</div>
          <div>Job: {d.current.title || "Waiting"} {d.current.company ? `· ${d.current.company}` : ""}<br/>Stage: <strong>{d.current.stage}</strong><br/>Resource guard: <strong>{d.resources?.guard ?? "Measuring"}</strong> {d.resources?.reason}<br/>Disk: {d.resources?.disk_free_gb?.toFixed(2) ?? "—"} GiB · swap {d.resources?.swap_used_mb?.toFixed(0) ?? "—"} MiB</div>
        </div>
        <table style={{marginTop:12}}><thead><tr><th>Portal</th>{BUCKETS.map(b=><th key={b}>{b}</th>)}</tr></thead><tbody>{PORTALS.map(p=><tr key={p}><td>{p}</td>{BUCKETS.map(b=><td key={b}>{d.coverage[p][b]} / 15</td>)}</tr>)}</tbody></table>
      </> : <p>Start a diagnostic to acquire the single-worker safety lock and begin collecting actual events.</p>}
    </div>
    <div className="card small"><h2>Runtime and Run #131</h2>
      {runtime.data && <p>Git <code>{runtime.data.git_commit?.slice(0,12)}</code> · API PID {runtime.data.backend_pid} · matcher <code>{runtime.data.matching_rule_revision}</code> · frontend <code>{DIAGNOSTIC_UI_REVISION}</code><br/>Permitted origins: {runtime.data.permissions.permitted_origins.length} · submission authorization: {runtime.data.permissions.submission_authorized ? "granted; origin checks still required" : "not granted"}</p>}
      {historical.data?.available && <p>Run #131: {historical.data.eligible_count} eligible jobs · {historical.data.permission_held} permission-held · {historical.data.attempt_events} attempt events. Historical evidence is separate from this fresh matrix.</p>}
      <details><summary>Verified runtime, revisions, resumes and retained run evidence</summary><pre style={{whiteSpace:"pre-wrap",maxHeight:360,overflow:"auto"}}>{JSON.stringify({runtime:runtime.data,run131:historical.data},null,2)}</pre></details>
      <button className="btn small" disabled={!active || busy} onClick={async()=>{await run(()=>api.diagnosticHistorical([7254,7275,7335,7341,7348,7349,7353,7370,7379,7387,7400,7273,7277,6343,7220,7217,7281,7364]));state.refresh();}}>Evaluate retained Run #131 / targeted cases (not fresh)</button>
    </div>
    {active && <ImportListings onDone={state.refresh} />}
    <div className="card"><div className="spread"><h2>Pipeline counters</h2><select aria-label="Counter source" value={scope} onChange={e=>setScope(e.target.value)}><option value="manual_fresh">Manually supplied listings</option><option value="historical">Historical replay</option><option value="localhost_fixture">Localhost fixture</option><option value="all">All sources</option></select></div>
      <p className="small muted">Counts derive from persisted events. JD text receipt is not a live extraction test. Screening/control and submission stages stay unverified when not reached.</p>
      <div className="stats">{METRICS.map(([key,label])=><div className="stat" key={key}><div className="label">{label}</div><div className="value">{counts?.[key] ?? 0}</div></div>)}</div>
    </div>
    <div className="grid grid-2">
      <div className="card"><h2>Job decisions</h2><table><thead><tr><th>Job / source</th><th>Before → after</th><th>Resume / readiness</th></tr></thead><tbody>{jobs.map((j:any)=><tr key={j.trace_id}><td><button className="btn small" onClick={()=>inspect(j.trace_id)}>{j.job_id} · {j.title}</button><div className="small muted">{j.company} · {j.portal} · {j.source} · {j.bucket}</div></td><td>{j.before?.decision && `${j.before.decision} → `}{j.decision} · {j.score}<div className="small">Independent: {d?.reviews?.[j.trace_id]?.decision ?? j.independent?.decision}</div></td><td>{j.before?.resume_id && `${j.before.resume_id} → `}{j.resume_id || "No ready selection"}{j.stages && <div className="small">{Object.entries(j.stages).map(([k,v])=><div key={k}>{k.replaceAll("_"," ")}: {v ? "yes" : "no"}</div>)}</div>}</td></tr>)}</tbody></table>{!jobs.length && <p>No jobs evaluated yet.</p>}</div>
      <div className="card" style={{maxHeight:650,overflow:"auto"}}><h2>Live activity</h2><p className="small muted">Latest 200 actual events; complete history is in the export.</p><ul className="timeline">{events.slice().reverse().map((e:any)=><li key={`${e.run_id}-${e.seq}`}><span className="when">{new Date(e.timestamp).toLocaleTimeString()}</span><span className="small"><strong>{e.stage}</strong> · {e.source}{e.title && <> · {e.title}</>}{e.reason && <div>{typeof e.reason === "string" ? e.reason : JSON.stringify(e.reason)}</div>}{e.trace_id && <button className="btn small" onClick={()=>inspect(e.trace_id)}>Inspect job</button>}</span></li>)}</ul></div>
    </div>
    {detail && <JobDetail detail={detail} onReviewed={x=>{setDetail(x);state.refresh();}} />}
  </>;
}

function ImportListings({onDone}:{onDone:()=>void}) {
  const {busy,error,run}=useAction();const [batch,setBatch]=useState("[]");const [message,setMessage]=useState("");
  const [fields,setFields]=useState<Record<string,string>>({portal:"naukri",title:"",company:"",url:"",description:"",posted_text:"",posted_at:"",location:"",posting_evidence:"",search_query:"",search_url:""});
  const [attest,setAttest]=useState(false);
  const submit=async(e:FormEvent)=>{e.preventDefault();const r=await run(()=>api.diagnosticImport([{...fields,posted_at:fields.posted_at || null,observed_at:new Date().toISOString()}],attest));if(r){setMessage(`${r.accepted} listing queued for evaluation`);onDone();}};
  const sendBatch=async()=>{const r=await run(async()=>{const items=JSON.parse(batch);if(!Array.isArray(items))throw new Error("Provide a JSON array of listings");return api.diagnosticImport(items,attest);});if(r){setMessage(`${r.accepted} listings queued for evaluation`);onDone();}};
  return <div className="card"><h2>Supply fresh listing evidence</h2><p className="small">Copy actual listing text and posting evidence manually. Observed time does not establish posting time. No URL is fetched by this form.</p>
    <label className="check small"><input type="checkbox" checked={attest} onChange={e=>setAttest(e.target.checked)}/>I manually collected these listings and copied their actual posting evidence.</label>
    <form onSubmit={submit}><div className="form-grid">
      <label className="field">Portal<select value={fields.portal} onChange={e=>setFields({...fields,portal:e.target.value})}>{PORTALS.map(p=><option key={p}>{p}</option>)}</select></label>
      {[["title","Job title"],["company","Company"],["url","Original job URL"],["location","Location"],["posted_text","Original posting-date label"],["posted_at","Exact posting timestamp with timezone (optional)"],["posting_evidence","Where the posting date was shown"],["search_query","Actual search query (optional)"],["search_url","Actual search URL (optional)"]].map(([k,label])=><label className="field" key={k}>{label}<input required={["title","url","posting_evidence"].includes(k)} value={fields[k]} onChange={e=>setFields({...fields,[k]:e.target.value})}/></label>)}
      <label className="field" style={{gridColumn:"1 / -1"}}>Complete copied job description<textarea required rows={6} value={fields.description} onChange={e=>setFields({...fields,description:e.target.value})}/></label>
    </div><button className="btn" disabled={busy || !attest}>Evaluate supplied listing</button></form>
    <details style={{marginTop:12}}><summary>Batch JSON import and actual screening options</summary><p className="small">Provide up to 135 objects with portal, title, company, url, description, observed_at (ISO with timezone), posting_evidence, and posted_at or posted_text. Optional: questions [{`{question, field_type, options, required}`}], requested_filter_days (1,3,7), observed_filter, page, requisition_id. Evidence is manually supplied and never claimed as live extraction.</p><textarea aria-label="Batch listing JSON" rows={8} style={{width:"100%"}} value={batch} onChange={e=>setBatch(e.target.value)}/><button className="btn" disabled={busy || !attest} onClick={sendBatch}>Import batch</button></details>
    {error && <p className="lvl-error" role="alert">{error}</p>}{message && <p role="status">{message}</p>}
  </div>;
}

function JobDetail({detail:d,onReviewed}:{detail:Record<string,any>;onReviewed:(x:Record<string,any>)=>void}){
 const {busy,error,run}=useAction();const [expected,setExpected]=useState("UNKNOWN");const [reason,setReason]=useState("");const [reviewer,setReviewer]=useState("");const [expectedResume,setExpectedResume]=useState("");
 return <div className="card"><h2>{d.title} · {d.company}</h2><p>{d.portal} · {d.source} · {d.bucket} · trace <code>{d.trace_id}</code> · {d.duration_ms} ms</p>
   {d.before && <details><summary>Before / after decisions, reasons and resumes</summary><pre style={{whiteSpace:"pre-wrap"}}>{JSON.stringify({before:d.before,after:{decision:d.decision,resume_id:d.resume_id,flags:d.matching?.flags,blockers:d.matching?.blockers},independent:d.independent},null,2)}</pre></details>}
   {d.recency && <p>Posting-date safety: {d.recency.reason}</p>}
   {d.source==="historical" && Number.isInteger(d.job_id) && <ManualHandoff jobId={d.job_id}/>}
   <a href={safeHref(d.url)} target="_blank" rel="noopener noreferrer">Original listing (manual handoff)</a>
   <p><strong>{d.decision}</strong> · score {d.score} · {d.outcome}</p><p className="small">{[...(d.title_prescreen || []),...(d.matching?.blockers || []),...(d.matching?.flags || []),...(d.matching?.reasons || [])].join("; ")}</p>
   <details><summary>Full supplied JD and posting evidence</summary><pre style={{whiteSpace:"pre-wrap"}}>{d.description}</pre><pre style={{whiteSpace:"pre-wrap"}}>{JSON.stringify({posting:d.posting_evidence,provenance:d.provenance},null,2)}</pre></details>
   <details><summary>Requirements, AND/OR paths, candidate evidence, experience axes and score components</summary><pre style={{whiteSpace:"pre-wrap",maxHeight:500,overflow:"auto"}}>{JSON.stringify(d.matching,null,2)}</pre></details>
   <details><summary>Resume identity, ranking and document gaps</summary><pre style={{whiteSpace:"pre-wrap"}}>{JSON.stringify(d.resume ?? d.matching?.resume_adequacy,null,2)}</pre></details>
   <details><summary>Actual supplied screening questions, answers and validation holds</summary><p>{d.screening_status}</p><pre style={{whiteSpace:"pre-wrap"}}>{JSON.stringify(d.screening,null,2)}</pre></details>
   <details><summary>Cached decision, workflow and complete structured trace</summary><pre style={{whiteSpace:"pre-wrap",maxHeight:500,overflow:"auto"}}>{JSON.stringify(d,null,2)}</pre></details>
   <form onSubmit={async e=>{e.preventDefault();const x=await run(()=>api.diagnosticReview(d.trace_id,{decision:expected,reason,reviewer,expected_resume_id:expectedResume || null}));if(x)onReviewed(x);}}><h3>Independent full-JD review</h3><p className="small">The matcher does not grade itself. Keep UNKNOWN when evidence is insufficient.</p><select aria-label="Independent expected decision" value={expected} onChange={e=>setExpected(e.target.value)}>{["UNKNOWN","APPLY","SKIP","MANUAL_REVIEW"].map(x=><option key={x}>{x}</option>)}</select><label className="field">Independently recommended resume<select value={expectedResume} onChange={e=>setExpectedResume(e.target.value)}><option value="">Unknown / not applicable</option>{["frontend","fullstack","ai"].map(x=><option key={x}>{x}</option>)}</select></label><label className="field">Reviewer<input required minLength={3} value={reviewer} onChange={e=>setReviewer(e.target.value)}/></label><label className="field">JD sentences and verified candidate evidence supporting this decision<textarea required minLength={10} rows={3} value={reason} onChange={e=>setReason(e.target.value)}/></label><button className="btn" disabled={busy}>Save independent review</button>{error && <p className="lvl-error">{error}</p>}</form>
 </div>;
}
