// Drop papers here. all of them go as ONE batch with a priority. The API answers at once;
// the reader Lambdas read the files, and this panel asks for the batch's progress until it is done.
import { useEffect, useRef, useState } from "react";
import { api, ApiError, type Batch, type Priority } from "./api";

const PRIORITY_HINT: Record<Priority, string> = {
  urgent: "read before anything else waiting",
  normal: "the usual",
  bulk: "month-end pile: read when nothing more urgent waits",
};

export function Upload({ user, onDone }: { user: string; onDone: () => void }) {
  const [priority, setPriority] = useState<Priority>("normal");
  const [name, setName] = useState("");
  const [batch, setBatch] = useState<Batch | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  const timer = useRef<number | null>(null);
  // The page passes a new onDone on every render; keep the latest in a ref so the timer is not restarted.
  const onDoneRef = useRef(onDone);
  onDoneRef.current = onDone;

  const busy = batch !== null && batch.status !== "done";

  // While a batch is being read, ask for its progress every 1.5 s.
  useEffect(() => {
    if (!batch || batch.status === "done") return;
    timer.current = window.setTimeout(async () => {
      try {
        const next = await api.batch(batch.id);
        setBatch(next);
        if (next.status === "done") onDoneRef.current();
      } catch (e) {
        setError(e instanceof ApiError ? e.message : String(e));
      }
    }, 1500);
    return () => {
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, [batch]);

  async function send(files: File[]) {
    if (!files.length || busy) return;
    setError(null);
    try {
      setBatch(await api.createBatch(files, name.trim(), priority, user));
      setName("");
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }

  const total = batch?.items?.length ?? 0;
  const k = batch?.counts;
  const done = k ? k.read + k.known + k.failed : 0;

  return (
    <section className="upload" aria-label="Upload papers">
      <div className="upload-opts">
        <label htmlFor="batch-name">
          Batch name
          <input id="batch-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. November month end" />
        </label>
        <label htmlFor="batch-priority">
          Priority
          <select id="batch-priority" value={priority} onChange={(e) => setPriority(e.target.value as Priority)}>
            <option value="urgent">Urgent</option>
            <option value="normal">Normal</option>
            <option value="bulk">Bulk</option>
          </select>
        </label>
        <span className="muted">{PRIORITY_HINT[priority]}</span>
      </div>

      <label
        className={`drop ${over ? "over" : ""} ${busy ? "busy" : ""}`}
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setOver(false);
          send(Array.from(e.dataTransfer.files));
        }}
      >
        <input
          id="upload-input"
          type="file"
          multiple
          accept=".pdf,.jpg,.jpeg,.png,.xlsx,.json"
          disabled={busy}
          onChange={(e) => {
            send(Array.from(e.target.files ?? []));
            e.target.value = "";
          }}
        />
        <strong>{busy ? "Reading this batch…" : "Drop supplier papers here, or click to choose"}</strong>
        <span>All files you drop together become one batch. You can keep working: the list updates when the batch is done.</span>
      </label>

      {error && <p className="error">{error}</p>}

      {batch && k && (
        <div className="upload-log">
          <div className="upload-sum">
            Batch {batch.id}
            {batch.name ? ` "${batch.name}"` : ""} · {batch.priority} · {statusWord(batch.status)} · {done} of {total} files
            {batch.model_calls > 0 && <> · {batch.model_calls} model calls, US${batch.cost_usd.toFixed(4)}</>}
          </div>
          <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={total} aria-valuenow={done}>
            <div className="p-read" style={{ width: pct(k.read + k.known, total) }} />
            <div className="p-failed" style={{ width: pct(k.failed, total) }} />
            <div className="p-reading" style={{ width: pct(k.reading, total) }} />
          </div>
          <div className="counts">
            <span>queued {k.queued}</span>
            <span>reading {k.reading}</span>
            <span>read {k.read}</span>
            <span>already known {k.known}</span>
            {k.failed > 0 && <span className="bad">failed {k.failed}</span>}
          </div>
          {batch.items && batch.items.some((i) => i.status === "failed") && (
            <ul>
              {batch.items
                .filter((i) => i.status === "failed")
                .map((i) => (
                  <li key={i.id} className="failed">
                    <span className="name">{i.name}</span>
                    <span className="what">{i.error}</span>
                  </li>
                ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

function pct(n: number, total: number): string {
  return total ? `${(100 * n) / total}%` : "0%";
}

function statusWord(s: Batch["status"]): string {
  return { queued: "waiting to be read", reading: "reading", grouping: "grouping into shipments", done: "done" }[s];
}
