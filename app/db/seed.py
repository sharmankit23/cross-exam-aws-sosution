"""Master data: what Kaveri already knows before any paper arrives (suppliers, products,
purchase orders, goods receipts, past resolutions). Loaded once from a master.json file.

master() reads it back in the shape the match engine takes, so the engine does not know or
care whether its master data came from a file or the database.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import GoodsReceipt, PastResolution, Product, PurchaseOrder, Supplier

MASTER_FILE = Path("demo-data/master.json")


def seed(s: Session, path: Path = MASTER_FILE) -> bool:
    """Load master data if the tables are empty. Returns True if it loaded anything."""
    if s.scalar(select(Supplier.code).limit(1)):
        return False
    m = json.loads(path.read_text(encoding="utf-8"))
    s.add_all(Supplier(**x) for x in m["suppliers"])
    s.add_all(Product(**x) for x in m["products"])
    s.flush()  # suppliers before the purchase orders that point at them
    s.add_all(PurchaseOrder(**{**x, "order_date": date.fromisoformat(x["order_date"])}) for x in m["purchase_orders"])
    s.flush()
    s.add_all(GoodsReceipt(**{**x, "received_date": date.fromisoformat(x["received_date"])}) for x in m["goods_receipts"])
    s.add_all(PastResolution(**x) for x in m["past_resolutions"])
    s.commit()
    return True


def master(s: Session) -> dict:
    """Master data from the database, shaped like master.json (dates as yyyy-mm-dd strings)."""
    def row(obj, *dates: str) -> dict:
        d = {c.key: getattr(obj, c.key) for c in obj.__table__.columns}
        for k in dates:
            d[k] = d[k].isoformat()
        return d

    return {
        "suppliers": [row(x) for x in s.scalars(select(Supplier))],
        "products": [row(x) for x in s.scalars(select(Product))],
        "purchase_orders": [row(x, "order_date") for x in s.scalars(select(PurchaseOrder))],
        "goods_receipts": [row(x, "received_date") for x in s.scalars(select(GoodsReceipt))],
    }


if __name__ == "__main__":  # python -m app.db.seed [master.json]
    from app.db.session import init_db, session

    init_db()
    with session() as s:
        print("loaded" if seed(s, Path(sys.argv[1]) if len(sys.argv) > 1 else MASTER_FILE) else "already loaded")
