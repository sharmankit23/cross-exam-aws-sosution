// The shipments, newest problems first within each filter. Click one to open it.
import type { PackSummary, Status } from "./api";
import { ROUTE_LABEL } from "./labels";
import { rupees } from "./money";

export type Filter = Status | "all";

const FILTERS: { key: Filter; label: string }[] = [
  { key: "open", label: "Needs a decision" },
  { key: "approved", label: "Approved" },
  { key: "rejected", label: "Rejected" },
  { key: "all", label: "All" },
];

// Most serious first: a person must look before an agent could, and waiting comes last.
const ORDER = { human_review: 0, investigate: 1, auto_approve: 2, wait: 3 } as const;

interface Props {
  packs: PackSummary[];
  filter: Filter;
  onFilter: (f: Filter) => void;
  selected: number | null;
  onSelect: (id: number) => void;
}

export function PackList({ packs, filter, onFilter, selected, onSelect }: Props) {
  const count = (f: Filter) => (f === "all" ? packs.length : packs.filter((p) => p.status === f).length);
  const shown = packs
    .filter((p) => filter === "all" || p.status === filter)
    .sort((a, b) => ORDER[a.route] - ORDER[b.route] || (a.po_number ?? "").localeCompare(b.po_number ?? ""));

  return (
    <nav className="packlist" aria-label="Shipments">
      <div className="filters" role="tablist">
        {FILTERS.map((f) => (
          <button
            key={f.key}
            role="tab"
            aria-selected={filter === f.key}
            className={filter === f.key ? "on" : ""}
            onClick={() => onFilter(f.key)}
          >
            {f.label} <span className="n">{count(f.key)}</span>
          </button>
        ))}
      </div>
      {shown.length === 0 && <p className="empty">No shipments here.</p>}
      <ul>
        {shown.map((p) => (
          <li key={p.id}>
            <button className={`pack ${selected === p.id ? "on" : ""}`} onClick={() => onSelect(p.id)}>
              <span className="row1">
                <span className="po">{p.po_number ?? "no PO"}</span>
                <span className={`route r-${p.route}`}>{ROUTE_LABEL[p.route]}</span>
              </span>
              <span className="supplier">{p.supplier || "unknown supplier"}</span>
              <span className="row3">
                <span className="codes">{p.codes.length ? p.codes.join(" · ") : "no issues"}</span>
                <span className="amount">{rupees(p.payable)}</span>
              </span>
              {p.status !== "open" && <span className={`status s-${p.status}`}>{p.status}</span>}
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
