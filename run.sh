#!/usr/bin/env sh
# macOS / Linux entry point. Windows: use run.ps1 (same commands; the comments there explain each).
# Usage: ./run.sh setup | build | test [pytest args]
#        AWS: aws-login | aws-bootstrap | deploy [terraform args] | aws-destroy | tf <args> | aws <args>
# CrossExam runs on AWS; the only thing that runs on this machine is the test suite (in Docker).
set -e
cd "$(dirname "$0")"

build() { docker compose build -q app >/dev/null; }
# The tests run in the image through docker compose, next to their database ("db"). The repo is mounted at /app.
run() { build; docker compose run --rm -T app "$@"; }

# ---- AWS. Terraform and the AWS CLI run in Docker (pinned images); aws-vault or an SSO profile signs them in. ----
TF_IMAGE=hashicorp/terraform:1.17.2
AWS_IMAGE=amazon/aws-cli:2.42.4
REGION=ap-south-1
dotenv() { v=$( [ -f .env ] && grep -E "^\s*$1\s*=" .env | tail -n1 | sed -E "s/^\s*$1\s*=\s*//; s/^\"//; s/\"\s*$//" ); echo "${v:-$2}"; }
awsargs() {  # $1 = it for what asks a person something; otherwise no terminal (piped output stays clean)
  t="-i"; [ "$1" = it ] && [ -t 0 ] && t="-it"
  # Under aws-vault (aws-vault exec <profile> -- ./run.sh deploy): pass its short-lived keys on by name only.
  if [ -n "$AWS_ACCESS_KEY_ID" ] && [ -n "$AWS_SESSION_TOKEN" ]; then
    echo "run --rm $t -e AWS_REGION=$REGION -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN"; return
  fi
  p=$(dotenv AWS_PROFILE); [ -n "$p" ] || { echo "Run under aws-vault, or set AWS_PROFILE in .env and ./run.sh aws-login" >&2; exit 1; }
  echo "run --rm $t -v $HOME/.aws:/root/.aws -e AWS_PROFILE=$p -e AWS_REGION=$REGION"
}
awscli() { mode=$1; shift; docker $(awsargs "$mode") "$AWS_IMAGE" "$@"; }
tf() { dir=$1; shift; docker $(awsargs it) -v "$PWD:/work" -w "/work/$dir" $TFVARS "$TF_IMAGE" "$@"; }
account() { awscli no sts get-caller-identity --query Account --output text | tr -d '\r'; }
tf_init() { tf infra/main init -input=false -reconfigure -backend-config="bucket=crossexam-tfstate-$1" -backend-config=key=main.tfstate \
              -backend-config=region=$REGION -backend-config=use_lockfile=true -backend-config=encrypt=true; }
image_tag() { t=$(git rev-parse --short=12 HEAD); [ -n "$(git status --porcelain)" ] && t="$t-$(date +%Y%m%d-%H%M%S)"; echo "$t"; }
main_vars() {  # $1 = image tag
  cidr=$(dotenv ALLOWED_CIDR); [ -n "$cidr" ] || cidr="$(curl -s https://checkip.amazonaws.com | tr -d '\n')/32"
  TFVARS="-e TF_VAR_image_tag=$1 -e TF_VAR_allowed_cidr=$cidr -e TF_VAR_llm_provider=$(dotenv AWS_LLM_PROVIDER fake)"
}

case "${1:-help}" in
  setup)
    if [ -f .env ]; then echo ".env already exists: left unchanged"; else cp .env.example .env && echo "Created .env: fill in the AWS settings (and the model key for a real run)"; fi ;;
  build) build && echo "Built crossexam:dev" ;;
  # The tests, with the scripted fake model and fake S3, SQS and DynamoDB (moto): no key, no AWS account.
  test) shift; run python -m pytest "$@" ;;
  aws-login) awscli it sso login --use-device-code ;;
  aws) shift; awscli it "$@" ;;
  aws-bootstrap) shift; e=$(dotenv ALERT_EMAIL); [ -n "$e" ] || { echo "Set ALERT_EMAIL in .env" >&2; exit 1; }
    tf infra/bootstrap init -input=false; TFVARS="-e TF_VAR_alert_email=$e" tf infra/bootstrap apply "$@" ;;
  deploy) shift; acct=$(account); tag=$(image_tag); main_vars "$tag"
    if [ "$(dotenv AWS_LLM_PROVIDER fake)" = openrouter ]; then
      OPENROUTER_API_KEY=$(dotenv OPENROUTER_API_KEY); export OPENROUTER_API_KEY
      [ -n "$OPENROUTER_API_KEY" ] || { echo "AWS_LLM_PROVIDER=openrouter needs OPENROUTER_API_KEY in .env" >&2; exit 1; }
      docker $(awsargs no) -e OPENROUTER_API_KEY --entrypoint sh "$AWS_IMAGE" -c \
        'aws ssm put-parameter --name /crossexam/openrouter-api-key --type SecureString --overwrite --value "$OPENROUTER_API_KEY" >/dev/null && echo "model key in SSM"'
    fi
    bash scripts/build-image.sh "$tag"   # build + push first: Terraform in a container cannot run image.tf's build
    TFVARS_SAVED=$TFVARS; TFVARS=""; tf_init "$acct"; TFVARS=$TFVARS_SAVED
    tf infra/main apply "$@"; tf infra/main output url ;;
  aws-destroy) shift; acct=$(account); tf_init "$acct"; main_vars none; tf infra/main destroy "$@" ;;
  tf) shift; main_vars "$(image_tag)"; tf infra/main "$@" ;;
  *) echo "Usage: ./run.sh {setup|build|test [pytest args]|aws-login|aws-bootstrap|deploy|aws-destroy|tf <args>|aws <args>}" ;;
esac
