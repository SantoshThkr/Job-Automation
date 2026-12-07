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
  ["waiting_for_profile", "waiting for profile"],
];

function runSummary(stats: Record<string, number>): string {
  const parts = RUN_PARTS.filter(([k]) => stats[k]).map(([k, label]) => `${stats[k]} ${label}`);
  return parts.join(", ") || "nothing new";
}

export default function DashboardPage() {
  const agent = usePoll(api.agent, 3000);
  const active = agent.data?.alive ?? true;
  const stats = usePoll(api.stats, active ? 4000 : 30000);
  const events = usePoll((signal) => api.events(30, signal), active ? 4000 : 30000);
  const profile = usePoll(api.profile, active ? 15000 : 30000);
  const recent = usePoll((signal) => api.jobs({ applications_only: true, sort: "updated", page_size: 8 }, signal), active ? 5000 : 30000);
  const runs = usePoll((signal) => api.runs(8, signal), active ? 10000 : 30000);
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

      <p className="small muted">All-time totals. Eligibility does not authorize an application. Workflow holds can overlap.</p>
      {s && <div className="card small">
        <div><strong>Discovery:</strong> Latest run #{s.latest_run_id ?? "—"}: {s.raw_sightings ?? 0} raw sightings · {s.unique_jobs ?? 0} unique jobs. All time: {s.jobs_discovered} retained jobs · {s.date_excluded ?? 0} date exclusions · {s.duplicates ?? 0} duplicates · {s.already_applied ?? 0} already applied</div>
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

      <div className="grid grid-3">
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
        <div className="card" style={{ maxHeight: 760, overflowY: "auto" }}>
          <h2>Activity</h2>
          {!events.data?.length && <div className="empty">Nothing yet - press Start.</div>}
          <ul className="timeline">
            {events.data?.map((e) => (
              <li key={e.id}>
                <span className="when">{timeAgo(e.ts)}</span>
                <span className={`small lvl-${e.level}`}>
                  {e.job_id ? <Link href={`/jobs/${e.job_id}`}>{e.job_company || e.job_title || `Job ${e.job_id}`}</Link> : null}
                  {e.job_id ? ": " : ""}
                  {e.message}
                </span>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </>
  );
}
