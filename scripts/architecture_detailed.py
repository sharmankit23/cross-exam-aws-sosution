"""Draws CrossExam's detailed architecture diagram (architecture_detailed.svg).

Same visual style as architecture.py (architecture.svg), but adds the full data-flow labels,
agent sub-components, middleware stack, and all SQS queues.

    python scripts/architecture_detailed.py architecture_detailed.svg

For PNG: open the SVG in a browser and screenshot at 1920 x 1280:
    msedge --headless=new --screenshot=architecture_detailed.png --window-size=1920,1280 file:///<path>/architecture_detailed.svg
"""
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/architecture_detailed.svg"
W, H = 1920, 1280

# AWS category colours
COMPUTE, STORAGE, DATABASE, NETWORK, APPINT, MGMT, SECURITY, ML = (
    "#ED7100", "#7AA116", "#C925D1", "#8C4FFF", "#E7157B", "#E7157B", "#DD344C", "#01A88D")

parts: list[str] = []


def add(s: str) -> None:
    parts.append(s)


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def text(x, y, s, size=12, weight="normal", anchor="middle", fill="#232F3E"):
    for i, line in enumerate(esc(s).split("\n")):
        add(f'<text x="{x}" y="{y + i * (size + 3)}" font-size="{size}" font-weight="{weight}" '
            f'text-anchor="{anchor}" fill="{fill}">{line}</text>')


GLYPHS = {
    "lambda": '<text x="32" y="47" font-size="42" font-weight="bold" text-anchor="middle" fill="#fff" font-family="Georgia, serif">λ</text>',
    "fargate": '<g fill="none" stroke="#fff" stroke-width="2.6"><path d="M32 14 L48 23 L48 41 L32 50 L16 41 L16 23 Z"/><path d="M16 23 L32 32 L48 23 M32 32 L32 50"/></g>',
    "alb": '<g fill="none" stroke="#fff" stroke-width="2.6"><circle cx="32" cy="32" r="9"/><path d="M12 32 H23 M41 32 H52 M46 26 L52 32 L46 38 M41 26 L49 18 M41 38 L49 46"/></g>',
    "rds": '<g fill="none" stroke="#fff" stroke-width="2.6"><ellipse cx="32" cy="19" rx="14" ry="5"/><path d="M18 19 V45 A14 5 0 0 0 46 45 V19 M18 32 A14 5 0 0 0 46 32"/></g>',
    "dynamo": '<g fill="none" stroke="#fff" stroke-width="2.6"><ellipse cx="32" cy="18" rx="13" ry="4.5"/><path d="M19 18 V46 A13 4.5 0 0 0 45 46 V18 M19 27 A13 4.5 0 0 0 45 27 M19 37 A13 4.5 0 0 0 45 37"/><path d="M48 40 l6 -8 h-5 l4 -9" stroke-width="2"/></g>',
    "s3": '<g fill="none" stroke="#fff" stroke-width="2.6"><ellipse cx="32" cy="20" rx="16" ry="5"/><path d="M16 20 L20 46 A12 4 0 0 0 44 46 L48 20"/></g>',
    "sqs": '<g fill="none" stroke="#fff" stroke-width="2.4"><rect x="13" y="24" width="38" height="16" rx="2"/><path d="M23 24 V40 M32 24 V40 M41 24 V40"/><path d="M6 32 H12 M52 32 H58 M55 29 L58 32 L55 35"/></g>',
    "events": '<g fill="none" stroke="#fff" stroke-width="2.4"><circle cx="32" cy="32" r="7"/><circle cx="14" cy="18" r="4"/><circle cx="50" cy="18" r="4"/><circle cx="14" cy="46" r="4"/><circle cx="50" cy="46" r="4"/><path d="M17 21 L27 28 M47 21 L37 28 M17 43 L27 36 M47 43 L37 36"/></g>',
    "ssm": '<g fill="none" stroke="#fff" stroke-width="2.6"><circle cx="24" cy="32" r="9"/><path d="M33 32 H52 M46 32 V39 M51 32 V37"/></g>',
    "ecr": '<g fill="none" stroke="#fff" stroke-width="2.4"><path d="M32 12 L50 22 L50 42 L32 52 L14 42 L14 22 Z"/><path d="M22 27 H42 M22 33 H42 M22 39 H42"/></g>',
    "cloudwatch": '<g fill="none" stroke="#fff" stroke-width="2.6"><circle cx="28" cy="28" r="13"/><path d="M37 37 L50 50"/><path d="M19 30 H23 L26 22 L30 34 L33 28 H37" stroke-width="2"/></g>',
    "sns": '<g fill="none" stroke="#fff" stroke-width="2.4"><circle cx="20" cy="32" r="6"/><path d="M28 24 A12 12 0 0 1 28 40 M34 18 A20 20 0 0 1 34 46 M40 12 A28 28 0 0 1 40 52"/></g>',
    "runtime": '<g fill="none" stroke="#fff" stroke-width="2.6"><rect x="15" y="20" width="34" height="26" rx="5"/><circle cx="25" cy="32" r="3.2" fill="#fff"/><circle cx="39" cy="32" r="3.2" fill="#fff"/><path d="M32 20 V13 M27 40 H37"/><circle cx="32" cy="11" r="2.4" fill="#fff"/></g>',
    "gateway": '<g fill="none" stroke="#fff" stroke-width="2.6"><path d="M16 50 V26 A16 16 0 0 1 48 26 V50"/><path d="M24 50 V30 A8 8 0 0 1 40 30 V50"/><path d="M8 38 H20 M16 34 L20 38 L16 42"/></g>',
    "identity": '<g fill="none" stroke="#fff" stroke-width="2.4"><rect x="12" y="18" width="40" height="28" rx="3"/><circle cx="24" cy="30" r="5"/><path d="M17 42 A7 6 0 0 1 31 42 M36 27 H46 M36 33 H46 M36 39 H43"/></g>',
    "nat": '<g fill="none" stroke="#fff" stroke-width="2.6"><path d="M12 24 H44 M38 18 L44 24 L38 30 M52 40 H20 M26 34 L20 40 L26 46"/></g>',
}


def icon(x, y, kind, color, label, sub="", side=False):
    add(f'<g transform="translate({x - 32},{y - 32})"><rect width="64" height="64" rx="6" fill="{color}"/>{GLYPHS[kind]}</g>')
    if side:
        tx, anchor = (x + 42, "start") if side != "left" else (x - 42, "end")
        text(tx, y - 2, label, 12, "600", anchor)
        if sub:
            text(tx, y + 15, sub, 10, "normal", anchor, "#545B64")
        return
    text(x, y + 50, label, 12, "600")
    if sub:
        text(x, y + 50 + 15 * (label.count("\n") + 1), sub, 10, fill="#545B64")


def group(x, y, w, h, title, color="#232F3E", dashed=False, logo=None, bottom=False):
    dash = ' stroke-dasharray="6 4"' if dashed else ""
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="none" stroke="{color}" stroke-width="1.6"{dash}/>')
    tx = x + 12
    if logo:
        add(f'<rect x="{x}" y="{y}" width="34" height="34" fill="{logo}"/>')
        add(f'<text x="{x + 17}" y="{y + 21}" font-size="11" font-weight="bold" text-anchor="middle" fill="#fff">aws</text>')
        add(f'<path d="M{x + 8} {y + 25} q9 4 18 0" stroke="#FF9900" stroke-width="2" fill="none"/>')
        tx = x + 46
    text(tx + (20 if bottom else 0), y + h - 12 if bottom else y + 22, title, 13, "600", "start", color)


def step(x, y, n):
    add(f'<circle cx="{x}" cy="{y}" r="14" fill="#232F3E"/>')
    text(x, y + 5, str(n), 13, "bold", fill="#fff")


def arrow(x1, y1, x2, y2, label="", dashed=False, color="#232F3E"):
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    cid = color.replace("#", "_")
    add(f'<path d="M{x1} {y1} L{x2} {y2}" fill="none" stroke="{color}" stroke-width="1.5"{dash} marker-end="url(#arrow{cid})"/>')
    if label:
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        text(mx + 4, my, label, 10, fill=color)


def line(points, dashed=False, color="#232F3E", label="", label_at=0):
    d = " ".join(f"{'M' if i == 0 else 'L'}{px} {py}" for i, (px, py) in enumerate(points))
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    cid = color.replace("#", "_")
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.5"{dash} marker-end="url(#arrow{cid})"/>')
    if label and label_at < len(points) - 1:
        x1, y1 = points[label_at]
        x2, y2 = points[label_at + 1]
        mx, my = (x1 + x2) // 2, (y1 + y2) // 2
        text(mx + 5, my - 4, label, 9, fill="#545B64")


def box(x, y, w, h, fill, stroke, label, sublabel="", rx=4):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="1.2"/>')
    text(x + w // 2, y + h // 2 + 4, label, 11, "600")
    if sublabel:
        text(x + w // 2, y + h // 2 + 18, sublabel, 9, fill="#545B64")


# ---- background + defs ----
add('<rect width="100%" height="100%" fill="#F8F9FA"/>')
arrow_colors = ["#232F3E", "#01A88D", "#8C4FFF", "#E7157B"]
for c in arrow_colors:
    cid = c.replace("#", "_")
    add(f'<defs><marker id="arrow{cid}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="{c}"/></marker></defs>')

# ---- outer AWS cloud group ----
group(60, 15, 1770, 1250, "AWS Cloud · ap-south-1 (Mumbai)", logo="#232F3E")

# ---- title ----
text(960, 48, "CrossExam — Full Architecture", 18, "bold")
text(960, 68, "Supplier Document Verification System", 13, fill="#545B64")

# =========================================
# ROW 1: Edge + Always-on (ECS + S3)
# =========================================
group(80, 80, 1740, 160, "Edge & Always-on (web+API)", color="#8C4FFF", dashed=True)

icon(185, 170, "alb", NETWORK, "ALB", "port 80\none IP allowed")
icon(380, 170, "fargate", COMPUTE, "ECS Fargate", "web + API + ADOT\n0.5 vCPU / 1 GB")
icon(600, 170, "s3", STORAGE, "S3", "originals\nby SHA-256")
icon(820, 170, "ecr", COMPUTE, "ECR", "one ARM64 image")
icon(1040, 170, "ssm", MGMT, "SSM", "DB pwd\nmodel key")
icon(1260, 170, "dynamo", DATABASE, "DynamoDB", "rate limiter\n(token bucket)")

# external user
add('<g transform="translate(80,145)"><circle cx="0" cy="-14" r="10" fill="none" stroke="#545B64" stroke-width="2"/>'
    '<path d="M-15 12 A15 14 0 0 1 15 12" fill="none" stroke="#545B64" stroke-width="2"/></g>')
text(80, 195, "AP team\n(browser)", 11, "600")

line([(100, 170), (153, 170)]); step(126, 170, 1)
line([(217, 170), (348, 170)])
line([(412, 170), (452, 155), (452, 100), (568, 100), (568, 142)]); step(490, 100, 2)

# =========================================
# ROW 2: SQS Queues
# =========================================
group(80, 260, 1740, 110, "Amazon SQS — Priority Queues", color="#E7157B", dashed=True)

for xi, label in [(200, "reader-urgent"), (380, "reader-normal"), (560, "reader-bulk"),
                  (800, "agent-urgent"), (980, "agent-normal"), (1160, "agent-bulk")]:
    box(xi - 65, 285, 130, 70, "#FFF0F5", "#E7157B", label, "+DLQ")

text(630, 300, "READER POOL", 11, "bold", fill="#E7157B")
text(1020, 300, "AGENT POOL", 11, "bold", fill="#E7157B")

# API → SQS (reader)
line([(380, 212), (380, 250), (200, 250), (200, 285)], label="read_file ×N", label_at=1)

# =========================================
# ROW 3: Reader Lambda
# =========================================
group(80, 390, 760, 280, "Document Reading Pipeline (Reader Lambda)", color="#ED7100", dashed=True)

icon(185, 460, "lambda", COMPUTE, "Reader Lambda", "2 GB / 600 s")

# Reading pipeline boxes
box(300, 410, 120, 40, "#FFF3E0", "#ED7100", "read()", "PDF/Excel/JSON/Photo")
box(430, 410, 120, 40, "#FFF3E0", "#ED7100", "split_suspicious()", "remove inject. lines")
box(560, 410, 120, 40, "#FFF3E0", "#ED7100", "mask_pii()", "phone/email/account")
box(300, 460, 120, 40, "#FFF3E0", "#ED7100", "classify(pages)", "AI small model")
box(430, 460, 120, 40, "#FFF3E0", "#ED7100", "repair_segments()", "code corrects AI")
box(560, 460, 120, 40, "#FFF3E0", "#ED7100", "extract(doc_type)", "AI small model")
box(300, 510, 120, 40, "#FFF3E0", "#ED7100", "re-read?", "medium model if\ncheck fails / low conf")
box(430, 510, 120, 40, "#FFF3E0", "#ED7100", "normalize.form()", "one spelling")
box(560, 510, 120, 40, "#FFF3E0", "#ED7100", "validation.check()", "code checks")
box(430, 560, 120, 40, "#FFF3E0", "#ED7100", "ingest_bytes()", "1 tx: file+docs\n+extractions")
box(560, 560, 120, 40, "#FFF3E0", "#ED7100", "claim_finish()", "last file?\n→ group_batch")

# small arrows between boxes
for x1, y1, x2, y2 in [(360,430,430,430),(490,430,560,430),(620,430,620,460),(360,480,430,480),
                        (490,480,560,480),(620,480,620,510),(360,530,430,530),(490,530,560,530),
                        (490,580,560,580)]:
    arrow(x1,y1,x2,y2, color="#ED7100")

# SQS → Lambda
line([(200, 355), (200, 428)], label="SQS trigger", label_at=0); step(200, 390, 3)

# =========================================
# ROW 3 right: LLM Cache + Middleware
# =========================================
group(880, 390, 500, 280, "Agent Middleware Stack (all agents)", color="#8C4FFF", dashed=True)

layers = [
    ("ModelCallLimitMiddleware", "stop confused agent after N calls"),
    ("ToolCallLimitMiddleware", "cap tool calls; tell agent to answer"),
    ("ToolResultGuardMiddleware", "remove inject. lines from results"),
    ("ModelFallbackMiddleware", "permanent fail → fallback model"),
    ("ModelRetryMiddleware", "transient: retry 1s/2s/4s backoff"),
    ("RateLimitMiddleware", "1 token/call from DynamoDB bucket"),
    ("CostLedgerMiddleware", "1 llm_calls row per attempt"),
]
for i, (name, desc) in enumerate(layers):
    yy = 405 + i * 36
    box(895, yy, 220, 30, "#F3EFFF", "#8C4FFF", name, "")
    text(1120, yy + 20, desc, 9, fill="#545B64", anchor="start")

text(1130, 540, "▼ OpenRouter", 11, "bold", fill="#8C4FFF")
text(1130, 556, "(Gemini models via NAT)", 9, fill="#545B64")

# LLM cache box
box(895, 650, 220, 40, "#E8F5E9", "#7AA116", "llm_cache (RDS)", "SHA-256 keyed: free on repeat")

# =========================================
# ROW 4: Agent Lambda + AgentCore cluster
# =========================================
group(80, 700, 1740, 300, "Agent Processing (Agent Lambda + AgentCore Runtime)", color="#01A88D", dashed=True)

icon(185, 790, "lambda", COMPUTE, "Agent Lambda", "group/match\nauto-approve\n1 GB / 600 s")

# Agent Lambda pipeline
box(285, 740, 150, 50, "#E0F7FA", "#01A88D", "finish_batch()", "regroup() under\npg_advisory lock")
box(285, 800, 150, 50, "#E0F7FA", "#01A88D", "match_engine()", "Decimal arithmetic\n22 issue codes")
box(285, 860, 150, 50, "#E0F7FA", "#01A88D", "auto_approve.run()", "clean packs ≤ limit\napproved by system")

for yy in [765, 825]:
    arrow(285+150, yy, 285+150, yy+35, color="#01A88D")

# AgentCore Runtime block
group(470, 715, 580, 270, "AgentCore Runtime (one microVM per session)", color="#01A88D")
box(490, 740, 150, 46, "#E0FAF4", "#01A88D", "supervisor (small)", "decides which\nspecialist to call")
box(650, 740, 150, 46, "#E0FAF4", "#01A88D", "reconciler (medium)", "do papers agree?\ndiscrepancies")
box(490, 800, 150, 46, "#E0FAF4", "#01A88D", "exception (large)", "cause + evidence\n+ recommended action")
box(650, 800, 150, 46, "#E0FAF4", "#01A88D", "resolver (medium)", "propose_fix\ndraft_supplier_email")
box(490, 860, 310, 40, "#E0FAF4", "#01A88D", "HumanInTheLoopMiddleware", "intercepts before write tools → LangGraph checkpoint")

arrow(640, 763, 650, 763, color="#01A88D")
arrow(640, 823, 490+150, 823, color="#01A88D")
arrow(640, 846, 650, 823, color="#01A88D")
arrow(575, 846, 575, 860, color="#01A88D")

# AgentCore managed services
group(1090, 715, 350, 270, "Bedrock AgentCore", color=ML)
icon(1175, 790, "identity", ML, "AgentCore\nIdentity", "model key\ntoken vault")
icon(1355, 790, "gateway", ML, "AgentCore\nGateway", "MCP + IAM\nSigV4 auth")

# SQS → agent lambda
line([(980, 355), (980, 450), (185, 450), (185, 758)], label="agent queue", label_at=1); step(185, 700, 5)

# agent lambda → runtime
line([(435, 790), (470, 790)]); step(452, 790, 6)

# runtime → identity (model key)
line([(1090, 763), (1143, 763)], dashed=True, color="#01A88D")
text(1116, 756, "key", 9, fill="#01A88D")

# runtime → gateway (tool calls)
line([(1050, 800), (1143, 800), (1143, 800), (1323, 800)]); step(1210, 800, 7)

# =========================================
# ROW 5: Tools Lambda + RDS
# =========================================
group(80, 1030, 1200, 220, "Data Layer", color="#C925D1", dashed=True)

icon(220, 1120, "lambda", COMPUTE, "Tools Lambda", "11 tools\nIAM-checked\n512 MB / 60 s")
icon(500, 1120, "rds", DATABASE, "RDS PostgreSQL 16", "packs · docs · packs\nllm_cache · decisions\ncheckpoints · ledger")
icon(780, 1120, "dynamo", DATABASE, "Rate Limiter", "(DynamoDB)")
icon(1040, 1120, "ssm", MGMT, "SSM", "DB pwd\nmodel key")

# gateway → tools lambda
line([(1355, 832), (1355, 980), (220, 980), (220, 1058)], label="IAM SigV4 POST /tools/*"); step(788, 980, 8)

# tools lambda → RDS
line([(252, 1120), (436, 1120)])

# =========================================
# ROW 6: Operations & Observability
# =========================================
group(1310, 700, 510, 320, "Ops & Observability", color="#E7157B", dashed=True)

icon(1390, 790, "events", APPINT, "EventBridge", "sweeper 5 min\nmonitor 1 min")
icon(1570, 790, "lambda", COMPUTE, "Sweeper +\nMonitor", "re-send lost\nwork; metrics")
icon(1390, 940, "cloudwatch", MGMT, "CloudWatch", "logs · metrics\nX-Ray · alarms\ndashboard")
icon(1570, 940, "sns", APPINT, "SNS", "alarm\nemails")

line([(1422, 790), (1506, 790)])
line([(1570, 822), (1570, 908)])
line([(1506, 940), (1422, 940)])
line([(1538, 940), (1506, 940)], dashed=True)

# ECS ← EventBridge sweeper arrow
line([(1390, 822), (1390, 870), (220, 870), (220, 836)], dashed=True, color="#E7157B")
step(807, 870, 9)

# HITL: person → resolution
line([(380, 212), (380, 240), (1480, 240), (1480, 170)], dashed=True, color="#8C4FFF", label="HITL: POST /resolutions/{id}/answer")
icon(1480, 170, "fargate", COMPUTE, "", "")  # just reuse for arrow target; suppressed label

# =========================================
# External: OpenRouter
# =========================================
add('<g transform="translate(1750,420)"><path d="M-55 18 A20 20 0 0 1 -38 -12 A28 28 0 0 1 14 -22 '
    'A22 22 0 0 1 52 0 A18 18 0 0 1 48 30 H-48 A16 16 0 0 1 -55 18 Z" '
    'fill="#F2F3F3" stroke="#545B64" stroke-width="1.6"/></g>')
text(1750, 405, "OpenRouter", 12, "bold")
text(1750, 422, "Gemini models", 10, fill="#545B64")

# NAT
icon(1550, 460, "nat", NETWORK, "NAT instance", "t4g.nano")
line([(1040, 460), (1518, 460)]); step(1300, 460, 4)
line([(1582, 460), (1700, 460), (1700, 410)])

# reading models → NAT
line([(1040, 170), (1200, 170), (1200, 460), (1518, 460)], dashed=True, color="#8C4FFF")
text(1120, 165, "model calls via NAT", 9, fill="#8C4FFF")

# =========================================
# Legend
# =========================================
group(1310, 1040, 510, 200, "Legend", color="#545B64")
items = [
    ("#232F3E", False, "Data flow (read / write)"),
    ("#01A88D", False, "Agent work flow"),
    ("#8C4FFF", True, "Model calls / dashed = key exchange"),
    ("#E7157B", True, "EventBridge / scheduled work"),
]
for i, (c, d, lbl) in enumerate(items):
    yy = 1065 + i * 40
    dash = ' stroke-dasharray="5 4"' if d else ""
    cid = c.replace("#", "_")
    add(f'<line x1="1330" y1="{yy}" x2="1420" y2="{yy}" stroke="{c}" stroke-width="2"{dash} marker-end="url(#arrow{cid})"/>')
    text(1430, yy + 4, lbl, 11, anchor="start", fill="#232F3E")

# Step guide at bottom
text(960, 1260, "Steps: 1 Upload  2 Store+Queue  3 Reader Lambda reads file  4 Model calls via OpenRouter  "
     "5 Agent Lambda groups + matches  6 AgentCore Runtime investigates  7 Gateway routes tool calls  "
     "8 Tools Lambda checks + returns  9 Sweeper re-sends lost work", 10, fill="#545B64")

# =========================================
# Write output
# =========================================
svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
       f'font-family="Amazon Ember, Helvetica Neue, Arial, sans-serif">\n' + "\n".join(parts) + "\n</svg>\n")
open(OUT, "w", encoding="utf-8").write(svg)
print("ok", len(svg), "chars →", OUT)
