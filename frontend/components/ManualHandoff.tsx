"use client";
import { useState } from "react";
import { api } from "@/lib/api";
import { useAction, usePoll } from "@/lib/hooks";
import { safeHref } from "@/lib/format";

export function ManualHandoff({jobId,onRecorded}:{jobId:number;onRecorded?:()=>void}) {
  const handoff=usePoll(()=>api.manualHandoff(jobId),0,[jobId]);
  const {busy,error,run}=useAction();const [completed,setCompleted]=useState(false);const [note,setNote]=useState("");
  const d=handoff.data;
  return <div className="card" id="manual-application"><h2>Manual application handoff</h2>
    {handoff.error && <p role="alert">{handoff.error}</p>}
    {!d ? <p>Checking current eligibility, approved document and application history…</p> : <>
      <p><strong>{d.decision}</strong> · {d.stages.user_reported_completion ? "Completion reported by you; not independently verified" : d.stages.manual_application_ready ? "Manual application ready for your final form review" : d.stages.manual_form_review_available ? "Handoff ready · inspect actual form requirements" : "Review the holds below before applying"}</p>
      {d.decision!=="APPLY" && <ul className="small">{d.reasons.map((r:string)=><li key={r}>{r}</li>)}</ul>}
      {d.permission_blocker && <p className="alert warn">Automation permission held: {d.permission_blocker}</p>}
      {d.submission_authorization_blocker && d.submission_authorization_blocker!==d.permission_blocker && <p>{d.submission_authorization_blocker}</p>}
      {d.history_blocker && <p className="alert warn">{d.history_blocker}</p>}
      {d.recency!=="in" && <p className="alert warn">Posting-date hold: {d.recency_reason}</p>}
      <a className="btn" href={safeHref(d.url)} target="_blank" rel="noopener noreferrer">Open original job · manual review</a>
      {d.resume ? <div><p>Selected approved resume: <strong>{d.resume.label || d.resume.id}</strong> · {d.resume.filename}</p><p className="small">SHA256: <code>{d.resume.sha256}</code></p><a className="btn" href={d.resume.download_url}>Download selected approved resume</a></div> : <p>{d.resume_error}</p>}
      <h3>Evidence-backed screening answers</h3>
      {d.stages.screening_evidence_unavailable && <p>Screening evidence unavailable. Open the actual form manually; no assumption is made that it has zero required questions.</p>}
      {d.answers.map((q:any,i:number)=><div key={i}><strong>{q.question}</strong><p>{q.value} <span className="small">· {q.source}; actual control not verified</span></p></div>)}
      {!!d.unresolved_questions.length && <><h3>Unresolved questions</h3>{d.unresolved_questions.map((q:any,i:number)=><p key={i}>{q.question} {q.required && "(required)"} · {q.note || "Missing verified evidence or employer-specific decision"}</p>)}</>}
      <p className="small muted">{d.notice}</p>
      <label className="check"><input type="checkbox" checked={completed} onChange={e=>setCompleted(e.target.checked)}/>I completed this application myself on the employer’s form.</label>
      <label className="field">Optional completion note<input maxLength={1000} value={note} onChange={e=>setNote(e.target.value)}/></label>
      <button className="btn" disabled={busy || !completed || !!d.history_blocker} onClick={async()=>{
        const result=await run(()=>api.jobAction(jobId,"record_manual_completion",{note}));
        if(result){setCompleted(false);handoff.refresh();onRecorded?.();}
      }}>Record user-reported completion</button>
      {error && <p role="alert">{error}</p>}
    </>}
  </div>;
}
