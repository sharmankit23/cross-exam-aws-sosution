// The page: who you are and the totals on top, papers in, shipments on the left, one shipment on
// the right. All data comes from the API; after an upload or a decision the page asks again.
import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type PackDetail, type PackSummary, type Stats, type UserRow } from "./api";
import { rupees } from "./money";
import { PackList, type Filter } from "./PackList";
import { PackView } from "./PackView";
import { Upload } from "./Upload";
import { Exports } from "./Exports";
import { Numbers } from "./Numbers";

const USER_KEY = "crossexam.user";
type View = "shipments" | "numbers";

/** The view is in the address (?view=numbers), so a link opens the same view. */
function viewFromAddress(): View {
  return new URLSearchParams(window.location.search).get("view") === "numbers" ? "numbers" : "shipments";
}

function savedUser(): string {
  try {
    return localStorage.getItem(USER_KEY) ?? "";
  } catch {
    return "";
  }
}

export default function App() {
  const [packs, setPacks] = useState<PackSummary[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [filter, setFilter] = useState<Filter>("open");
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<PackDetail | null>(null);
  const [user, setUser] = useState(savedUser);
  const [users, setUsers] = useState<UserRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<View>(viewFromAddress);

  const refresh = useCallback(async () => {
    try {
      const [p, s] = await Promise.all([api.packs(), api.stats()]);
      setPacks(p);
      setStats(s);
      setError(null);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "The API does not answer. Is it running? (.\\run.ps1 up)");
    }
  }, []);

  const openPack = useCallback(async (id: number) => {
    setSelected(id);
    // The open shipment is in the address (?pack=3): a link to it can be sent to a colleague.
    window.history.replaceState(null, "", `?pack=${id}`);
    try {
      setDetail(await api.pack(id));
    } catch (e) {
      setDetail(null);
      setError(e instanceof ApiError ? e.message : String(e));
    }
  }, []);

  // Who may decide comes from the API (roles live in the database, not in the browser).
  useEffect(() => {
    api.users().then(setUsers).catch(() => setUsers([]));
  }, []);

  useEffect(() => {
    refresh();
    const linked = Number(new URLSearchParams(window.location.search).get("pack"));
    if (linked > 0) {
      setFilter("all"); // a linked shipment may already be decided
      openPack(linked);
    }
  }, [refresh, openPack]);

  function changeUser(v: string) {
    setUser(v);
    try {
      localStorage.setItem(USER_KEY, v);
    } catch {
      /* private window: it just will not be remembered */
    }
  }

  async function afterDecision() {
    await refresh();
    if (selected !== null) await openPack(selected);
  }

  function showView(v: View) {
    setView(v);
    window.history.replaceState(null, "", v === "numbers" ? "?view=numbers" : selected ? `?pack=${selected}` : "?");
    if (v === "shipments") refresh();
  }

  const open = stats?.by_status.open ?? 0;

  return (
    <div className="app">
      <header className="top">
        <div className="brand">
          <h1>CrossExam</h1>
          <span>Supplier papers, cross-examined</span>
        </div>
        <nav className="seg" aria-label="View">
          <button className={view === "shipments" ? "on" : ""} onClick={() => showView("shipments")}>
            Shipments
          </button>
          <button className={view === "numbers" ? "on" : ""} onClick={() => showView("numbers")}>
            Numbers
          </button>
        </nav>
        <div className="totals" aria-label="Totals">
          <div>
            <b>{open}</b> to decide
          </div>
          <div>
            <b>{stats ? rupees(stats.payable) : "–"}</b> owed in all shipments
          </div>
          <div>
            <b>{stats ? rupees(stats.debit_notes) : "–"}</b> to claim back
          </div>
          <div>
            <b>{stats ? rupees(stats.approved_for_payment) : "–"}</b> approved for payment
          </div>
        </div>
        <label className="who" htmlFor="user">
          Deciding as
          <select id="user" value={user} onChange={(e) => changeUser(e.target.value)}>
            <option value="">choose who you are</option>
            {users.map((u) => (
              <option key={u.name} value={u.name}>
                {u.display}
                {u.approve_limit ? `, approves up to ${rupees(u.approve_limit)}` : ", approves any amount"}
              </option>
            ))}
          </select>
        </label>
      </header>

      {error && (
        <div className="banner" role="alert">
          {error}
        </div>
      )}

      {view === "numbers" ? (
        <Numbers />
      ) : (
        <>
          <Upload
            user={user.trim()}
            onDone={async () => {
              await refresh();
              if (selected !== null) await openPack(selected);
            }}
          />

          <Exports ready={stats?.ready_to_export ?? 0} user={user.trim()} onExported={refresh} />

          <main className="work">
            <PackList packs={packs} filter={filter} onFilter={setFilter} selected={selected} onSelect={openPack} />
            <div className="detail">
              {detail ? (
                <PackView pack={detail} user={user.trim()} onDecided={afterDecision} />
              ) : (
                <div className="placeholder">
                  <h2>Pick a shipment</h2>
                  <p>
                    The list shows every shipment that needs a decision, most serious first. Open one to see what is wrong,
                    what we owe, and the papers side by side with what was read from them.
                  </p>
                  {stats && (
                    <p className="muted">
                      {stats.files} files · {stats.papers} papers · {stats.packs} shipments · reading cost so far US$
                      {stats.reading_cost_usd}
                    </p>
                  )}
                </div>
              )}
            </div>
          </main>
        </>
      )}
    </div>
  );
}
