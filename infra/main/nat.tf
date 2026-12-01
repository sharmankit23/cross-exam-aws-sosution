# The way out of the private subnets (STEP.md, decision 2): the Lambdas must reach OpenRouter, which no VPC
# endpoint can stand in for. Two kinds, picked by nat_type:
#
#   instance  (default) a t4g.nano with Amazon Linux 2023 that forwards and masquerades the private subnets'
#             traffic: a few US$ a month, and destroyed with the stack like everything else. Plain Amazon Linux,
#             no third-party image: the whole set-up is the user data below.
#   gateway   AWS's managed NAT Gateway: more per hour, nothing to look after, scales by itself.
#
# Either sits in a public subnet of the default VPC, with a public IP; nothing from the internet may open a
# connection to it (its security group admits only the Lambdas).

resource "aws_security_group" "nat" {
  name        = "${local.name}-nat"
  description = "NAT instance: in from the Lambdas only; out to the internet"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "nat_from_lambda" {
  security_group_id            = aws_security_group.nat.id
  referenced_security_group_id = aws_security_group.lambda.id
  ip_protocol                  = "-1"
}

resource "aws_vpc_security_group_egress_rule" "nat_out" {
  security_group_id = aws_security_group.nat.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# The newest Amazon Linux 2023 for ARM (Graviton), as AWS publishes it.
data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

resource "aws_instance" "nat" {
  count                       = var.nat_type == "instance" ? 1 : 0
  ami                         = data.aws_ssm_parameter.al2023_arm64.value
  instance_type               = var.nat_instance_type
  subnet_id                   = local.alb_subnets[0]
  associate_public_ip_address = true
  source_dest_check           = false # it forwards traffic that is neither from nor for itself
  vpc_security_group_ids      = [aws_security_group.nat.id]

  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }
  root_block_device {
    encrypted = true
  }

  # Forward packets, and rewrite their source to this instance's address on the way out (masquerade), with
  # nftables, which Amazon Linux 2023 has. No package to install: `dnf install` on a t4g.nano (512 MB) ran out of
  # memory loading the package index, the script stopped there, and nothing in the private subnets could get out.
  # Should nft ever be missing, it is installed after adding swap. No filter rules: the security groups decide who
  # may talk. The rules are kept in nftables' own config, so a reboot loads them again. `set -x`: each command is
  # in the instance's console output (EC2 console: Actions > Monitor > Get system log).
  user_data = <<-EOT
    #!/bin/bash
    set -euxo pipefail
    echo "net.ipv4.ip_forward = 1" > /etc/sysctl.d/90-nat.conf
    sysctl -p /etc/sysctl.d/90-nat.conf
    if ! command -v nft >/dev/null; then
      fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
      dnf install -y nftables
    fi
    OUT=$(ip route show default | awk '{print $5}' | head -n1)
    mkdir -p /etc/nftables
    cat > /etc/nftables/crossexam-nat.nft <<NFT
    table ip crossexam_nat {
      chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        oifname "$OUT" masquerade
      }
    }
    NFT
    nft -f /etc/nftables/crossexam-nat.nft
    grep -qs crossexam-nat /etc/sysconfig/nftables.conf || echo 'include "/etc/nftables/crossexam-nat.nft"' >> /etc/sysconfig/nftables.conf
    systemctl enable nftables
    echo "crossexam NAT ready on $OUT"
  EOT

  user_data_replace_on_change = true
  lifecycle {
    ignore_changes = [ami] # a newer Amazon Linux must not replace the NAT in the middle of a session
  }
  tags = { Name = "${local.name}-nat" }
}

resource "aws_eip" "nat" {
  count  = var.nat_type == "gateway" ? 1 : 0
  domain = "vpc"
}

resource "aws_nat_gateway" "nat" {
  count         = var.nat_type == "gateway" ? 1 : 0
  allocation_id = aws_eip.nat[0].id
  subnet_id     = local.alb_subnets[0]
  tags          = { Name = "${local.name}-nat" }
}
