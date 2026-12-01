#!/usr/bin/env bash
# Build the app's image and push it to the ECR repository the bootstrap stack made (infra/bootstrap).
#
#   bash scripts/build-image.sh [image-tag]
#
# `terraform apply` in infra/main calls it (image.tf), with a hash of the image's files as the tag;
# `.\run.ps1 deploy` / `./run.sh deploy` call it before running Terraform in a container. By hand, under
# aws-vault: `aws-vault exec <profile> -- bash scripts/build-image.sh`.
#
# The tag: given, or the commit plus the time when the tree has changes. ECR tags are immutable (a tag is
# pushed once), so a tag that is already in the repository is not built again: the script says so and stops.
#
# Signing in: the AWS CLI on this machine if there is one (it uses aws-vault's keys or AWS_PROFILE); otherwise
# the pinned amazon/aws-cli image, given aws-vault's keys by name or ~/.aws and AWS_PROFILE from .env.
#
# Why a private Docker config for the push (.docker-build/, git-ignored): Docker Desktop on Windows keeps
# `docker login` in Windows Credential Manager, which refuses an ECR token made from temporary credentials
# (aws-vault, SSO, an assumed role: the token is longer than its ~2.5 KB limit; "The stub received bad data").
# The 12-hour token goes to .docker-build/config.json instead; your own ~/.docker is not touched. The build
# itself runs with your normal config, so pulling the base images keeps your Docker Hub login.

set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash: leave container paths such as /root/.aws alone

REGION="${AWS_REGION:-ap-south-1}"
REPO_NAME=crossexam
AWS_IMAGE=amazon/aws-cli:2.42.4
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

native_path() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else echo "$1"; fi; } # docker.exe wants C:/...
dotenv() { [ -f .env ] && grep -E "^\s*$1\s*=" .env | tail -n1 | sed -E "s/^\s*$1\s*=\s*//; s/^\"//; s/\"\s*$//" || true; }

if [[ -z "${AWS_ACCESS_KEY_ID:-}" && -z "${AWS_PROFILE:-}" ]]; then
    AWS_PROFILE="$(dotenv AWS_PROFILE)"
    [[ -n "$AWS_PROFILE" ]] || { echo "ERROR: run under aws-vault, or set AWS_PROFILE in .env" >&2; exit 1; }
    export AWS_PROFILE
fi

aws_cli() {
    if command -v aws >/dev/null 2>&1; then aws --region "$REGION" "$@"; return; fi
    if [[ -n "${AWS_ACCESS_KEY_ID:-}" ]]; then
        docker run --rm -i -e AWS_REGION="$REGION" -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN "$AWS_IMAGE" "$@"
    else
        docker run --rm -i -v "$(native_path "$HOME")/.aws:/root/.aws" -e AWS_PROFILE -e AWS_REGION="$REGION" "$AWS_IMAGE" "$@"
    fi
}

TAG="${1:-}"
if [[ -z "$TAG" ]]; then
    TAG="$(git rev-parse --short=12 HEAD)"
    [[ -n "$(git status --porcelain)" ]] && TAG="$TAG-$(date +%Y%m%d-%H%M%S)"
fi

# Keep talking to the same Docker engine once DOCKER_CONFIG points elsewhere: the private config has no
# contexts, and Docker Desktop's engine is usually behind its context, not the "default" endpoint.
if [[ -z "${DOCKER_HOST:-}" ]]; then
    DOCKER_HOST="$(docker context inspect --format '{{.Endpoints.docker.Host}}' 2>/dev/null || true)"
    [[ -n "$DOCKER_HOST" ]] && export DOCKER_HOST
fi
docker version --format '{{.Server.Version}}' >/dev/null 2>&1 \
    || { echo "ERROR: can't reach the Docker engine${DOCKER_HOST:+ at $DOCKER_HOST}. Start Docker Desktop first." >&2; exit 1; }

ACCOUNT="$(aws_cli sts get-caller-identity --query Account --output text | tr -d '\r')"
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
IMAGE="$REGISTRY/$REPO_NAME:$TAG"
aws_cli ecr describe-repositories --repository-names "$REPO_NAME" >/dev/null 2>&1 \
    || { echo "ERROR: no ECR repository '$REPO_NAME' in $ACCOUNT/$REGION: apply infra/bootstrap first" >&2; exit 1; }

echo "Image:   $IMAGE"
echo "Account: $ACCOUNT ($REGION)"
if aws_cli ecr describe-images --repository-name "$REPO_NAME" --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
    echo "Already in ECR: nothing to build."
    exit 0
fi

# linux/arm64: AgentCore Runtime runs only ARM64 images, and the ECS task and the Lambdas run the same image on
# Graviton (cheaper). On an x86 machine Docker builds it through emulation: slower, the same result. Not tagged
# crossexam:dev: that name stays the test image, built for this machine. No provenance/SBOM attestations, so ECR holds
# one plain image per tag (and the lifecycle rule's "last 5" counts images, not attestations).
echo "Building..."
docker build --platform linux/arm64 --provenance=false --sbom=false -t "$IMAGE" "$(native_path "$ROOT")"

mkdir -p "$ROOT/.docker-build"
# The registry must be listed under "auths": with neither credsStore nor auths, Docker on Windows quietly
# falls back to Credential Manager again. Rewritten every run; the login below stores a fresh token.
echo "{\"auths\": {\"$REGISTRY\": {}}}" > "$ROOT/.docker-build/config.json"
# In the form docker.exe can read (C:/...): given Git Bash's /c/... form, Docker on Windows ignores the folder
# without a word and uses your own config, and with it Credential Manager ("The stub received bad data").
export DOCKER_CONFIG="$(native_path "$ROOT/.docker-build")"

echo "Signing in to ECR..."
aws_cli ecr get-login-password | tr -d '\r' | docker login --username AWS --password-stdin "$REGISTRY"
echo "Pushing..."
docker push -q "$IMAGE"

echo "Pushed $IMAGE"
