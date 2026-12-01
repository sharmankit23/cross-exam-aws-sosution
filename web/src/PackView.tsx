// One shipment: what is wrong, what to pay, the papers (original next to what was read), and the
// decision. The screen only shows and asks; every rule is enforced by the API (409 / 422 come back
// as a message under the buttons).
import { useEffect, useState } from "react";
import { api, ApiError, type Action, type Answer, type AuditRow, type Investigation, type PackDetail, type Paper, type PendingAction } from "./api";
import { DOC_LABEL, inFormOrder, ROUTE_HINT, ROUTE_LABEL } from "./labels";
import { isZero, rupees } from "./money";

interface Props {
  pack: PackDetail;
  user: string;
  onDecided: () => void;
}

export function PackView({ pack, user, onDecided }: Props) {
  const [paper, setPaper] = useState<Paper | null>(pack.documents[0] ?? null);
  // A different shipment opens on its first paper; reloading the same one keeps the paper you were on.
  useEffect(() => setPaper(pack.documents[0] ?? null), [pack.id]);

  const blocking = pack.issues.filter((i) => i.severity === "block");
  const info = pack.issues.filter((i) => i.severity === "info");

  return (
    <article className="packview">
      <header className="pv-head">
        <div>
          <h2>{pack.po_number ?? "No PO"}</h2>
          <div className="supplier">{pack.supplier}</div>
        </div>
        <div className="pv-tags">
          <span className={`route r-${pack.route}`}>{ROUTE_LABEL[pack.route]}</span>
          <span className={`status s-${pack.status}`}>{pack.status}</span>
        </div>
      </header>
      <p className="hint">
        {pack.route !== pack.match_route
          ? `The agents investigated it (below); the match engine said "${ROUTE_LABEL[pack.match_route]}". ${
              pack.route === "wait" ? "It waits for a missing paper." : "A person decides, with their finding."
            }`
          : ROUTE_HINT[pack.route]}
      </p>

      <dl className="money">
        <div>
          <dt>Supplier asks</dt>
          <dd>{rupees(pack.billed)}</dd>
          {!isZero(pack.notes) && <small>invoice {rupees(pack.invoice_total)}, notes {rupees(pack.notes)}</small>}
        </div>
        <div className="pay">
          <dt>We owe</dt>
          <dd>{rupees(pack.payable)}</dd>
        </div>
        <div className={isZero(pack.debit_note) ? "" : "claim"}>
          <dt>Debit note</dt>
          <dd>{rupees(pack.debit_note)}</dd>
          {!isZero(pack.debit_note) && <small>claim this back from the supplier</small>}
        </div>
      </dl>

      <section>
        <h3>Issues</h3>
        {pack.issues.length === 0 ? (
          <p className="ok-line">None. Order, receipt and papers agree.</p>
        ) : (
          <ul className="issues">
            {[...blocking, ...info].map((i, n) => (
              <li key={n} className={i.severity}>
                <code>{i.code}</code>
                <span>{i.detail}</span>
              </li>
            ))}
          </ul>
        )}
      </section>

      {(pack.investigation || (pack.match_route === "investigate" && pack.status === "open")) && (
        <InvestigationView pack={pack} onChanged={onDecided} />
      )}

      {(pack.resolution || pack.emails.length > 0 || pack.investigation?.status === "done") && (
        <ResolutionView pack={pack} user={user} onChanged={onDecided} />
      )}

      <section>
        <h3>Papers ({pack.documents.length})</h3>
        <div className="papers">
          <ul className="paper-list">
            {pack.documents.map((d) => (
              <li key={d.id}>
                <button className={paper?.id === d.id ? "on" : ""} onClick={() => setPaper(d)}>
                  <span className="dt">{DOC_LABEL[d.doc_type] ?? d.doc_type}</span>
                  <span className="fn">
                    {d.file}
                    {d.pages[1] > 1 || d.pages[0] > 1 ? ` · p${d.pages[0]}–${d.pages[1]}` : ""}
                  </span>
                  <span className="rb">
                    {d.read_by}
                    {d.confidence !== null && ` · ${Math.round(d.confidence * 100)}% sure`}
                    {d.needs_review && " · needs review"}
                    {d.low_confidence && " · unsure"}
                  </span>
                </button>
              </li>
            ))}
          </ul>
          {paper && <PaperView paper={paper} />}
        </div>
      </section>

      {pack.decisions.length > 0 && (
        <section>
          <h3>Decision</h3>
          <ul className="decisions">
            {pack.decisions.map((d) => (
              <li key={d.id}>
                <strong>{d.decision === "approve" ? `Approved ${rupees(d.amount)}` : "Rejected"}</strong>{" "}
                by {d.decided_by}, {new Date(d.decided_at).toLocaleString()}
                {d.note && <blockquote>{d.note}</blockquote>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {pack.status === "open" && <DecisionForm pack={pack} user={user} onDecided={onDecided} />}

      {pack.audit.length > 0 && <AuditTrail rows={pack.audit} />}
    </article>
  );
}

// The audit log for this shipment. Refused attempts are shown too: who tried, and why not.
const AUDIT_LABEL: Record<string, string> = {
  "pack.approve": "Approve",
  "pack.reject": "Reject",
  "pack.route": "Route set by code",
  "resolution.answer": "Answer to the agent",
  "email.queue": "Supplier email to outbox",
};

function AuditTrail({ rows }: { rows: AuditRow[] }) {
  return (
    <section>
      <h3>Audit trail</h3>
      <ol className="audit">
        {rows.map((a) => (
          <li key={a.id} className={a.outcome}>
            <span className="when">{new Date(a.at).toLocaleString()}</span>
            <span className="what">
              {AUDIT_LABEL[a.action] ?? a.action}
              {a.outcome === "refused" && <span className="tag">refused</span>}
            </span>
            <span className="who">{a.actor_role ? `${a.actor} · ${a.actor_role.replace("_", " ")}` : a.actor}</span>
            {a.reason && <span className="why">{a.reason}</span>}
          </li>
        ))}
      </ol>
    </section>
  );
}

const ACTION_LABEL: Record<Action, string> = {
  pay_adjusted: "Pay the adjusted amount, claim the rest by debit note",
  pay_as_billed: "Pay as billed",
  wait_for_document: "Wait for a missing paper",
  reject_invoice: "Reject the invoice",
  ask_supplier: "Ask the supplier",
};

// What the agents found. Advice for the person deciding: the money above is the match
// engine's, and the route is what code allowed (an agent can only make it stricter).
function InvestigationView({ pack, onChanged }: { pack: PackDetail; onChanged: () => void }) {
  const inv: Investigation | null = pack.investigation;
  const [error, setError] = useState<string | null>(null);
  const busy = inv !== null && (inv.status === "queued" || inv.status === "running");

  // While the agents work, look again every 3 s.
  useEffect(() => {
    if (!busy) return;
    const t = setTimeout(onChanged, 3000);
    return () => clearTimeout(t);
  }, [busy, inv?.status, onChanged]);

  async function ask() {
    setError(null);
    try {
      await api.investigate(pack.id);
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }

  const f = inv?.finding ?? {};
  // A failed investigation may be asked again (its cause may be fixed); a done one stays, for this version.
  const canAsk = pack.status === "open" && pack.match_route === "investigate"
    && (!inv || !inv.current || inv.status === "failed");
  return (
    <section className="investigation">
      <h3>What the agents found</h3>
      {!inv && <p className="muted">Not investigated yet.</p>}
      {inv && !inv.current && <p className="muted">This investigation was about an earlier version of the shipment.</p>}
      {busy && <p className="muted">The agents are working on it ({inv?.status})…</p>}
      {inv?.status === "failed" && <p className="error">The investigation failed: {inv.error}. A person decides without it.</p>}
      {inv?.status === "done" && f.verdict && (
        <>
          <p className="verdict">{f.verdict.summary}</p>
          <dl className="inv-facts">
            <div>
              <dt>Recommended</dt>
              <dd>{ACTION_LABEL[f.verdict.recommended_action]}</dd>
            </div>
            <div>
              <dt>Route</dt>
              <dd>
                match engine <code>{inv.match_route}</code> · agents proposed <code>{inv.proposed_route}</code> · code
                allowed <code>{inv.route}</code>
                <small>{inv.route_reason}</small>
              </dd>
            </div>
          </dl>
          {f.exception && (
            <details open>
              <summary>
                Cause and evidence (confidence {Math.round(f.exception.confidence * 100)}%)
              </summary>
              <p>{f.exception.cause}</p>
              <ul className="evidence">
                {f.exception.evidence.map((e, i) => (
                  <li key={i}>
                    <span className="src">{e.source}</span> {e.fact}
                  </li>
                ))}
              </ul>
              {f.exception.supplier_message_points.length > 0 && (
                <>
                  <div className="pv-label">What to tell the supplier</div>
                  <ul>
                    {f.exception.supplier_message_points.map((m, i) => (
                      <li key={i}>{m}</li>
                    ))}
                  </ul>
                </>
              )}
            </details>
          )}
          {f.reconciler && (
            <details>
              <summary>Do the papers agree? {f.reconciler.papers_agree ? "Yes" : "No"}</summary>
              <p>{f.reconciler.summary}</p>
              <ul className="evidence">
                {f.reconciler.discrepancies.map((d, i) => (
                  <li key={i}>
                    <span className="src">{d.field}</span> papers {d.paper_ids.join(", ")}: {d.values.join(" / ")}
                    {d.comment && <small> {d.comment}</small>}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {[...(f.checked_by_code ?? []), ...(f.removed_from_tool_results ?? []).map((r) => `removed: ${r}`)].length > 0 && (
            <ul className="problems">
              {[...(f.checked_by_code ?? []), ...(f.removed_from_tool_results ?? []).map((r) => `removed from a tool result: ${r}`)].map(
                (n, i) => <li key={i}>{n}</li>,
              )}
            </ul>
          )}
          <p className="muted small">
            {Object.entries(f.agents ?? {})
              .filter(([, m]) => m)
              .map(([a, m]) => `${a}: ${m}`)
              .join(" · ")}{" "}
            · US${inv.cost_usd} · advice only: amounts above are the match engine's
            {inv.trace_url && (
              <>
                {" · "}
                <a href={inv.trace_url} target="_blank" rel="noreferrer" title="Every agent, tool and model call of this investigation, timed (X-Ray)">
                  trace
                </a>
              </>
            )}
          </p>
        </>
      )}
      {canAsk && !busy && (
        <button onClick={ask}>{inv ? "Investigate again" : "Ask the agents to investigate"}</button>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

// What the resolver agent proposes. Each action waits for a person: approve it as it is,
// change it (that is an "edit"), or reject it with a reason. Approving a proposed payment IS the
// decision on the shipment, with your role's limit (an AP executive approves up to ₹5,00,000).
function ResolutionView({ pack, user, onChanged }: { pack: PackDetail; user: string; onChanged: () => void }) {
  const res = pack.resolution;
  const [edits, setEdits] = useState<Record<string, string>[]>([]);
  const [rejects, setRejects] = useState<(string | null)[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const busy = res !== null && ["queued", "running", "resuming"].includes(res.status);

  // A new set of waiting actions starts from what the agent proposed.
  useEffect(() => {
    setEdits((res?.pending ?? []).map((a) => ({ ...a.args })));
    setRejects((res?.pending ?? []).map(() => null));
    setError(null);
  }, [res?.id, res?.status, res?.pending.length]);

  // While the agent works, look again every 3 s.
  useEffect(() => {
    if (!busy) return;
    const t = setTimeout(onChanged, 3000);
    return () => clearTimeout(t);
  }, [busy, res?.status, onChanged]);

  async function ask() {
    setError(null);
    try {
      await api.resolve(pack.id);
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }

  async function send() {
    if (!res) return;
    const answers: Answer[] = res.pending.map((a, i) => {
      const why = rejects[i];
      if (why !== null && why !== undefined) return { type: "reject", message: why };
      const changed = Object.keys(a.args).some((k) => edits[i]?.[k] !== a.args[k]);
      return changed ? { type: "edit", args: edits[i] } : { type: "approve" };
    });
    setSending(true);
    setError(null);
    try {
      await api.answer(res.id, answers, user);
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSending(false);
    }
  }

  const inv = pack.investigation;
  const canAsk = pack.status === "open" && inv?.status === "done" && inv.current && (!res || !res.current);
  return (
    <section className="investigation resolution">
      <h3>What the agent proposes</h3>
      {!res && <p className="muted">No proposal yet.</p>}
      {busy && <p className="muted">The agent is working on it ({res?.status})…</p>}
      {res?.status === "failed" && <p className="error">The agent failed: {res.error}. Decide below without it.</p>}
      {res?.status === "superseded" && <p className="muted">A person decided the shipment directly; this proposal was closed.</p>}

      {res?.status === "waiting" &&
        res.pending.map((a, i) => (
          <ActionCard
            key={`${res.id}-${i}`}
            action={a}
            pack={pack}
            args={edits[i] ?? a.args}
            onArgs={(v) => setEdits(edits.map((e, j) => (j === i ? v : e)))}
            reject={rejects[i] ?? null}
            onReject={(v) => setRejects(rejects.map((r, j) => (j === i ? v : r)))}
          />
        ))}
      {res?.status === "waiting" && (
        <div className="buttons">
          <button className="approve" disabled={sending || !user} onClick={send}>
            Send my answer{res.pending.length > 1 ? "s" : ""}
          </button>
          {!user && <span className="error">Choose who you are at the top first.</span>}
        </div>
      )}

      {res && res.history.length > 0 && (
        <ul className="evidence history">
          {res.history.map((h, i) => (
            <li key={i}>
              <span className="src">{h.action}</span>{" "}
              {h.decision === "approve" ? "approved" : h.decision === "edit" ? "changed and approved" : "rejected"} by {h.by},{" "}
              {new Date(h.at).toLocaleString()}
              {h.message && <small> “{h.message}”</small>}
            </li>
          ))}
        </ul>
      )}
      {res?.status === "done" && res.summary && <p className="muted">Agent: {res.summary}</p>}
      {res && res.trace_urls.length > 0 && (
        <p className="muted small">
          Agent runs (step by step, X-Ray):{" "}
          {res.trace_urls.map((u, i) => (
            <span key={u}>
              {i > 0 && " · "}
              <a href={u} target="_blank" rel="noreferrer">
                {i === 0 ? "proposal" : `resume ${i}`}
              </a>
            </span>
          ))}
        </p>
      )}

      {pack.emails.map((e) => (
        <details key={e.id} className="email">
          <summary>
            Outbox: “{e.subject}” to {e.to_address}, approved by {e.approved_by}
          </summary>
          <pre>{e.body}</pre>
        </details>
      ))}

      {canAsk && !busy && <button onClick={ask}>{res ? "Ask for a new proposal" : "Ask the agent for a proposal"}</button>}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

function ActionCard(props: {
  action: PendingAction;
  pack: PackDetail;
  args: Record<string, string>;
  onArgs: (v: Record<string, string>) => void;
  reject: string | null;
  onReject: (v: string | null) => void;
}) {
  const { action, pack, args, onArgs, reject, onReject } = props;
  const set = (k: string, v: string) => onArgs({ ...args, [k]: v });
  const paying = action.name === "propose_fix" && ["pay_adjusted", "pay_as_billed"].includes(args.action);
  return (
    <div className={`action-card${reject !== null ? " rejected" : ""}`}>
      {action.name === "propose_fix" ? (
        <>
          <div className="pv-label">Proposed decision</div>
          <select value={args.action} onChange={(e) => set("action", e.target.value)}>
            {Object.entries(ACTION_LABEL).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
          <textarea rows={3} value={args.note ?? ""} onChange={(e) => set("note", e.target.value)} />
          <small className="muted">
            {paying
              ? `Approving this approves paying ${rupees(pack.payable)} (the match engine's amount): your role's limit applies.`
              : args.action === "reject_invoice"
                ? "Approving this rejects the shipment's invoice."
                : "Approving this records the next step; the shipment stays open."}
          </small>
        </>
      ) : (
        <>
          <div className="pv-label">Email to the supplier (the address comes from master data)</div>
          <input value={args.subject ?? ""} onChange={(e) => set("subject", e.target.value)} />
          <textarea rows={9} value={args.body ?? ""} onChange={(e) => set("body", e.target.value)} />
        </>
      )}
      <label className="reject-line">
        <input type="checkbox" checked={reject !== null} onChange={(e) => onReject(e.target.checked ? "" : null)} /> Reject
        {reject !== null && (
          <input className="why" placeholder="why (the agent is told)" value={reject} onChange={(e) => onReject(e.target.value)} />
        )}
      </label>
    </div>
  );
}

// The original paper on the left, what was read from it on the right.
function PaperView({ paper }: { paper: Paper }) {
  const url = api.originalUrl(paper.file_id);
  const ext = paper.file.toLowerCase().split(".").pop() ?? "";
  const [text, setText] = useState<string | null>(null);

  useEffect(() => {
    setText(null);
    if (ext === "json") fetch(url).then((r) => r.text()).then(setText).catch(() => setText("(could not load)"));
  }, [url, ext]);

  return (
    <div className="paper-view">
      <div className="original">
        <div className="pv-label">
          Original · <a href={url} target="_blank" rel="noreferrer">open in a new tab</a>
        </div>
        {ext === "pdf" && <iframe title={paper.file} src={`${url}#page=${paper.pages[0]}`} />}
        {["jpg", "jpeg", "png"].includes(ext) && <img src={url} alt={paper.file} />}
        {ext === "json" && <pre>{text ?? "loading…"}</pre>}
        {ext === "xlsx" && <p className="muted">An Excel sheet cannot be shown in the browser: open it from the link above.</p>}
      </div>
      <div className="read">
        <div className="pv-label">
          What was read{paper.read_by === "code" ? " (by code)" : ""}
          {paper.confidence !== null && ` · the reader was ${Math.round(paper.confidence * 100)}% sure`}
        </div>
        {paper.low_confidence && (
          <p className="problems">
            The reader was unsure of this paper: a person checks it against the original
            {paper.unclear_fields.length > 0 && ` (unclear: ${paper.unclear_fields.join(", ")})`}.
          </p>
        )}
        {!paper.low_confidence && paper.unclear_fields.length > 0 && (
          <p className="muted">Not clearly readable: {paper.unclear_fields.join(", ")}</p>
        )}
        {paper.problems.length > 0 && (
          <ul className="problems">
            {paper.problems.map((p, i) => (
              <li key={i}>{p}</li>
            ))}
          </ul>
        )}
        <Fields fields={paper.fields} />
      </div>
    </div>
  );
}

function Fields({ fields }: { fields: Record<string, unknown> }) {
  const all = inFormOrder(Object.entries(fields));
  const plain = all.filter(([, v]) => !Array.isArray(v));
  const lists = all.filter(([, v]) => Array.isArray(v)) as [string, Record<string, unknown>[]][];
  return (
    <>
      <table className="fields">
        <tbody>
          {plain.map(([k, v]) => (
            <tr key={k}>
              <th>{k.replace(/_/g, " ")}</th>
              <td>{v === "" || v === null ? <span className="muted">not printed</span> : String(v)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {lists.map(([k, rows]) =>
        rows.length ? (
          <div className="lines" key={k}>
            <div className="pv-label">{k}</div>
            <div className="lines-scroll">
              <table className="fields lines-table">
                <thead>
                  <tr>
                    {inFormOrder(Object.entries(rows[0])).map(([c]) => (
                      <th key={c}>{c.replace(/_/g, " ")}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r, i) => (
                    <tr key={i}>
                      {inFormOrder(Object.entries(r)).map(([c, v]) => (
                        <td key={c}>{String(v)}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null,
      )}
    </>
  );
}

function DecisionForm({ pack, user, onDecided }: Props) {
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const waiting = pack.route === "wait";
  const needsReason = pack.route !== "auto_approve";

  async function send(decision: "approve" | "reject") {
    setSending(true);
    setError(null);
    try {
      await api.decide(pack.id, decision, note, user);
      setNote("");
      onDecided();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSending(false);
    }
  }

  return (
    <section className="decide">
      <h3>Your decision</h3>
      <label htmlFor="decision-note">
        Reason {needsReason ? "(required: this shipment has issues)" : "(optional for a clean shipment, required to reject)"}
      </label>
      <textarea
        id="decision-note"
        rows={3}
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder={
          pack.debit_note && !isZero(pack.debit_note)
            ? `e.g. Pay ${rupees(pack.payable)}; raise a debit note of ${rupees(pack.debit_note)}.`
            : "Why you approve or reject it"
        }
      />
      <div className="buttons">
        <button className="approve" disabled={sending || waiting || !user} onClick={() => send("approve")}>
          Approve {rupees(pack.payable)}
        </button>
        <button className="reject" disabled={sending || !user} onClick={() => send("reject")}>
          Reject
        </button>
      </div>
      {!user && <p className="error">Enter your name at the top first: every decision records who made it.</p>}
      {waiting && <p className="muted">It cannot be approved while it is waiting for papers or goods.</p>}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}
