# The app's image, built and pushed by `terraform apply` itself (scripts/build-image.sh), into the ECR repository
# the bootstrap stack keeps, for linux/arm64 (AgentCore Runtime runs only ARM64; the ECS task and the Lambdas use the
# same image on Graviton). Docker Desktop must be running when you apply; on an x86 machine it builds by emulation.
#
# The tag is a hash of every file that goes into the image (below). Same files, same tag: nothing is built, and
# the functions and the ECS task keep their image. A changed file, a new tag: `plan` shows the build and every
# function and the task moving to the new image, and `apply` builds and pushes it first (they reference the
# build's output, so they wait for it). The script also skips a tag that is already in ECR, so destroying and
# re-applying the stack in a new session does not rebuild an unchanged image.
#
# image_tag (a variable) overrides all of this: set, it names an image already in ECR and nothing is built.
# `.\run.ps1 deploy` does that: it runs Terraform in a container, which has no Docker to build with, so it builds
# first and passes the tag.

locals {
  repo_root = abspath("${path.module}/../..")

  # What the Dockerfile copies into the image (.dockerignore keeps the rest out). Python's byte-code caches
  # are left out of the hash: they change without the code changing.
  image_files = sort(concat(
    [for f in fileset(local.repo_root, "app/**") : f if !strcontains(f, "__pycache__")],
    tolist(fileset(local.repo_root, "web/src/**")),
    tolist(fileset(local.repo_root, "demo-data/**")),
    ["Dockerfile", ".dockerignore", "requirements.txt", "alembic.ini",
    "web/index.html", "web/package.json", "web/package-lock.json", "web/tsconfig.json", "web/vite.config.ts"],
  ))
  # image_refresh goes into the hash too: Debian's security fixes arrive without any file here changing, so
  # bumping it (e.g. to today's date) is how an unchanged app gets a rebuilt, patched image.
  content_tag = substr(sha1(join(",", concat([for f in local.image_files : "${f}:${filemd5("${local.repo_root}/${f}")}"],
  ["refresh:${var.image_refresh}"]))), 0, 12)

  # On Windows a bare `bash` can be WSL's, with its own Docker and no AWS sign-in: use Git Bash explicitly.
  is_windows = can(regex("^[A-Za-z]:", local.repo_root))
  bash_path  = coalesce(var.bash_path, local.is_windows ? "C:/Program Files/Git/bin/bash.exe" : "bash")

  repository_url = "${local.account_id}.dkr.ecr.${var.region}.amazonaws.com/${local.name}"
}

resource "terraform_data" "image" {
  count            = var.image_tag == "" ? 1 : 0
  input            = local.content_tag
  triggers_replace = [local.content_tag]

  provisioner "local-exec" {
    interpreter = [local.bash_path, "-c"]
    working_dir = local.repo_root
    command     = "bash scripts/build-image.sh ${local.content_tag}"
    environment = { AWS_REGION = var.region }
  }
}

locals {
  # The functions and the ECS task use this. Referencing the build's output makes them wait for the push.
  image = "${local.repository_url}:${var.image_tag != "" ? var.image_tag : terraform_data.image[0].output}"
}
