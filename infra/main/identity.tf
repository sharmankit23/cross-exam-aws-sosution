# The agents' model key in AgentCore Identity (app/workers/identity.py). Everything else (the Lambdas, the API)
# keeps reading it from SSM; the agents in Runtime get it from Identity's token vault instead, and their role can
# no longer read the SSM parameter.
#
#   SSM /crossexam/openrouter-api-key ──(ephemeral read at apply)──► credential provider crossexam-openrouter
#                                                                        └─ the key, in a Secrets Manager secret
#                                                                           AgentCore creates and owns
#   Runtime ──GetResourceApiKey(workload token, crossexam-openrouter)──► the key
#
# The key never enters Terraform's state: the SSM parameter is read as an EPHEMERAL value (used during the run,
# never stored) and given to a WRITE-ONLY argument (sent to AWS, never stored). Terraform therefore cannot tell
# when the key has changed: after changing it in .env during a session, raise openrouter_key_version. A new stack
# (each session) always takes the key that is in SSM.
#
# The workload identity: the agents prove who they are with a workload access token. Runtime makes a workload
# identity for every runtime and can pass a token for it with each call; whether it does for a caller signed in
# by IAM (our agent Lambda) the docs do not say. So the stack also makes one of its own, crossexam-agents, which
# the server asks a token for when none arrives. Identity costs nothing when used from Runtime or Gateway; the
# secret behind the provider is an ordinary Secrets Manager secret (about US$0.40 a month, pro rata).

locals {
  key_from_identity = var.llm_provider == "openrouter"
}

ephemeral "aws_ssm_parameter" "openrouter" {
  count           = local.key_from_identity ? 1 : 0
  arn             = local.openrouter_key_arn
  with_decryption = true
}

resource "aws_bedrockagentcore_api_key_credential_provider" "openrouter" {
  count              = local.key_from_identity ? 1 : 0
  name               = "${local.name}-openrouter"
  api_key_wo         = ephemeral.aws_ssm_parameter.openrouter[0].value
  api_key_wo_version = var.openrouter_key_version
}

resource "aws_bedrockagentcore_workload_identity" "agents" {
  count = local.key_from_identity ? 1 : 0
  name  = "${local.name}-agents"
}

locals {
  identity_directory = "arn:aws:bedrock-agentcore:${var.region}:${local.account_id}:workload-identity-directory/default"
  # the runtime's own workload identity is named after it (crossexam_agents-<suffix>); ours is crossexam-agents
  agent_workload_identities = local.key_from_identity ? [
    aws_bedrockagentcore_workload_identity.agents[0].workload_identity_arn,
    "${local.identity_directory}/workload-identity/${local.name}_agents-*",
  ] : []
}
