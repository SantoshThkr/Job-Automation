// Typed client for the FastAPI backend (proxied through Next at /api).

export type Mode = "dry_run" | "review" | "auto";
export type Portal = "naukri" | "linkedin" | "instahyre" | "ashby" | "greenhouse" | "lever";

export interface Stats {
  matching_skipped?: number;
  matching_review?: number;
  permission_holds?: number;
  resume_coverage_holds?: number;
  screening_holds?: number;
  uncertain_submissions?: number;
  submission_failures?: number;
  date_excluded?: number;
  manually_skipped?: number;
  duplicates?: number;
  jobs_discovered: number;
  relevant_jobs: number;
  applications: number;
  skipped: number;
  failed: number;
  manual_action_required: number;
  dry_run: number;
  already_applied: number;
  queued: number;
  expired: number;
  review_pending: number;
  needs_you: number;
  today_applications: number;
  weekly_applications: number;
  by_status: Record<string, number>;
  by_portal: Record<string, number>;
}

export interface AgentState {
  worker_spawning_enabled?: boolean;
  desired_state: "RUNNING" | "PAUSED" | "STOPPED";
  actual_state: string;
  alive: boolean;
  mode: Mode;
  portals: Portal[];
  pid: number | null;
  heartbeat_at: string | null;
  started_at: string | null;
  run_id: number | null;
  current_activity: string;
  message: string;
  last_error: string;
  pending_job_id: number | null;
  gate_kind: string | null;
  gate_reason: string;
  gate_opened_at: string | null;
  gate_payload: GatePayload;
  repeat_minutes: number;
  recency: Recency;
  phase: string;
  current_step: string;
  current_url: string;
  current_job: CurrentJob | null;
}

/** The job-recency window: which posting dates the assistant searches, queues and applies to. Exactly one of
 * `days`, a `start`/`end` range, or `all` is set. Kept by the backend - the same for every page, refresh and run. */
export interface Recency {
  days?: number;
  start?: string | null;
  end?: string | null;
  all?: boolean;
  /** "posted in the last 7 days", "posted 2026-09-01 to today", "all dates" */
  label: string;
  /** false: nothing chosen yet - the default (the last 7 days) applies */
  chosen: boolean;
  /** the "last N days" options */
  choices: number[];
}

export type RecencyChoice = { days: number } | { start: string; end: string | null } | { all: true };

export interface CurrentJob {
  id: number;
  title: string;
  company: string;
  portal: Portal;
  url: string;
  status: string;
  match_score: number | null;
}

export interface GateQuestion {
  id: string;
  question: string;
  type: string;
  options: string[];
  required: boolean;
  suggested?: string;
  note?: string;
}

export interface GatePayload {
  questions?: GateQuestion[];
  url?: string;
  job?: string;
}

export interface RunItem {
  id: number;
  mode: Mode;
  portals: Portal[];
  status: string;
  stats: Record<string, number>;
  error: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface JobSummary {
  id: number;
  portal: Portal;
  title: string;
  company: string;
  location: string;
  url: string;
  match_score: number | null;
  decision: string | null;
  status: string;
  status_reason: string;
  apply_type: string;
  discovered_at: string;
  updated_at: string;
  resume_id: string | null;
  applied_at: string | null;
  ats_platform: string | null;
  frontend_ratio: number | null;
  /** when the job was posted (the portal's date, or its listing label when found) - never when it was found */
  posted_at: string | null;
  /** "on 2026-10-12 (2 days ago, from the listing's label)", "at least 21 days ago (on or before ...)", "" */
  posted_label: string;
  posted_age_days: number | null;
  /** a calendar date without a time (its age counts calendar days) */
  posted_date_only?: boolean;
  /** "3+ weeks ago": posted then or (perhaps much) earlier */
  posted_open_ended: boolean;
  posted_source: "" | "page" | "label";
  /** why the listing is closed by its own end date, or "" */
  closed_reason: string;
  /** against the job-recency window: in it, outside it, or unknown (never applied to automatically) */
  recency?: "in" | "out" | "unknown";
  recency_reason?: string;
}

export interface QA {
  id: number;
  question: string;
  field_type: string;
  options: string[];
  required: boolean;
  answer: string | null;
  confidence: number;
  source: string;
  needs_review: boolean;
  note: string;
  category?: string;
  mode?: string;
  sources?: string[];
  verified?: boolean | null;
  job_id?: number;
  job_title?: string;
  job_company?: string;
}

export interface EventItem {
  id: number;
  job_id: number | null;
  ts: string;
  level: string;
  type: string;
  message: string;
  data: Record<string, unknown>;
  screenshot: string | null;
  job_title?: string | null;
  job_company?: string | null;
  job_portal?: string | null;
  run_id?: number | null;
}

export interface Application {
  workflow_state?: string;
  confirmation_basis?: string;
  hold_category?: string;
  id: number;
  status: string;
  mode: string;
  apply_target: string;
  ats_platform: string | null;
  resume_id: string | null;
  resume_path: string | null;
  attempts: number;
  last_step: string;
  submit_attempted: boolean;
  confirmed: boolean;
  confirmation_text: string;
  failure_reason: string;
  manual_action_reason: string;
  review_decision: string | null;
  final_url: string;
  resume_url: string;
  steps: number;
  started_at: string | null;
  finished_at: string | null;
  applied_at: string | null;
  answers: QA[];
}

export interface MatchDetails {
  score?: number;
  rule_score?: number;
  decision?: string;
  breakdown?: Record<string, number>;
  frontend_ratio?: number | null;
  category?: string;
  matched_skills?: string[];
  missing_skills?: string[];
  blockers?: string[];
  flags?: string[];
  reasons?: string[];
  analysis?: Record<string, unknown>;
  ai?: Record<string, unknown> | null;
  resume_id?: string | null;
  resume_comparison_recomputed?: boolean;
  resume_comparison?: {id: string; source: string; coverage_pct?: number; matched: string[]; matched_required: string[]}[];
  /** structured reasons: a stable code, blocker (never applied to on its score) or flag (yours to decide), the text */
  codes?: { code: string; kind: "blocker" | "flag"; text: string }[];
  /** "rules", "rules+ai", with "(uncertain)" when the decision is left to you */
  decided_by?: string;
}

export interface JobDetail extends JobSummary {
  processing_stage?: string;
  next_action?: string;
  external_id: string;
  experience_text: string;
  salary_text: string;
  posted_text: string;
  description: string;
  skills: string[];
  external_url: string | null;
  search_query: string;
  match_details: MatchDetails;
  evaluated_at: string | null;
  application: Application | null;
  events: EventItem[];
}

export interface ProfileIssue {
  field: string;
  message: string;
  severity: "error" | "warning";
}

export interface ProfileResponse {
  path: string;
  profile: Record<string, any>;
  issues: ProfileIssue[];
  profile_ready?: boolean;
  submission_authorized?: boolean;
  permitted_workflow_configured?: boolean;
  candidate_display?: Record<string, any>;
  ready_for_submission: boolean;
  load_error: string;
}

export interface Resume {
  id: string;
  label: string;
  path: string;
  absolute_path: string;
  exists: boolean;
  size_bytes: number;
  tags: string[];
  default: boolean;
}

export interface NeedsYouQuestion {
  id: number;
  question: string;
  field_type: string;
  options: string[];
  required: boolean;
  why: string;
  category: string;
  profile_can_answer: boolean;
  missing: string;
  saved_answer: string | null;
  saved_scope: string | null;
  suggestion: string | null;
  suggestion_note: string;
  sensitive: boolean;
  /** asks for your decision (a preference, a legal or pay-related statement), not for a missing fact */
  decision?: boolean;
}

export interface NeedsYouItem {
  hold_category?: string;
  job_id: number;
  company: string;
  title: string;
  portal: string;
  url: string;
  ats: string;
  status: string;
  step: string;
  problem: string;
  stop_kind: string;
  why: string;
  live: boolean;
  resume: "live" | "continue_url" | "verify_first" | "restart";
  resume_note: string;
  submit_attempted: boolean;
  verification: string;
  evidence: string[];
  final_url: string;
  updated_at: string | null;
  questions: NeedsYouQuestion[];
  unanswered: number;
}

export interface NeedsYouResponse {
  items: NeedsYouItem[];
  total: number;
  parked: number;
  by_kind: Record<string, number>;
}

export type AnswerScope = "auto" | "global" | "portal" | "company" | "job";

export interface MemoryItem {
  id: number;
  question: string;
  answer: string;
  times_used: number;
  status?: string;
  reuse_eligible?: boolean;
  quarantine_reason?: string;
  expires_at?: string | null;
  fact_kind?: string;
  updated_at: string;
  scope?: string;
  company?: string;
  portal?: string;
  job?: string;
  category?: string;
}

export interface AIStatus {
  enabled: boolean;
  available: boolean;
  model: string;
  model_present: boolean;
  models: string[];
  error: string;
}

export interface JobList {
  items: JobSummary[];
  total: number;
  page: number;
  page_size: number;
  /** the job-recency window, and whether this list was limited to it */
  recency: Recency & { applied: boolean };
}

/** One run, reconciled (GET /api/agent/runs/{id}/breakdown). */
export interface RunBreakdown {
  portal_metrics?: Record<string, {
    metrics: Record<string, number | null>;
    failures: { id: number; reason: string }[];
    confirmations?: { id: number; reason: string }[];
    listings?: { id: number; title: string; status: string; reason: string; decision_source?: string; recency?: string }[];
  }>;
  run: { id: number; mode: string; status: string; portals: string[] };
  funnel: {
    sightings: number;
    unique_listings: number | null;
    repeat_sightings: number | null;
    known_sightings: number;
    new_records: number;
    read_again: number;
    already_applied_on_portal: number;
    searches_skipped_redundant: number;
  };
  discovery: {
    jobs: number;
    by_outcome: Record<string, number>;
    by_portal: Record<string, Record<string, number>>;
    by_stage: Record<string, number>;
    decided_by: Record<string, number>;
    reasons: { outcome: string; code: string; meaning: string; count: number;
               examples: { id: number; title: string; company: string; portal: string; why: string }[] }[];
  };
  queue: Record<string, number>;
  reconciles: boolean;
  reconciliation: string;
  audit?: { skips_checked: number; still_skipped: number; would_apply: number; would_put_to_you: number;
            would_read_first: number; examples: { id: number; title: string; company: string; now: string }[] };
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: init?.body instanceof FormData ? init?.headers : { "Content-Type": "application/json", ...init?.headers },
    cache: "no-store",
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      /* not json */
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

// Share only concurrent reads. No stale result cache; mutations invalidate pending reads.
type PendingRead = { controller: AbortController; promise: Promise<unknown>; users: number };
const pendingReads = new Map<string, PendingRead>();
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  if (init?.method && init.method !== "GET") {
    for (const entry of pendingReads.values()) entry.controller.abort();
    pendingReads.clear();
    return fetchJson<T>(path, init);
  }
  const signal = init?.signal;
  if (signal?.aborted) throw new DOMException("Request cancelled", "AbortError");
  let entry = pendingReads.get(path);
  if (!entry) {
    const controller = new AbortController();
    const created: PendingRead = { controller, promise: Promise.resolve(), users: 0 };
    created.promise = fetchJson<T>(path, { ...init, signal: controller.signal }).finally(() => {
      if (pendingReads.get(path) === created) pendingReads.delete(path);
    });
    entry = created;
    pendingReads.set(path, entry);
  }
  const current = entry;
  ++current.users;
  return new Promise<T>((resolve, reject) => {
    let done = false;
    const finish = (error: unknown, value?: unknown) => {
      if (done) return;
      done = true;
      signal?.removeEventListener("abort", cancel);
      if (--current.users === 0) {
        current.controller.abort();
        if (pendingReads.get(path) === current) pendingReads.delete(path);
      }
      if (error) reject(error); else resolve(value as T);
    };
    const cancel = () => finish(new DOMException("Request cancelled", "AbortError"));
    signal?.addEventListener("abort", cancel, { once: true });
    current.promise.then((value) => finish(null, value), (error) => finish(error));
  });
}

const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const DIAGNOSTIC_UI_REVISION = "manual-live-diagnostic-v1";

export interface DiagnosticSnapshot {
  run: Record<string, any> | null;
  events: Record<string, any>[];
  jobs: Record<string, any>[];
}

export const api = {
  diagnosticActivity: (signal?: AbortSignal) => request<Record<string,any> | null>("/api/diagnostics/activity", {signal}),
  diagnosticState: (signal?: AbortSignal) => request<DiagnosticSnapshot>("/api/diagnostics/state", {signal}),
  diagnosticRuntime: (signal?: AbortSignal) => request<Record<string, any>>("/api/diagnostics/runtime", {signal}),
  diagnosticRun131: (signal?: AbortSignal) => request<Record<string, any>>("/api/diagnostics/run131", {signal}),
  diagnosticControl: (action: "start"|"pause"|"resume"|"stop") => post<DiagnosticSnapshot>(`/api/diagnostics/${action}`, action === "start" ? {frontend_revision: DIAGNOSTIC_UI_REVISION} : undefined),
  diagnosticImport: (listings: unknown[], manually_collected: boolean) => post<{accepted:number}>("/api/diagnostics/import", {listings, manually_collected}),
  diagnosticHistorical: (job_ids: number[]) => post<{accepted:number}>("/api/diagnostics/historical", {job_ids}),
  diagnosticDetail: (trace: string) => request<Record<string,any>>(`/api/diagnostics/jobs/${encodeURIComponent(trace)}`),
  manualHandoff: (id:number) => request<Record<string,any>>(`/api/jobs/${id}/handoff`),
  diagnosticRegression: (baseline_run_id:string) => post<Record<string,any>>("/api/diagnostics/regression",{baseline_run_id}),
  diagnosticReview: (trace: string, review: {decision:string;reason:string;reviewer:string;expected_resume_id?:string|null}) => post<Record<string,any>>(`/api/diagnostics/jobs/${encodeURIComponent(trace)}/review`, review),
  stats: (signal?: AbortSignal) => request<Stats>("/api/stats", { signal }),
  agent: (signal?: AbortSignal) => request<AgentState>("/api/agent", { signal }),
  start: (mode: Mode, portals: Portal[]) => post<AgentState>("/api/agent/start", { mode, portals }),
  pause: () => post<AgentState>("/api/agent/pause"),
  resume: () => post<AgentState>("/api/agent/resume"),
  stop: () => post<AgentState>("/api/agent/stop"),
  setMode: (mode: Mode) => request<AgentState>("/api/agent/mode", { method: "PUT", body: JSON.stringify({ mode }) }),
  setRecency: (choice: RecencyChoice) =>
    request<AgentState>("/api/agent/recency", { method: "PUT", body: JSON.stringify(choice) }),
  gate: (response: "approve" | "reject", job_id?: number | null, answers?: Record<string, string>) =>
    post<AgentState>("/api/agent/gate", { response, job_id: job_id ?? null, answers: answers ?? null }),
  runs: (limit = 10, signal?: AbortSignal) => request<RunItem[]>(`/api/agent/runs?limit=${limit}`, { signal }),
  runBreakdown: (id: number, audit = false) => request<RunBreakdown>(`/api/agent/runs/${id}/breakdown${audit ? "?audit=true" : ""}`),
  jobs: (params: Record<string, string | number | boolean | undefined>, signal?: AbortSignal) => {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== "" && v !== false) q.set(k, String(v));
    });
    return request<JobList>(`/api/jobs?${q}`, { signal });
  },
  job: (id: number | string, signal?: AbortSignal) => request<JobDetail>(`/api/jobs/${id}`, { signal }),
  jobAction: (id: number, action: string, extra: Record<string, unknown> = {}) =>
    post<JobDetail>(`/api/jobs/${id}/action`, { action, ...extra }),
  reevaluate: (id: number, useAi: boolean) => post<JobDetail>(`/api/jobs/${id}/reevaluate?use_ai=${useAi}`),
  events: (limit = 40, signal?: AbortSignal) => request<EventItem[]>(`/api/events?limit=${limit}`, { signal }),
  runEvents: (id: number, stream: string, signal?: AbortSignal) =>
    request<EventItem[]>(`/api/events?run_id=${id}&stream=${stream}&limit=50`, {signal}),
  pendingQuestions: () => request<QA[]>("/api/questions/pending"),
  needsYou: (includeParked = false, signal?: AbortSignal) =>
    request<NeedsYouResponse>(`/api/needs-you${includeParked ? "?include_parked=true" : ""}`, { signal }),
  answerNeedsYou: (jobId: number, answers: { question: string; answer: string; scope: AnswerScope }[]) =>
    request<{ live: boolean; requeued: boolean; resume: string; resume_note: string; status: string }>(
      `/api/needs-you/${jobId}/answers`, { method: "POST", body: JSON.stringify({ answers }) }),
  saveAnswer: (question: string, answer: string, job_id?: number | null) =>
    post<MemoryItem & { requeued_jobs?: number[] }>("/api/answers/memory", { question, answer, job_id: job_id ?? null }),
  memory: () => request<MemoryItem[]>("/api/answers/memory"),
  updateMemory: (id: number, answer: string) =>
    request<MemoryItem & { requeued_jobs?: number[] }>(`/api/answers/memory/${id}`, { method: "PUT", body: JSON.stringify({ answer }) }),
  deleteMemory: (id: number) => request<{ ok: boolean }>(`/api/answers/memory/${id}`, { method: "DELETE" }),
  profile: (signal?: AbortSignal) => request<ProfileResponse>("/api/profile", { signal }),
  updateSettings: (body: Record<string, unknown>) =>
    request<{ ok: boolean }>("/api/profile/settings", { method: "PUT", body: JSON.stringify(body) }),
  resumes: () => request<Resume[]>("/api/resumes"),
  uploadResume: (form: FormData) => request<{ ok: boolean }>("/api/resumes", { method: "POST", body: form }),
  aiStatus: () => request<AIStatus>("/api/ai/status"),
};
