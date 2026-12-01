"""The web screen's server (port 8080, behind the load balancer)

  /            the built React page (web/dist, made by `npm run build`; the Docker image builds it)
  /assets/...  its JavaScript and CSS
  /api/...     forwarded to the API (API_URL), but ONLY the endpoints the screen uses

The browser talks to this one address. The API itself stays behind it: in the cloud
it needs no public address at all, and anything not on the list below is simply not reachable
from a browser.
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.observability import logging as obs

obs.configure()  # JSON lines, like every other service (each request is logged by the API)
API_URL = settings.api_url.rstrip("/")
DIST = Path(settings.web_dist)

# (method, path pattern): what the screen may call, nothing else.
ALLOWED = [
    ("GET", r"/health"),
    ("GET", r"/stats"),
    ("GET", r"/numbers"),  # the Numbers view: counts and sums, no ids
    ("GET", r"/ops"),  # "stuck or busy?": read-only numbers, what the pool alarms point to
    ("GET", r"/packs"),
    ("GET", r"/packs/\d+"),
    ("POST", r"/packs/\d+/decision"),
    ("POST", r"/packs/\d+/investigate"),
    ("POST", r"/packs/\d+/resolve"),
    ("POST", r"/resolutions/\d+/answer"),
    ("GET", r"/users"),
    ("GET", r"/outbox"),
    ("GET", r"/exports"),
    ("GET", r"/exports/ready"),
    ("POST", r"/exports"),
    ("GET", r"/exports/\d+/file"),
    ("GET", r"/documents/\d+"),
    ("POST", r"/batches"),
    ("GET", r"/batches"),
    ("GET", r"/batches/\d+"),
    ("GET", r"/files/\d+/original"),
]
FORWARD_HEADERS = {"content-type", "x-user", "accept", "x-request-id"}  # a caller may name its request
RETURN_HEADERS = {"content-type", "content-disposition", "x-request-id"}  # to find its log lines; the length is set from the body we send

app = FastAPI(title="CrossExam screen", docs_url=None, redoc_url=None, openapi_url=None)
client = httpx.AsyncClient(base_url=API_URL, timeout=httpx.Timeout(300.0, connect=5.0))  # reading a paper takes time


@app.api_route("/api/{path:path}", methods=["GET", "POST"])
async def forward(path: str, request: Request) -> Response:
    target = "/" + path
    if not any(request.method == m and re.fullmatch(p, target) for m, p in ALLOWED):
        raise HTTPException(404, "not available from the screen")
    try:
        r = await client.request(
            request.method, target, params=request.query_params, content=await request.body(),
            headers={k: v for k, v in request.headers.items() if k.lower() in FORWARD_HEADERS},
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"the API does not answer ({type(e).__name__})") from e
    return Response(r.content, status_code=r.status_code,
                    headers={k: v for k, v in r.headers.items() if k.lower() in RETURN_HEADERS})


if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{_:path}", include_in_schema=False)
def page(_: str) -> FileResponse:
    index = DIST / "index.html"
    if not index.exists():
        raise HTTPException(503, "the screen is not built: run `npm run build` in web/ (the Docker image does it for you)")
    # The page names the current build's files (assets/index-<hash>.js). A browser that kept an old copy
    # of the page would keep loading the old screen after a rebuild: always ask the server first.
    # The assets themselves can be kept: a new build has new names.
    return FileResponse(index, headers={"Cache-Control": "no-cache"})
