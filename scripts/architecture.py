"""Draws CrossExam's AWS architecture (docs/architecture.svg), in the style of AWS architecture diagrams:
services as squares in AWS's category colours, the request's path as numbered steps (README, "The shape on AWS").

    python scripts/architecture.py docs/architecture.svg

docs/architecture.png is the same picture for slides: open the SVG in a browser and save a screenshot (1480 x 990),
e.g. msedge --headless=new --screenshot=docs/architecture.png --window-size=1480,990 file:///<path>/docs/architecture.svg
"""
import sys

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/architecture.svg"
W, H = 1480, 990

# AWS category colours (architecture icon set)
COMPUTE, STORAGE, DATABASE, NETWORK, APPINT, MGMT, SECURITY, ML = (
    "#ED7100", "#7AA116", "#C925D1", "#8C4FFF", "#E7157B", "#E7157B", "#DD344C", "#01A88D")

parts: list[str] = []


def add(s: str) -> None:
    parts.append(s)


def text(x, y, s, size=13, weight="normal", anchor="middle", fill="#232F3E"):
    for i, line in enumerate(s.split("\n")):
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
    """A service: a 64x64 square in its category colour, the white glyph, its name below (or beside it)."""
    add(f'<g transform="translate({x - 32},{y - 32})"><rect width="64" height="64" rx="6" fill="{color}"/>{GLYPHS[kind]}</g>')
    if side:
        tx, anchor = (x + 42, "start") if side != "left" else (x - 42, "end")
        text(tx, y - 2, label, 13, "600", anchor)
        if sub:
            text(tx, y + 15, sub, 11, "normal", anchor, "#545B64")
        return
    text(x, y + 50, label, 13, "600")
    if sub:
        text(x, y + 50 + 16 * (label.count("\n") + 1), sub, 11, fill="#545B64")


def group(x, y, w, h, title, color="#232F3E", dashed=False, logo=None, bottom=False):
    dash = ' stroke-dasharray="6 4"' if dashed else ""
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="none" stroke="{color}" stroke-width="1.6"{dash}/>')
    tx = x + 12
    if logo:
        add(f'<rect x="{x}" y="{y}" width="34" height="34" fill="{logo}"/>')
        add(f'<text x="{x + 17}" y="{y + 21}" font-size="12" font-weight="bold" text-anchor="middle" fill="#fff">aws</text>')
        add(f'<path d="M{x + 8} {y + 25} q9 4 18 0" stroke="#FF9900" stroke-width="2" fill="none"/>')
        tx = x + 46
    text(tx + (20 if bottom else 0), y + h - 12 if bottom else y + 22, title, 14, "600", "start", color)


def step(x, y, n):
    add(f'<circle cx="{x}" cy="{y}" r="13" fill="#232F3E"/>')
    text(x, y + 5, str(n), 13, "bold", fill="#fff")


def line(points, dashed=False):
    d = " ".join(f"{'M' if i == 0 else 'L'}{px} {py}" for i, (px, py) in enumerate(points))
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    add(f'<path d="{d}" fill="none" stroke="#232F3E" stroke-width="1.6"{dash} marker-end="url(#arrow)"/>')


add('<rect width="100%" height="100%" fill="#fff"/>')
add('<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
    'orient="auto-start-reverse"><path d="M0 0 L10 5 L0 10 z" fill="#232F3E"/></marker></defs>')

# ---- groups ----
group(150, 20, 1110, 950, "AWS Cloud · ap-south-1 (Mumbai)", logo="#232F3E")
group(175, 220, 820, 530, "Default VPC · private subnets for the Lambdas and AgentCore Runtime", color="#8C4FFF",
      dashed=True, bottom=True)
group(1015, 220, 225, 530, "Bedrock AgentCore", color=ML, bottom=True)

# ---- outside AWS ----
add('<g transform="translate(70,300)" fill="none" stroke="#232F3E" stroke-width="2.4">'
    '<circle cx="0" cy="-18" r="11"/><path d="M-20 14 A20 18 0 0 1 20 14"/></g>')
add('<g transform="translate(70,370)" fill="none" stroke="#232F3E" stroke-width="2.2">'
    '<rect x="-22" y="-16" width="44" height="30" rx="2"/><path d="M-30 20 H30"/></g>')
text(70, 415, "AP team,\nfinance manager\n(browser)", 12, "600")
add('<g transform="translate(1365,300)"><path d="M-55 18 A20 20 0 0 1 -38 -12 A28 28 0 0 1 14 -22 A22 22 0 0 1 52 0 '
    'A18 18 0 0 1 48 30 H-48 A16 16 0 0 1 -55 18 Z" fill="#F2F3F3" stroke="#545B64" stroke-width="1.6"/></g>')
text(1365, 305, "OpenRouter", 13, "bold")
text(1365, 350, "Gemini models\n(outside AWS)", 11, fill="#545B64")

# ---- on the way in: regional services above the VPC ----
icon(420, 130, "s3", STORAGE, "Amazon S3", "the originals, by SHA-256", side="left")
icon(640, 130, "sqs", APPINT, "Amazon SQS", "reader / agent × urgent, normal, bulk; DLQs", side="right")
icon(980, 130, "dynamo", DATABASE, "DynamoDB", "one rate limit for every model call", side="right")

# ---- in the VPC ----
icon(270, 310, "alb", NETWORK, "Load balancer", "open to one IP")
icon(420, 310, "fargate", COMPUTE, "ECS Fargate", "screen + API + ADOT")
icon(640, 310, "lambda", COMPUTE, "Reader Lambda", "mask, classify, extract")
icon(920, 310, "nat", NETWORK, "NAT instance")
icon(270, 490, "lambda", COMPUTE, "Sweeper, monitor", "Lambdas")
icon(640, 490, "lambda", COMPUTE, "Agent Lambda", "group, match (code),\nauto-approve")
icon(820, 490, "runtime", ML, "AgentCore Runtime", "supervisor, reconciler,\nexception, resolver")
icon(640, 650, "rds", DATABASE, "RDS PostgreSQL", "+ pgvector")
icon(820, 650, "lambda", COMPUTE, "Tools Lambda", "checks every call")

# ---- AgentCore (managed by AWS) ----
icon(1127, 310, "identity", ML, "AgentCore Identity", "the model key")
icon(1127, 490, "gateway", ML, "AgentCore Gateway", "MCP, IAM sign-in")

# ---- around it: regional services below the VPC ----
for x, kind, color, label, sub in [
    (270, "events", APPINT, "EventBridge", "every minute"),
    (430, "ssm", MGMT, "SSM Parameter Store", "secrets"),
    (600, "ecr", COMPUTE, "Amazon ECR", "one ARM64 image"),
    (780, "cloudwatch", MGMT, "CloudWatch", "logs, metrics, X-Ray,\ndashboard, alarms"),
    (960, "sns", APPINT, "Amazon SNS", "alarm e-mails"),
]:
    icon(x, 845, kind, color, label, sub)

# ---- the flow ----
line([(108, 310), (236, 310)]); step(172, 310, 1)                          # person -> load balancer
line([(302, 310), (386, 310)])                                              # -> the screen and API
line([(420, 276), (420, 164)])                                              # API -> S3
line([(452, 296), (520, 296), (520, 130), (604, 130)]); step(520, 200, 2)   # API -> SQS
line([(640, 164), (640, 276)]); step(640, 225, 3)                           # SQS -> reader
line([(674, 310), (886, 310)])                                              # reader -> NAT
line([(920, 276), (920, 195), (1365, 195), (1365, 274)]); step(1200, 195, 4)  # NAT -> OpenRouter
line([(640, 400), (640, 456)], dashed=True); step(640, 428, 5)              # reader's last file: group_batch
line([(674, 490), (786, 490)]); step(730, 490, 6)                           # agent Lambda -> Runtime
line([(854, 478), (1093, 478)]); step(1050, 478, 7)                         # Runtime -> Gateway (tools)
line([(1093, 502), (905, 502), (905, 650), (854, 650)])                     # Gateway -> tools Lambda
line([(786, 650), (674, 650)])                                              # tools -> RDS
line([(640, 580), (640, 616)])                                              # agent Lambda -> RDS
line([(1093, 326), (1005, 326), (1005, 425), (850, 425), (850, 456)], dashed=True)  # Identity -> Runtime: the key
line([(795, 456), (795, 400), (980, 400), (980, 322), (954, 322)], dashed=True)    # Runtime's model calls -> NAT
line([(420, 400), (420, 650), (606, 650)]); step(420, 560, 8)               # a person decides: API <-> RDS
line([(232, 845), (195, 845), (195, 490), (236, 490)], dashed=True); step(195, 640, 9)  # EventBridge -> sweeper, monitor
line([(814, 845), (926, 845)], dashed=True)                                 # CloudWatch alarms -> SNS

svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
       f'font-family="Amazon Ember, Helvetica Neue, Arial, sans-serif">\n' + "\n".join(parts) + "\n</svg>\n")
open(OUT, "w", encoding="utf-8").write(svg)
print("ok", len(svg))
