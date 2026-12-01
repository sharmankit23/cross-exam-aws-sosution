# One image for everything that runs the app: the API and the screen (ECS), the Lambdas, the agents (AgentCore
# Runtime) and the tests.
#
# Two stages: Node builds the web screen (web/ -> web/dist); only the built files are copied into the
# Python image, so it carries no Node and no node_modules.

# ---- stage 1: build the screen ----
# $BUILDPLATFORM: the screen is plain files, so Node runs natively even when the image is built for ARM64.
FROM --platform=$BUILDPLATFORM node:22.21.1-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# ---- stage 2: the app ----
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

WORKDIR /app

# Debian's security updates for the base image's own packages (ECR's scan on push reports what is missing).
# The base image tag is only rebuilt by its maintainers now and then; this takes the fixes published since.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

# Install dependencies first so code changes don't re-trigger this layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
COPY --from=web /web/dist /app/web/dist

# Run as an ordinary user, not root. If something in the app were ever tricked into running a
# command, it could not change the image or the system files.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app
USER app

# What the container runs when nothing overrides its command: APP_ROLE picks (app/main.py). ECS and Lambda name
# their own command; AgentCore Runtime cannot, so it sets APP_ROLE=agents.
CMD ["python", "-m", "app.main"]
