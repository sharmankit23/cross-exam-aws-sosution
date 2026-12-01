// Everything the screen knows about the API: the shapes it returns and one function per call.
// Money arrives as a string ("1233582.00") and stays a string: the screen formats it, never adds it.

export type Route = "auto_approve" | "investigate" | "human_review" | "wait";
export type Status = "open" | "approved" | "rejected";

export interface Issue {
  code: string;
  severity: "block" | "info";
  detail: string;
}

export interface PackSummary {
  id: number;
  po_number: string | null;
  supplier: string;
  route: Route; // the route that counts (the match engine's, made stricter by an investigation)
  match_route: Route;
  status: Status;
  codes: string[];
  papers: number;
  billed: string;
  payable: string;
  debit_note: string;
}

export interface Paper {
  id: number;
  file_id: number;
  file: string;
  doc_type: string;
  pages: [number, number];
  read_by: string;
  needs_review: boolean;
  problems: string[];
  fields: Record<string, unknown>;
  confidence: number | null; // how sure the reading's model was (null: read by code)
  unclear_fields: string[];
  low_confidence: boolean; // below the gate: the pack goes to a person
}

export interface DecisionRow {
  id: number;
  decision: "approve" | "reject";
  amount: string;
  route_at_decision: string;
  codes_at_decision: string[];
  decided_by: string;
  note: string;
  decided_at: string;
}

export type Action = "pay_adjusted" | "pay_as_billed" | "wait_for_document" | "reject_invoice" | "ask_supplier";

/** What the agents found. Advice for a person; the route is what code allowed. */
export interface Finding {
  verdict?: { summary: string; recommended_action: Action; proposed_route: Route; reason: string };
  reconciler?: {
    papers_agree: boolean;
    summary: string;
    discrepancies: { field: string; paper_ids: number[]; values: string[]; comment: string }[];
    related_papers: { paper_id: number; why: string; pack_id: number | null; file: string }[];
  } | null;
  exception?: {
    cause: string;
    evidence: { source: string; fact: string }[];
    recommended_action: Action;
    supplier_message_points: string[];
    confidence: number;
  } | null;
  removed_from_tool_results?: string[];
  checked_by_code?: string[];
  agents?: Record<string, string | null>;
}

export interface Investigation {
  id: number;
  status: "queued" | "running" | "done" | "failed" | "stale";
  current: boolean;
  attempts: number;
  match_route: Route;
  proposed_route: string;
  route: string;
  route_reason: string;
  finding: Finding;
  error: string;
  cost_usd: string;
  queued_at: string;
  finished_at: string | null;
  trace_url: string | null; // the agents' run in X-Ray
}

/** The resolver agent's proposals, each waiting for a person. */
export interface PendingAction {
  name: "propose_fix" | "draft_supplier_email";
  args: Record<string, string>;
  description?: string;
}

export interface Resolution {
  id: number;
  status: "queued" | "running" | "waiting" | "resuming" | "done" | "failed" | "superseded";
  current: boolean;
  pending: PendingAction[];
  history: { action: string; proposed: Record<string, string>; args: Record<string, string>; decision: string; message: string; by: string; at: string }[];
  summary: string;
  error: string;
  attempts: number;
  trace_urls: string[]; // one per run (proposal, each resume)
}

export interface Email {
  id: number;
  to_address: string;
  subject: string;
  body: string;
  approved_by: string;
  created_at: string;
}

export interface UserRow {
  name: string;
  display: string;
  role: string;
  approve_limit: string | null;
}

export type Answer = { type: "approve" } | { type: "edit"; args: Record<string, string> } | { type: "reject"; message: string };

export interface PackDetail extends PackSummary {
  invoice_total: string;
  notes: string;
  issues: Issue[];
  documents: Paper[];
  decisions: DecisionRow[];
  investigation: Investigation | null;
  resolution: Resolution | null;
  emails: Email[];
  audit: AuditRow[]; // everything done or refused on this shipment, oldest first
}

export interface AuditRow {
  id: number;
  at: string;
  actor: string;
  actor_role: string;
  action: string;
  outcome: "done" | "refused";
  reason: string;
  object_type: string;
  object_id: number | null;
  details: Record<string, unknown>;
  request_id: string;
}

export interface Stats {
  files: number;
  papers: number;
  packs: number;
  by_route: Record<string, number>;
  by_status: Record<string, number>;
  billed: string;
  payable: string;
  debit_notes: string;
  approved_for_payment: string;
  reading_cost_usd: string;
  ready_to_export: number;
}

/** One agent or model in the cost ledger (GET /numbers). p50_s / p95_s: by model only. */
export interface LedgerRow {
  name: string;
  calls: number;
  failed: number;
  cost_usd: string;
  p50_s?: number;
  p95_s?: number;
}

/** GET /numbers?hours=: what happened in the window, and where things stand now. */
export interface Numbers {
  window: { hours: number; since: string };
  now: {
    shipments: number;
    open: number;
    oldest_open_s: number | null;
    by_route: Record<string, Record<string, number>>;
    proposals_waiting: number;
    oldest_proposal_s: number | null;
  };
  automation: {
    decided: number;
    by_system: number;
    by_people: number;
    approved: number;
    rejected: number;
    automatic_pct: number | null;
    approved_amount: string;
  };
  cost: {
    total_usd: string;
    calls: number;
    failed: number;
    reading_usd: string;
    investigating_usd: string;
    per_shipment_usd: string | null;
    shipments: number;
    per_paper_usd: string | null;
    papers: number;
    by_agent: LedgerRow[];
    by_model: LedgerRow[];
  };
  reading: {
    files: number;
    files_failed: number;
    papers: number;
    read_by_code: number;
    re_read: number;
    re_read_kept: number;
    low_confidence: number;
    check_failed: number;
    suspicious_files: number;
    confidence_min: number;
  };
}

/** One pool in GET /ops: is it stuck, or just busy? */
export interface Pool {
  verdict: string; // idle | busy | stuck: ...
  waiting: number;
  oldest_waiting_s: number | null;
  done_last_5_min: number;
}

export interface Ops {
  at: string;
  pools: Record<"reader" | "agent", Pool>;
  people: { proposals_waiting: number; oldest_waiting_s: number | null; packs_to_decide: number };
}

/** One export to the ERP and the file it made. */
export interface ExportRow {
  id: number;
  created_by: string;
  created_at: string;
  rows: number;
  total: string;
  filename: string;
  sha256: string;
}

export type Priority = "urgent" | "normal" | "bulk";
export type ItemStatus = "queued" | "reading" | "read" | "known" | "failed";

export interface BatchItem {
  id: number;
  name: string;
  status: ItemStatus;
  file_id: number | null;
  papers: number;
  model_calls: number;
  cost_usd: number;
  error: string;
}

export interface Batch {
  id: number;
  name: string;
  priority: Priority;
  created_by: string;
  status: "queued" | "reading" | "grouping" | "done";
  created_at: string;
  finished_at: string | null;
  regroup_ms: number | null;
  counts: Record<ItemStatus, number>;
  model_calls: number;
  cost_usd: number;
  items?: BatchItem[];
}

/** An error the API explained (409, 422, ...): `message` is its `detail`, ready to show. */
export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api${path}`, init);
  if (!r.ok) {
    let detail = `${r.status} ${r.statusText}`;
    try {
      const body = await r.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      /* not JSON: keep the status line */
    }
    throw new ApiError(r.status, detail);
  }
  return r.json() as Promise<T>;
}

export const api = {
  packs: () => call<PackSummary[]>("/packs"),
  pack: (id: number) => call<PackDetail>(`/packs/${id}`),
  stats: () => call<Stats>("/stats"),
  numbers: (hours: number) => call<Numbers>(`/numbers?hours=${hours}`),
  ops: () => call<Ops>("/ops"),
  /** All files as one batch. The API answers at once (202); Lambdas read them. */
  createBatch: (files: File[], name: string, priority: Priority, user: string) => {
    const form = new FormData();
    files.forEach((f) => form.append("files", f));
    form.append("name", name);
    form.append("priority", priority);
    return call<Batch>("/batches", { method: "POST", body: form, headers: { "X-User": user } });
  },
  batch: (id: number) => call<Batch>(`/batches/${id}`),
  batches: () => call<Batch[]>("/batches"),
  decide: (id: number, decision: "approve" | "reject", note: string, user: string) =>
    call<DecisionRow>(`/packs/${id}/decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-User": user },
      body: JSON.stringify({ decision, note }),
    }),
  /** Ask the agents to investigate this shipment now (202; they work in the background). */
  investigate: (id: number) => call<Investigation>(`/packs/${id}/investigate`, { method: "POST" }),
  /** The resolver agent proposes a fix and a supplier email (they wait for a person). */
  resolve: (id: number) => call<Resolution>(`/packs/${id}/resolve`, { method: "POST" }),
  answer: (resolutionId: number, answers: Answer[], user: string) =>
    call<Resolution>(`/resolutions/${resolutionId}/answer`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-User": user },
      body: JSON.stringify({ answers }),
    }),
  users: () => call<UserRow[]>("/users"),
  exports: () => call<ExportRow[]>("/exports"),
  exportNow: (user: string) =>
    call<{ export: ExportRow | null; lines: { held: string }[] }>("/exports", { method: "POST", headers: { "X-User": user } }),
  exportFileUrl: (id: number) => `/api/exports/${id}/file`,
  originalUrl: (fileId: number) => `/api/files/${fileId}/original`,
};
