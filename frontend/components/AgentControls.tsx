"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { AgentState, Mode, Portal, api } from "@/lib/api";
import { useAction } from "@/lib/hooks";
import { MODE_LABEL, PORTAL_LABEL, hostOf, safeHref, timeAgo } from "@/lib/format";
import { RecencyPicker } from "./RecencyPicker";

const MODES: { value: Mode; hint: string }[] = [
  { value: "dry_run", hint: "Find, score and fill forms - never submits." },
  { value: "review", hint: "Fills everything, then waits for your Approve before each submit." },
  { value: "auto", hint: "Submits automatically when every answer is confident; asks you (or parks the job) when it is not." },
];
const PORTALS: Portal[] = ["naukri", "linkedin", "instahyre", "ashby", "greenhouse", "lever"];

function stateTone(a: AgentState): string {
  if (!a.alive) return a.actual_state === "ERROR" ? "err" : "";
  if (a.actual_state.startsWith("WAITING") || a.actual_state === "PAUSED") return "wait";
  return "on";
}

export function AgentControls({ agent, onChange, defaultPortals }: {
  agent: AgentState | null;
  onChange: () => void;
  defaultPortals: Portal[];
  
}) {
  const { busy, error, run } = useAction();
  const [mode, setMode] = useState<Mode>("dry_run");
  const [savedPortals, setPortals] = useState<Portal[]>(defaultPortals);
  const portals = PORTALS.filter((portal) => savedPortals.includes(portal));
  const [touched, setTouched] = useState(false);

  useEffect(() => {
    if (!agent || touched) return;
    setMode(agent.mode);
    if (agent.portals?.length) setPortals(agent.portals);
    else if (defaultPortals.length) setPortals(defaultPortals);
  }, [agent, defaultPortals, touched]);

  const alive = !!agent?.alive;
  const desired = agent?.desired_state ?? "STOPPED";
  const running = alive && desired === "RUNNING";
  const paused = alive && desired === "PAUSED";

  async function chooseMode(m: Mode) {
    if (m === "auto" && !window.confirm("Auto Apply submits applications without asking you first (only when every answer is confident). Continue?")) return;
    setTouched(true);
    setMode(m);
    if (alive) await run(() => api.setMode(m));
    onChange();
  }

  function togglePortal(p: Portal) {
    setTouched(true);
    setPortals((cur) => (cur.includes(p) ? cur.filter((x) => x !== p) : [...cur, p]));
  }

  const act = (fn: () => Promise<unknown>) => async () => {
    await run(fn);
    onChange();
  };

  return (
    <div className="card">
      <div className="spread" style={{ marginBottom: 12 }}>
        <h2 style={{ margin: 0 }}>Agent</h2>
        {agent && (
          <span className="row small">
            <span className={`dot ${stateTone(agent)}`} />
            <strong>{alive ? agent.actual_state.replaceAll("_", " ") : agent.actual_state === "ERROR" ? "ERROR" : "STOPPED"}</strong>
            {alive && <span className="muted">· heartbeat {timeAgo(agent.heartbeat_at)}</span>}
          </span>
        )}
      </div>

      <div style={{ marginBottom: 12 }}>
        <div className="segmented" role="radiogroup" aria-label="Mode">
          {MODES.map((m) => (
            <button key={m.value} className={mode === m.value ? "on" : ""} onClick={() => chooseMode(m.value)}
                    disabled={busy} role="radio" aria-checked={mode === m.value}>
              {MODE_LABEL[m.value]}
            </button>
          ))}
        </div>
        <p className="muted small" style={{ margin: "6px 0 0" }}>{MODES.find((m) => m.value === mode)?.hint}</p>
      </div>

      <div className="row" style={{ marginBottom: 14 }}>
        <span className="muted small">Portals:</span>
        {PORTALS.map((p) => (
          <label key={p} className="check small">
            <input type="checkbox" checked={portals.includes(p)} onChange={() => togglePortal(p)} disabled={alive} />
            {PORTAL_LABEL[p]}
          </label>
        ))}
      </div>

      <div style={{ marginBottom: 14 }}>
        <RecencyPicker recency={agent?.recency} onChange={onChange} />
      </div>

      <div className="row">
        <button className="btn primary" disabled={!agent || agent.worker_spawning_enabled === false || busy || running || paused || portals.length === 0}
                onClick={act(() => api.start(mode, portals))}>Start</button>
        <button className="btn" disabled={busy || !running} onClick={act(api.pause)}>Pause</button>
        <button className="btn" disabled={busy || !paused} onClick={act(api.resume)}>Resume</button>
        <button className="btn danger" disabled={busy || (!alive && desired === "STOPPED")} onClick={act(api.stop)}>Stop</button>
      </div>

      {agent?.worker_spawning_enabled === false && <p className="small">
        Worker startup is disabled in this runtime. <Link href="/diagnostics">Evaluate a manually supplied listing</Link>.
      </p>}

      {alive && agent && (agent.current_job || agent.current_step || agent.current_activity) && (
        <div className="now" aria-live="polite">
          <div className="spread">
            <span className="label">Now</span>
            {agent.phase && <span className="phase">{agent.phase}</span>}
          </div>
          {agent.current_job && (
            <div>
              <Link href={`/jobs/${agent.current_job.id}`}>{agent.current_job.title}</Link>
              <span className="muted"> @ {agent.current_job.company} · {PORTAL_LABEL[agent.current_job.portal] ?? agent.current_job.portal}
                {agent.current_job.match_score != null && <> · score {Math.round(agent.current_job.match_score)}</>}</span>
            </div>
          )}
          <div className="step">{agent.current_step || agent.current_activity}</div>
          {agent.current_url && (
            <div className="small muted ellipsis" style={{ maxWidth: "100%" }}>
              on <a href={safeHref(agent.current_url)} target="_blank" rel="noopener noreferrer">{hostOf(agent.current_url)}</a>
            </div>
          )}
        </div>
      )}
      {agent?.message && <p className="small muted" style={{ marginBottom: 0 }}>{agent.message}</p>}
      {agent?.last_error && <p className="small lvl-error" style={{ marginBottom: 0 }}>Last error: {agent.last_error}</p>}
      {error && <p className="small lvl-error" style={{ marginBottom: 0 }}>{error}</p>}
    </div>
  );
}
