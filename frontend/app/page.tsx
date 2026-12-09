"use client";

import Link from "next/link";
import { useState } from "react";
import { AgentControls } from "@/components/AgentControls";
import { GateBanner } from "@/components/GateBanner";
import { JobTable } from "@/components/JobTable";
import { RunBreakdown } from "@/components/RunBreakdown";
import { Portal, api } from "@/lib/api";
import { usePoll } from "@/lib/hooks";
import { MODE_LABEL, fmtDate, timeAgo } from "@/lib/format";

const STAT_CARDS: { key: string; label: string; href: string }[] = [
  { key: "jobs_discovered", label: "Jobs discovered", href: "/jobs?posted=any" },
  { key: "relevant_jobs", label: "Matching: eligible", href: "/jobs?decision=APPLY&posted=any" },
  { key: "applications", label: "Applications", href: "/jobs?status=APPLIED&posted=any" },
  { key: "skipped", label: "Skipped + duplicates", href: "/jobs?status=SKIPPED,DUPLICATE&posted=any" },
  { key: "failed", label: "Failed", href: "/jobs?status=FAILED&posted=any" },
  { key: "manual_action_required", label: "Needs your attention", href: "/review" },
  { key: "queued", label: "Queued to apply", href: "/jobs?status=QUEUED&sort=score&posted=any" },
  { key: "today_applications", label: "Applied today", href: "/jobs?status=APPLIED&posted=any" },
  { key: "weekly_applications", label: "Applied this week", href: "/jobs?status=APPLIED&posted=any" },
];

const RUN_PARTS: [string, string][] = [
  ["result_applied", "applied"], ["result_dry_run", "dry-run"], ["result_manual_action_required", "need you"],
  ["result_failed", "failed"], ["relevant", "relevant"], ["skipped", "skipped"], ["new_jobs", "new"],
  ["prepared_handoffs", "handoffs prepared"], ["permission_holds", "application permission holds"],
  ["discovery_permission_holds", "source permission holds"], ["waiting_for_profile", "waiting for profile"],
];

function runSummary(stats: Record<string, number>): string {
  const parts = RUN_PARTS.filter(([k]) => stats[k]).map(([k, label]) => `${stats[k]} ${label}`);
  return parts.join(", ") || "nothing new";
}

export default function DashboardPage() {
  const agent = usePoll(api.agent, 3000);
  const active = agent.data?.alive ?? true;
  const stats = usePoll(api.stats, active ? 4000 : 30000);
  const manual = usePoll(api.diagnosticActivity, 3000);
  const [stream, setStream] = useState("matching");
  const profile = usePoll(api.profile, active ? 15000 : 30000);
  const recent = usePoll((signal) => api.jobs({ applications_only: true, sort: "updated", page_size: 8 }, signal), active ? 5000 : 30000);
  const runs = usePoll((signal) => api.runs(8, signal), active ? 2500 : 10000);
  const runId = agent.data?.alive && agent.data.run_id || runs.data?.[0]?.id;
  const events = usePoll(signal => runId ? api.runEvents(runId, stream, signal) : Promise.resolve([]),
    active ? 2000 : 30000, [runId, stream]);
  const shownRun = runs.data?.find(r=>r.id===runId);
  const rs = shownRun?.stats;
  const [openRun, setOpenRun] = useState<number | null>(null);

  const refreshAll = () => {
    agent.refresh();
    stats.refresh();
    events.refresh();
  };
  const s = stats.data as unknown as Record<string, number> | null;
  const blocking = profile.data?.issues.filter((i) => i.severity === "error") ?? [];
  const defaultPortals = (profile.data?.profile?.search?.portals ?? ["naukri", "linkedin", "instahyre"]) as Portal[];

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="sub">
            Mode: <strong>{agent.data ? MODE_LABEL[agent.data.mode] : "…"}</strong>
            {stats.error && <span className="lvl-error"> · backend unreachable ({stats.error})</span>}
          </p>
        </div>
      </div>

      {profile.data && !(profile.data.profile_ready ?? profile.data.ready_for_submission) && (
        <div className="alert warn">
          <div className="title">Candidate profile needs attention</div>
          <p>
            {blocking.length} item(s) to fix in <code>config/profile.json</code> - Dry Run still works.{" "}
            <Link href="/settings">See details →</Link>
          </p>
        </div>
      )}

      <GateBanner agent={agent.data} onChange={refreshAll} />

      <div className="card">
        <div className="spread"><h2>Execution activity</h2><Link href="/diagnostics">Open manual listing intake →</Link></div>
        <p>{agent.data?.alive ? <strong>Worker running · {agent.data.current_step || agent.data.current_activity}</strong>
          : agent.data ? <strong>Worker stopped</strong> : "Loading worker state…"}
          {agent.data?.worker_spawning_enabled === false && " · Worker startup disabled in this runtime"}
        </p>
        {manual.error && <p role="alert">{manual.error}</p>}
        {manual.data && <div className="small">
          <strong>Manual intake · {manual.data.status}</strong> · {manual.data.fresh} fresh · {manual.data.historical} historical · {manual.data.ai_calls} AI calls
          {["RUNNING","WAITING_FOR_SOURCE","PAUSED","RESOURCE_PAUSED"].includes(manual.data.status) &&
            <p>{manual.data.current?.stage} · {manual.data.current?.portal} {manual.data.current?.title} · {manual.data.pending} queued
              {manual.data.status !== "RUNNING" && " · " + manual.data.blocker}</p>}
          {manual.data.latest && <details><summary>Last evaluated listing · {manual.data.latest.source} · {manual.data.latest.title}</summary>
            <p>{manual.data.latest.portal} · {manual.data.latest.decision} · score {manual.data.latest.score} · {manual.data.latest.reason}</p>
            <p>Resume: {manual.data.latest.resume_id || "None selected"} · Screening: {manual.data.latest.screening_status} · {manual.data.latest.outcome}</p>
          </details>}
        </div>}
        <div className="spread"><h3>{active ? "Worker activity" : "Recorded activity"}{runId ? ` · Run #${runId}` : ""}</h3>
          <select aria-label="Execution stage" value={stream} onChange={e=>setStream(e.target.value)}>
            <option value="matching">Matching and exclusions</option><option value="search">Portal searches</option>
            <option value="workflow">Screening and application workflow</option><option value="ai">AI activity</option>
          </select></div>
        {rs && <div className="small" aria-label="Selected run totals">
          {rs.raw_cards !== undefined && <p><strong>Public board feeds</strong> · {rs.raw_cards} raw postings · {rs.unique_cards} unique · {rs.fresh_cards} inside window · {rs.excluded_age_cards} outside window · {rs.unknown_date_cards} date unknown</p>}
          <p><strong>Run #{runId}</strong> · {rs.unique_listings || 0} unique listings processed · {rs.new_jobs || 0} newly retained · {rs.duplicates || 0} identity duplicates · {rs.ai_calls ?? "unrecorded"} AI calls</p>
          <p>{rs.relevant || 0} APPLY · {rs.skipped || 0} SKIP · {rs.review_pending || 0} REVIEW · {rs.prepared_applications ?? rs.prepared_handoffs ?? 0} prepared ({rs.prepared_handoffs || 0} handoffs) · {rs.permission_holds ?? "unrecorded"} permission holds</p>
          <p>{rs.submit_actions ?? "unrecorded"} actual submit attempts · {rs.confirmed_applications ?? "unrecorded"} confirmed · {rs.submission_failed ?? "unrecorded"} failed submissions · {rs.submission_uncertain ?? "unrecorded"} uncertain submissions</p>
        </div>}
        {events.error && <p role="alert">{events.error}</p>}
        <div style={{maxHeight:310,overflowY:"auto"}}><ul className="timeline">
          {events.data?.map(e=><li key={e.id}>
            <span className="when" title={fmtDate(e.ts)}>{timeAgo(e.ts)}</span>
            <div className="small"><strong>{e.job_portal || String(e.data.portal || "")} {e.type.replaceAll("_"," ")}</strong>
              {e.job_id && <> · <Link href={`/jobs/${e.job_id}`}>{e.job_title || `Job #${e.job_id}`}</Link> {e.job_company}</>}
              <div>{e.type === "question" ? `Screening · ${e.data.verified ? "verified on form" : "requires verification"}` : e.message}</div>
              {e.type === "evaluated" && e.data.decision != null && <div>Selected resume: {String(e.data.resume || "None selected")}
                {" · "}{typeof e.data.ai_used === "boolean" ? `AI ${e.data.ai_used ? "used" : "unused"} · ${e.data.ai_detail || ""}` : "AI usage unrecorded for this event"}</div>}
              {e.type === "search_done" && <div>{String(e.data.unique ?? "Unknown")} unique · {String(e.data.pages ?? "Unknown")} pages</div>}
              {e.job_id && (e.type === "workflow_hold" || e.type === "manual_plan_ready" || e.data.decision === "APPLY") &&
                <Link href={`/jobs/${e.job_id}#manual-application`}>Review manual handoff →</Link>}
            </div></li>)}
        </ul></div>
        {!events.error && !events.loading && !events.data?.length && <p className="muted small">No recorded events for this stage in this run.</p>}
      </div>
      <p className="small muted">All-time totals. Eligibility does not authorize an application. Workflow holds can overlap.</p>
      {s && <div className="card small">
        <div><strong>Discovery:</strong> All time: {s.jobs_discovered} retained jobs · {s.date_excluded ?? 0} date exclusions · {s.duplicates ?? 0} duplicates · {s.already_applied ?? 0} already applied</div>
        <div><strong>Matching:</strong> {s.relevant_jobs} eligible · {s.matching_skipped ?? 0} rejected · {s.matching_review ?? 0} require review</div>
        <div><strong>Application workflow:</strong> {s.queued ?? 0} queued · {s.actual_submission_attempts ?? 0} actual submission attempts · {s.confirmed_submissions ?? 0} confirmed submissions · {s.resume_coverage_holds ?? 0} resume coverage holds · {s.screening_holds ?? 0} screening holds · {s.permission_holds ?? 0} permission holds · {s.submission_failures ?? 0} submission failures · {s.uncertain_submissions ?? 0} uncertain submissions</div>
      </div>}
      <div className="stats">
        {STAT_CARDS.map((c) => (
          <Link key={c.key} href={c.href} className="stat">
            <div className="label">{c.label}</div>
            <div className="value">{s ? s[c.key] ?? 0 : "…"}</div>
            {c.key === "skipped" && s?.matching_skipped !== undefined && (
              <div className="small muted">{s.matching_skipped} matching · {s.date_excluded ?? 0} date exclusions · {s.manually_skipped ?? 0} manual · {s.duplicates ?? 0} duplicates</div>
            )}
          </Link>
        ))}
      </div>

      <div>
        <div>
          <AgentControls agent={agent.data} onChange={refreshAll} defaultPortals={defaultPortals} />
          <div className="card">
            <div className="spread" style={{ marginBottom: 10 }}>
              <h2 style={{ margin: 0 }}>Recent applications</h2>
              <Link href="/jobs?applications_only=true&posted=any" className="small">All →</Link>
            </div>
            <JobTable jobs={recent.data?.items ?? []} compact />
          </div>
          <div className="card">
            <h2>Run history</h2>
            {!runs.data?.length && <div className="empty">No runs yet.</div>}
            {!!runs.data?.length && (
              <table className="runs">
                <thead><tr><th>Run</th><th>Started</th><th>Mode</th><th>Status</th><th>Result</th></tr></thead>
                <tbody>
                  {runs.data.map((r) => (
                    <tr key={r.id} className="click" onClick={() => setOpenRun(openRun === r.id ? null : r.id)}
                        aria-expanded={openRun === r.id} title="Show what this run saw and decided">
                      <td>#{r.id}</td>
                      <td>{fmtDate(r.started_at)}</td>
                      <td>{MODE_LABEL[r.mode] ?? r.mode}</td>
                      <td><span className={`badge ${({ COMPLETED: "ok", ERROR: "err", RUNNING: "info", STOPPED: "warn" } as Record<string, string>)[r.status] ?? ""}`}>{r.status.toLowerCase()}</span></td>
                      <td className="small">{runSummary(r.stats)}{r.stats.discovered ? ` · ${r.stats.discovered} scanned` : ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {openRun !== null && <RunBreakdown runId={openRun} />}
          </div>
        </div>

      </div>
    </>
  );
}
