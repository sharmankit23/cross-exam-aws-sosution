// The Numbers view: for the people who use CrossExam (the AP team, the finance manager). Two kinds of number,
// kept apart: what HAPPENED in the chosen window (spend, decisions, papers read) and where things STAND now
// (open shipments, people waiting, the machines). Everything comes from the database through /numbers and
// /ops, so it matches the shipments view. Whoever runs the system has the CloudWatch dashboard as well.
import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type LedgerRow, type Numbers as NumbersData, type Ops, type Route } from "./api";
import { ROUTE_LABEL, STATUS_LABEL } from "./labels";
import { rupees } from "./money";

const WINDOWS = [
  { hours: 24, label: "Last day" },
  { hours: 168, label: "Last week" },
  { hours: 720, label: "Last 30 days" },
];
const ROUTES: Route[] = ["auto_approve", "investigate", "human_review", "wait"];
const AGENT_LABEL: Record<string, string> = {
  classifier: "Classifier (sorts the pages)",
  extractor: "Extractor (fills the forms)",
  "extractor (re-read)": "Extractor, re-read (medium model)",
  supervisor: "Supervisor",
  reconciler: "Reconciler",
  exception: "Exception analyst",
  resolver: "Resolver (proposes the fix)",
  embedder: "Embedder (similar past cases)",
};

/** 95 -> "2 min", 7200 -> "2 h", 200000 -> "2 days" */
function age(s: number | null): string {
  if (s === null) return "–";
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 172800) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}

// Model calls cost fractions of a cent: under a dollar, four decimals
const usd = (x: string | null) => (x === null ? "–" : `US$${Number(x).toFixed(Math.abs(Number(x)) < 1 ? 4 : 2)}`);
const share = (part: number, whole: number) => (whole > 0 ? Math.round((100 * part) / whole) : 0);

export function Numbers() {
  const [hours, setHours] = useState(() => {
    const h = Number(new URLSearchParams(window.location.search).get("hours"));
    return WINDOWS.some((w) => w.hours === h) ? h : 720;
  });
  const [n, setN] = useState<NumbersData | null>(null);
  const [ops, setOps] = useState<Ops | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [numbers, o] = await Promise.all([api.numbers(hours), api.ops()]);
      setN(numbers);
      setOps(o);
      setError(null);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "The API does not answer.");
    }
  }, [hours]);

  useEffect(() => {
    load();
    const t = setInterval(load, 30_000); // the machines' state changes by the minute
    return () => clearInterval(t);
  }, [load]);

  function pick(h: number) {
    setHours(h);
    window.history.replaceState(null, "", `?view=numbers&hours=${h}`); // a link to this view, this window
  }

  return (
    <section className="numbers" aria-label="Numbers">
      <div className="numbers-head">
        <h2>Numbers</h2>
        <div className="seg" role="group" aria-label="Time window">
          {WINDOWS.map((w) => (
            <button key={w.hours} className={w.hours === hours ? "on" : ""} onClick={() => pick(w.hours)}>
              {w.label}
            </button>
          ))}
        </div>
        <span className="muted">Refreshed every 30 s{ops ? ` · ${new Date(ops.at).toLocaleTimeString()}` : ""}</span>
      </div>
      {error && (
        <div className="banner" role="alert">
          {error}
        </div>
      )}
      {!n ? (
        <p className="muted">Loading…</p>
      ) : (
        <>
          <RightNow n={n} ops={ops} />
          <Automation n={n} />
          <Cost n={n} />
          <Reading n={n} />
        </>
      )}
    </section>
  );
}

function Tile({ value, label, note, tone }: { value: string; label: string; note?: string; tone?: string }) {
  return (
    <div className={`tile ${tone ?? ""}`}>
      <b>{value}</b>
      <span>{label}</span>
      {note && <small>{note}</small>}
    </div>
  );
}

function RightNow({ n, ops }: { n: NumbersData; ops: Ops | null }) {
  const now = n.now;
  return (
    <div className="card">
      <h3>Right now</h3>
      <div className="tiles">
        <Tile value={String(now.open)} label="shipments to decide" note={`oldest waiting ${age(now.oldest_open_s)}`} />
        <Tile
          value={String(now.proposals_waiting)}
          label="agent proposals waiting for a person"
          note={`oldest ${age(now.oldest_proposal_s)}`}
          tone={now.proposals_waiting ? "person" : ""}
        />
        {ops &&
          (["reader", "agent"] as const).map((p) => {
            const pool = ops.pools[p];
            const verdict = pool.verdict.split(":")[0];
            return (
              <Tile
                key={p}
                value={verdict}
                label={p === "reader" ? "reading papers" : "grouping and agents"}
                note={`${pool.waiting} waiting · ${pool.done_last_5_min} done in 5 min`}
                tone={verdict === "stuck" ? "bad" : verdict === "busy" ? "warn" : "ok"}
              />
            );
          })}
      </div>
      <table className="grid-table">
        <thead>
          <tr>
            <th>Shipments by route</th>
            {(["open", "approved", "rejected"] as const).map((st) => (
              <th key={st} className="num">
                {STATUS_LABEL[st]}
              </th>
            ))}
            <th className="num">All</th>
          </tr>
        </thead>
        <tbody>
          {ROUTES.filter((r) => n.now.by_route[r]).map((r) => {
            const row = n.now.by_route[r];
            return (
              <tr key={r}>
                <td>
                  <span className={`route r-${r}`}>{ROUTE_LABEL[r]}</span>
                </td>
                {(["open", "approved", "rejected"] as const).map((st) => (
                  <td key={st} className="num">
                    {row[st] ?? 0}
                  </td>
                ))}
                <td className="num">{Object.values(row).reduce((a, b) => a + b, 0)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Automation({ n }: { n: NumbersData }) {
  const a = n.automation;
  return (
    <div className="card">
      <h3>Who decided</h3>
      {a.decided === 0 ? (
        <p className="muted">No shipment was decided in this window.</p>
      ) : (
        <>
          <div className="tiles">
            <Tile
              value={`${a.automatic_pct}%`}
              label="decided automatically"
              note={`${a.by_system} by the system, ${a.by_people} by people`}
              tone="ok"
            />
            <Tile value={String(a.approved)} label="approved" note={`${rupees(a.approved_amount)} for payment`} />
            <Tile value={String(a.rejected)} label="rejected" />
          </div>
          <Bar
            parts={[
              { label: "the system", value: a.by_system, tone: "ok" },
              { label: "people", value: a.by_people, tone: "person" },
            ]}
          />
          <p className="muted">
            The system approves only a clean shipment within the automatic limit; everything else is a person's
            decision.
          </p>
        </>
      )}
    </div>
  );
}

function Cost({ n }: { n: NumbersData }) {
  const c = n.cost;
  const total = Number(c.total_usd);
  return (
    <div className="card">
      <h3>What the models cost</h3>
      <div className="tiles">
        <Tile value={usd(c.total_usd)} label="model spend" note={`${c.calls} calls${c.failed ? `, ${c.failed} failed` : ""}`} />
        <Tile value={usd(c.per_shipment_usd)} label="per shipment" note={`${c.shipments} shipments arrived`} />
        <Tile value={usd(c.per_paper_usd)} label="reading, per paper" note={`${c.papers} papers arrived`} />
      </div>
      <Bar
        parts={[
          { label: `reading ${usd(c.reading_usd)}`, value: Number(c.reading_usd), tone: "accent" },
          { label: `investigating ${usd(c.investigating_usd)}`, value: Number(c.investigating_usd), tone: "warn" },
        ]}
      />
      <div className="two">
        <Ledger title="By agent" rows={c.by_agent} total={total} label={(x) => AGENT_LABEL[x] ?? x} />
        <Ledger title="By model" rows={c.by_model} total={total} label={(x) => x} latency />
      </div>
      <p className="muted">
        Every model call is in the cost ledger, paid or failed. Per shipment and per paper are rough shares: the spend
        in the window over what arrived in it.
      </p>
    </div>
  );
}

function Ledger({
  title,
  rows,
  total,
  label,
  latency,
}: {
  title: string;
  rows: LedgerRow[];
  total: number;
  label: (name: string) => string;
  latency?: boolean;
}) {
  return (
    <table className="grid-table">
      <thead>
        <tr>
          <th>{title}</th>
          <th className="num">Calls</th>
          <th className="num">Spend</th>
          {latency && <th className="num" title="How long a call took: typical / slowest 5%">Time p50 / p95</th>}
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.name}>
            <td>
              {label(r.name)}
              <span className="meter" aria-hidden="true">
                <i style={{ width: `${share(Number(r.cost_usd), total)}%` }} />
              </span>
            </td>
            <td className="num">
              {r.calls}
              {r.failed > 0 && <small className="bad-text"> ({r.failed} failed)</small>}
            </td>
            <td className="num">{usd(r.cost_usd)}</td>
            {latency && (
              <td className="num">
                {r.p50_s} s / {r.p95_s} s
              </td>
            )}
          </tr>
        ))}
        {rows.length === 0 && (
          <tr>
            <td colSpan={latency ? 4 : 3} className="muted">
              No model calls in this window.
            </td>
          </tr>
        )}
      </tbody>
    </table>
  );
}

function Reading({ n }: { n: NumbersData }) {
  const r = n.reading;
  const byModel = r.papers - r.read_by_code;
  return (
    <div className="card">
      <h3>Reading quality</h3>
      <div className="tiles">
        <Tile value={String(r.papers)} label="papers read" note={`from ${r.files} files`} />
        <Tile value={String(r.read_by_code)} label="read by code" note="government JSON: no model, no doubt" />
        <Tile
          value={String(r.re_read)}
          label="read again by the medium model"
          note={`a check failed or the reader was unsure · the re-read was kept for ${r.re_read_kept}`}
          tone={r.re_read ? "warn" : ""}
        />
        <Tile
          value={String(r.low_confidence)}
          label="still unsure: a person checks"
          note={`the reading kept was below ${Math.round(r.confidence_min * 100)}% sure`}
          tone={r.low_confidence ? "person" : ""}
        />
        <Tile
          value={String(r.check_failed)}
          label="still failing a check: a person checks"
          tone={r.check_failed ? "person" : ""}
        />
        <Tile
          value={String(r.suspicious_files)}
          label="files with lines addressed to an AI"
          note="removed before any model read them"
          tone={r.suspicious_files ? "bad" : ""}
        />
        <Tile value={String(r.files_failed)} label="files that could not be read" tone={r.files_failed ? "bad" : ""} />
      </div>
      <Bar
        parts={[
          { label: "by code", value: r.read_by_code, tone: "ok" },
          { label: "by a model, sure", value: byModel - r.low_confidence, tone: "accent" },
          { label: "by a model, unsure", value: r.low_confidence, tone: "person" },
        ]}
      />
    </div>
  );
}

/** One horizontal bar split into labelled parts (widths are shares of the sum). */
function Bar({ parts }: { parts: { label: string; value: number; tone: string }[] }) {
  const sum = parts.reduce((a, p) => a + p.value, 0);
  if (sum <= 0) return null;
  return (
    <div className="bar">
      <div className="bar-track" role="img" aria-label={parts.map((p) => `${p.label}: ${p.value}`).join(", ")}>
        {parts
          .filter((p) => p.value > 0)
          .map((p) => (
            <i key={p.label} className={`t-${p.tone}`} style={{ width: `${(100 * p.value) / sum}%` }} />
          ))}
      </div>
      <div className="bar-legend">
        {parts.map((p) => (
          <span key={p.label}>
            <i className={`t-${p.tone}`} /> {p.label} ({share(p.value, sum)}%)
          </span>
        ))}
      </div>
    </div>
  );
}
