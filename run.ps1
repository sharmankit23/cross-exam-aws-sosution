# Windows entry point (PowerShell). macOS / Linux: run.sh (same commands).
# Usage: .\run.ps1 setup | build | test [pytest args]
#        AWS: aws-login | aws-bootstrap | deploy [terraform args] | aws-destroy | tf <args> | aws <args>
# CrossExam runs on AWS; the only thing that runs on this machine is the test suite (in Docker).
param(
    [string]$Command = "help",
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
# docker compose writes progress ("Creating", "Started") to stderr. Windows PowerShell 5.1 would turn
# those lines into errors under "Stop", so docker calls run under "Continue" and exit codes are checked.
$DockerPref = "Continue"

function Build-Image {
    $ErrorActionPreference = $DockerPref
    docker compose build -q app | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "docker build failed" }
}

# The tests run in the image through docker compose, next to their database ("db"). compose starts the
# database first and waits until it is ready. The repo is mounted at /app.
function Run-InContainer([string[]]$CmdArgs, [switch]$Interactive) {
    Build-Image
    $ErrorActionPreference = $DockerPref
    $composeArgs = @("run", "--rm")
    if (-not $Interactive) { $composeArgs += "-T" }  # no terminal needed: works in CI too
    docker compose @composeArgs app @CmdArgs
    exit $LASTEXITCODE
}

# ---- AWS. Terraform and the AWS CLI run in Docker (pinned images), so nothing is installed here. ----
# They sign in with an SSO profile from ~/.aws/config (AWS_PROFILE in .env; `aws-login` refreshes it).
$TfImage = "hashicorp/terraform:1.17.2"
$AwsImage = "amazon/aws-cli:2.42.4"
$Region = "ap-south-1"

function Get-DotEnv([string]$Name, [string]$Default = "") {
    if (Test-Path .env) {
        $line = Get-Content .env | Where-Object { $_ -match "^\s*$Name\s*=" } | Select-Object -Last 1
        if ($line) { $v = ($line -replace "^\s*$Name\s*=\s*", "").Trim().Trim('"'); if ($v) { return $v } }
    }
    return $Default
}

function Assert-Ok([string]$What) { if ($LASTEXITCODE -ne 0) { throw "$What failed (exit $LASTEXITCODE)" } }

# -Tty only for what asks a person something (the SSO code, "apply? yes"): a terminal would also add a carriage
# return to output that is piped on, such as the ECR password.
function Get-AwsArgs([switch]$Tty) {
    $t = if ($Tty -and -not [Console]::IsInputRedirected) { "-it" } else { "-i" }
    $base = @("run", "--rm", $t, "-e", "AWS_REGION=$Region")
    # Started under aws-vault (`aws-vault exec <profile> -- .\run.ps1 deploy`): its short-lived keys are in this
    # process's environment. They are handed on by name (-e NAME, no value), so they appear on no command line.
    if ($env:AWS_ACCESS_KEY_ID -and $env:AWS_SESSION_TOKEN) {
        return $base + @("-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY", "-e", "AWS_SESSION_TOKEN")
    }
    # Otherwise an SSO profile: ~/.aws is mounted writable, because a login writes its token to ~/.aws/sso/cache.
    $awsProfile = Get-DotEnv "AWS_PROFILE"
    if (-not $awsProfile) { throw "Run under aws-vault (aws-vault exec <profile> -- .\run.ps1 ...) or set AWS_PROFILE in .env and .\run.ps1 aws-login" }
    return $base + @("-v", "$HOME\.aws:/root/.aws", "-e", "AWS_PROFILE=$awsProfile")
}

function Invoke-Aws([string[]]$AwsArgs, [switch]$Tty) { $a = Get-AwsArgs -Tty:$Tty; docker @a $AwsImage @AwsArgs }

# Terraform in a folder of infra/ (infra/main or infra/bootstrap), with the repo at /work.
function Invoke-Tf([string]$Dir, [string[]]$TfArgs, [hashtable]$Vars = @{}) {
    $a = Get-AwsArgs -Tty
    $a += @("-v", "${PSScriptRoot}:/work", "-w", "/work/$Dir")
    foreach ($k in $Vars.Keys) { $a += @("-e", "TF_VAR_$k=$($Vars[$k])") }
    docker @a $TfImage @TfArgs
}

function Get-AccountId { $id = Invoke-Aws @("sts", "get-caller-identity", "--query", "Account", "--output", "text"); Assert-Ok "aws sts get-caller-identity (signed in? .\run.ps1 aws-login)"; return "$id".Trim() }

# The main stack keeps its state in the bootstrap stack's bucket; init is quick when nothing changed.
function Initialize-Main([string]$Account) {
    Invoke-Tf "infra/main" @("init", "-input=false", "-reconfigure", "-backend-config=bucket=crossexam-tfstate-$Account",
        "-backend-config=key=main.tfstate", "-backend-config=region=$Region", "-backend-config=use_lockfile=true", "-backend-config=encrypt=true") | Out-Host
    Assert-Ok "terraform init"
}

# The image tag: the commit, plus the time when the tree has changes (ECR tags are immutable).
function Get-ImageTag { $t = "$(git rev-parse --short=12 HEAD)".Trim(); if (git status --porcelain) { $t += "-" + (Get-Date -Format "yyyyMMdd-HHmmss") }; return $t }

# The screen opens only for this machine's public address (or ALLOWED_CIDR in .env).
function Get-AllowedCidr { $c = Get-DotEnv "ALLOWED_CIDR"; if ($c) { return $c }; return "$((Invoke-RestMethod -Uri https://checkip.amazonaws.com).Trim())/32" }

function Get-MainVars([string]$Tag) { return @{ image_tag = $Tag; allowed_cidr = (Get-AllowedCidr); llm_provider = (Get-DotEnv "AWS_LLM_PROVIDER" "fake") } }

if ($Command -in @("aws", "aws-login", "aws-bootstrap", "deploy", "aws-destroy", "tf")) { $ErrorActionPreference = $DockerPref }

switch ($Command) {
    "setup" {
        if (Test-Path .env) { Write-Output ".env already exists: left unchanged" }
        else { Copy-Item .env.example .env; Write-Output "Created .env: fill in the AWS settings (and the model key for a real run)" }
    }
    "build" { Build-Image; Write-Output "Built crossexam:dev" }
    # The tests, with the scripted fake model and fake S3, SQS and DynamoDB (moto): no key, no AWS account.
    # Extra words go to pytest, e.g. .\run.ps1 test -k export
    "test"  { Run-InContainer (@("python", "-m", "pytest") + $Rest) }
    # ---- AWS ----
    # Sign in (SSO, in a browser on any device: the CLI prints a code). Lasts hours; run again when it expires.
    "aws-login" { Invoke-Aws @("sso", "login", "--use-device-code") -Tty; exit $LASTEXITCODE }
    # The AWS CLI as is, e.g. .\run.ps1 aws ecs list-services --cluster crossexam
    "aws"   { Invoke-Aws $Rest -Tty; exit $LASTEXITCODE }
    # Once: the state bucket, the image repository and the budget alert (infra/bootstrap/main.tf).
    "aws-bootstrap" {
        $email = Get-DotEnv "ALERT_EMAIL"
        if (-not $email) { throw "Set ALERT_EMAIL in .env: the budget alert mails it" }
        Invoke-Tf "infra/bootstrap" @("init", "-input=false") | Out-Host; Assert-Ok "terraform init"
        Invoke-Tf "infra/bootstrap" (@("apply") + $Rest) @{ alert_email = $email }; exit $LASTEXITCODE }
    # Build, push to ECR, put the model key in SSM (real model only), then terraform apply (shows the plan and asks).
    # Extra words go to terraform apply, e.g. -auto-approve. AWS_LLM_PROVIDER in .env:
    # fake (default: the scripted model, no key, US$0 for the model) or openrouter (real reading).
    "deploy" {
        $account = Get-AccountId
        $tag = Get-ImageTag
        $vars = Get-MainVars $tag
        if ($vars.llm_provider -eq "openrouter") {
            $env:OPENROUTER_API_KEY = Get-DotEnv "OPENROUTER_API_KEY"
            if (-not $env:OPENROUTER_API_KEY) { throw "AWS_LLM_PROVIDER=openrouter needs OPENROUTER_API_KEY in .env" }
            # The key reaches the container as an inherited variable (-e NAME, no value): not on any command line.
            $a = (Get-AwsArgs) + @("-e", "OPENROUTER_API_KEY", "--entrypoint", "sh")
            docker @a $AwsImage -c 'aws ssm put-parameter --name /crossexam/openrouter-api-key --type SecureString --overwrite --value "$OPENROUTER_API_KEY" >/dev/null && echo "model key in SSM"'
            Assert-Ok "putting the model key in SSM"
        }
        Write-Output "Screen open to $($vars.allowed_cidr), model: $($vars.llm_provider)"
        # Build and push first (scripts/build-image.sh), then pass the tag: Terraform runs in a container here, which
        # cannot run Docker for image.tf's own build. Git Bash, not WSL's bash.
        $bash = Join-Path $env:ProgramFiles "Git\bin\bash.exe"
        if (-not (Test-Path $bash)) { throw "Git Bash not found at $bash (scripts/build-image.sh needs it)" }
        & $bash scripts/build-image.sh $tag; Assert-Ok "scripts/build-image.sh"
        Initialize-Main $account
        Invoke-Tf "infra/main" (@("apply") + $Rest) $vars; Assert-Ok "terraform apply"
        Invoke-Tf "infra/main" @("output", "url"); exit $LASTEXITCODE }
    # Everything the main stack made goes (database and originals included); the bootstrap stack stays.
    "aws-destroy" {
        Initialize-Main (Get-AccountId)
        Invoke-Tf "infra/main" (@("destroy") + $Rest) (Get-MainVars "none"); exit $LASTEXITCODE }
    # Terraform on the main stack as is, e.g. .\run.ps1 tf output / tf plan / tf state list
    "tf"    { Invoke-Tf "infra/main" $Rest (Get-MainVars (Get-ImageTag)); exit $LASTEXITCODE }
    default { Write-Output "Usage: .\run.ps1 setup | build | test [pytest args] | aws-login | aws-bootstrap | deploy [terraform args] | aws-destroy | tf <args> | aws <args>" }
}
