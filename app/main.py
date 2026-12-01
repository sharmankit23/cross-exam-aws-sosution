"""The image's default command: `python -m app.main` starts what APP_ROLE names.

    api      the API on port 8000 (the ECS task names this command itself; the default keeps `docker run` simple)
    agents   the AgentCore Runtime server on port 8080 (app/workers/runtime_server.py). Runtime runs an image's own
             command and cannot be given another, so it sets APP_ROLE=agents instead.

The Lambdas never get here: their image configuration runs `python -m awslambdaric <handler>`.
"""

from __future__ import annotations

import uvicorn

from app.config import settings


def main() -> None:
    if settings.app_role == "agents":
        uvicorn.run("app.workers.runtime_server:app", host="0.0.0.0", port=8080, log_config=None)
    else:
        uvicorn.run("app.api.main:app", host="0.0.0.0", port=8000, log_config=None)


if __name__ == "__main__":
    main()
