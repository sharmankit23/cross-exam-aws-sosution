// Send approved payments to the ERP. Plain code on the server, each invoice exactly once;
// only a finance manager may press the button (the API answers 403 for anyone else).
import { useEffect, useState } from "react";
import { api, ApiError, type ExportRow } from "./api";
import { rupees } from "./money";

export function Exports({ ready, user, onExported }: { ready: number; user: string; onExported: () => void }) {
  const [list, setList] = useState<ExportRow[]>([]);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);

  useEffect(() => {
    api.exports().then(setList).catch(() => setList([]));
  }, [ready]);

  async function go() {
    setSending(true);
    setError(null);
    setMessage(null);
    try {
      const r = await api.exportNow(user);
      const held = r.lines.filter((l) => l.held).length;
      setMessage(
        r.export
          ? `Exported ${r.export.rows} invoice(s), ${rupees(r.export.total)}${held ? `; ${held} held back` : ""}.`
          : "Nothing to export.",
      );
      onExported();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally {
      setSending(false);
    }
  }

  return (
    <section className="exports">
      <div className="exports-head">
        <strong>ERP export</strong>
        <span className="muted">
          {ready} approved payment{ready === 1 ? "" : "s"} ready · each invoice is exported once, ever
        </span>
        <button disabled={sending || !user || ready === 0} onClick={go}>
          Export to ERP
        </button>
        {ready === 0 && <span className="muted">(nothing approved since the last export)</span>}
        {ready > 0 && !user && <span className="muted">(choose who you are at the top first)</span>}
        {message && <span className="ok-line">{message}</span>}
        {error && (
          <span className="error" role="alert">
            {error}
          </span>
        )}
      </div>
      {list.length > 0 && (
        <ul className="exports-list">
          {list.slice(0, 5).map((e) => (
            <li key={e.id}>
              <a href={api.exportFileUrl(e.id)}>{e.filename}</a> · {e.rows} invoice(s) · {rupees(e.total)} · by{" "}
              {e.created_by}, {new Date(e.created_at).toLocaleString()}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
