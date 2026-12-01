"""Similar past cases, by meaning (pgvector).

Each past resolution's summary is turned into a vector of 1,536 numbers by an embedding model
(settings.embedding_model): texts that mean similar things get vectors that point in similar
directions. PostgreSQL (pgvector) then finds the rows whose vectors are closest to the vector of a
new description: `embedding <=> query` is the cosine distance (0 = same direction, 2 = opposite).

  "billed 500 cartons; transporter and warehouse both counted 475"
      -> nearest: "billed full quantity; transporter and warehouse both recorded 5% fewer cartons"
         even though the two share few words.

Rows without a vector get one the first time they are needed (one API call for all of them).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import PastResolution
from app.llm import embed


def ensure_embeddings(s: Session) -> int:
    """Embed every past resolution that has no vector yet. Returns how many were embedded."""
    rows = s.scalars(select(PastResolution).where(PastResolution.embedding.is_(None))).all()
    if rows:
        for row, vector in zip(rows, embed([_text(r) for r in rows])):
            row.embedding = vector
        s.commit()
    return len(rows)


def similar(s: Session, description: str, k: int = 3) -> list[dict]:
    """The k past cases nearest in meaning to the description, nearest first."""
    ensure_embeddings(s)
    query = embed([description])[0]
    distance = PastResolution.embedding.cosine_distance(query)
    rows = s.execute(select(PastResolution, distance).order_by(distance).limit(k)).all()
    return [{"case": r.id, "distance": round(float(dist), 3), "supplier_gstin": r.supplier_gstin,
             "issue_codes": r.issue_codes, "summary": r.summary, "resolution": r.resolution,
             "debit_note_amount": str(r.debit_note_amount), "days_ago": r.days_ago} for r, dist in rows]


def _text(r: PastResolution) -> str:
    return f"{', '.join(r.issue_codes)}. {r.summary}"
