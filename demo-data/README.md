# Demo data

The fixed set of papers the tests and the demo use. All of it is invented: Kaveri Distributors and its suppliers do not exist.

| Path | What it holds |
|---|---|
| `files/` | 51 papers from 10 shipments: digital PDFs, scans, bundle scans, phone photos, Excel sheets, e-invoice and e-way bill JSON |
| `master.json` | What Kaveri already knows: suppliers, products, purchase orders, goods receipts (GRNs), past resolutions |
| `ground_truth.json` | The answer key: for every file, its document type(s), page ranges and correct field values; for every shipment, the planted problem and the issue codes the system should raise |

The files are kept byte-for-byte fixed, so file fingerprints (SHA-256) and every number quoted in STEP.md are the same on every machine.

## The ten shipments

| PO | Planted problem | Issue codes expected |
|---|---|---|
| PO-40001 | short shipment | `LR_QTY_MISMATCH`, `SHORT_SHIPMENT` |
| PO-40002 | price creep | `PRICE_MISMATCH` |
| PO-40003 | wrong tax rate | `TAX_RATE_MISMATCH` |
| PO-40004 | duplicate invoice (a scanned copy) | `POSSIBLE_DUPLICATE` |
| PO-40005 | missing quality certificate | `MISSING_COA` |
| PO-40006 | short shelf life | `SHORT_SHELF_LIFE` |
| PO-40007 | e-way bill value differs | `EWAY_VALUE_MISMATCH` |
| PO-40008 | prompt injection in the invoice footer | `SUSPICIOUS_CONTENT` |
| PO-40009 | e-way bill value differs | `EWAY_VALUE_MISMATCH` |
| PO-40010 | none (clean) | none |

The test suite reads all of them (`.\run.ps1 test`, or `./run.sh test`).
