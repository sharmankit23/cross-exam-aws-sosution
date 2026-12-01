# The network: AWS's default VPC, read, not created. Every account has one per region,
# with one public subnet per Availability Zone (ap-south-1a/b/c).
#
# Why no NAT Gateway: the tasks get a public IP of their own (assign_public_ip in ecs.tf), so they reach
# ECR, SSM, CloudWatch and OpenRouter directly. A NAT Gateway would cost more per hour than all
# the tasks together. What keeps them safe is not a private subnet but the security groups below: nothing
# from the internet may open a connection to a task or the database. (The Lambdas and AgentCore Runtime
# must sit inside the VPC to reach the database: they get private subnets and a NAT.)
#
#   internet --80--> [alb]  --8080--> [tasks] --5432--> [db]
#   (one IP only)                        +--443--> ECR, SSM, S3, SQS, CloudWatch, X-Ray

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

locals {
  subnets = sort(data.aws_subnets.default.ids)
  # A load balancer needs two Availability Zones. Two, not three: each one costs a public IP an hour.
  alb_subnets = slice(local.subnets, 0, 2)
}

# ---- the load balancer: port 80 from one address ----
resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "The load balancer: HTTP from allowed_cidr only"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "alb_http" {
  security_group_id = aws_security_group.alb.id
  description       = "The screen, from one IP"
  cidr_ipv4         = var.allowed_cidr
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
}

resource "aws_vpc_security_group_egress_rule" "alb_to_tasks" {
  security_group_id            = aws_security_group.alb.id
  description                  = "To the web container only"
  referenced_security_group_id = aws_security_group.tasks.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

# ---- the tasks: in only from the load balancer, out to anywhere (they call AWS and OpenRouter) ----
resource "aws_security_group" "tasks" {
  name        = "${local.name}-tasks"
  description = "ECS tasks: the screen from the load balancer; nothing else in"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "tasks_from_alb" {
  security_group_id            = aws_security_group.tasks.id
  description                  = "The screen (web container)"
  referenced_security_group_id = aws_security_group.alb.id
  ip_protocol                  = "tcp"
  from_port                    = 8080
  to_port                      = 8080
}

resource "aws_vpc_security_group_egress_rule" "tasks_out" {
  security_group_id = aws_security_group.tasks.id
  description       = "AWS APIs and the database"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# ---- the database: only the tasks may connect; no public IP (data.tf) ----
resource "aws_security_group" "db" {
  name        = "${local.name}-db"
  description = "PostgreSQL: from the tasks only"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "db_from_tasks" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_security_group.tasks.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

# ---- the private side: where the Lambdas (and AgentCore Runtime) run ----
# A Lambda inside a VPC never gets a public IP, so it needs a private subnet whose way out is a NAT (nat.tf):
# OpenRouter, SQS, SSM and CloudWatch Logs are reached through it. S3 and DynamoDB are reached through gateway
# endpoints instead: free, and their traffic stays inside AWS.
#
#   [lambda] --5432--> [db]
#      |  --> S3, DynamoDB (gateway endpoints)
#      +---> [nat] --> internet: OpenRouter, SQS, SSM, CloudWatch Logs

data "aws_subnet" "public" {
  for_each = toset(local.alb_subnets)
  id       = each.value
}

resource "aws_subnet" "private" {
  count                   = 2
  vpc_id                  = data.aws_vpc.default.id
  cidr_block              = var.private_subnet_cidrs[count.index]
  availability_zone       = data.aws_subnet.public[local.alb_subnets[count.index]].availability_zone
  map_public_ip_on_launch = false
  tags                    = { Name = "${local.name}-private-${count.index}" }
}

resource "aws_route_table" "private" {
  vpc_id = data.aws_vpc.default.id
  tags   = { Name = "${local.name}-private" }
}

resource "aws_route" "private_out" {
  route_table_id         = aws_route_table.private.id
  destination_cidr_block = "0.0.0.0/0"
  network_interface_id   = var.nat_type == "instance" ? aws_instance.nat[0].primary_network_interface_id : null
  nat_gateway_id         = var.nat_type == "gateway" ? aws_nat_gateway.nat[0].id : null
}

resource "aws_route_table_association" "private" {
  count          = 2
  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

resource "aws_vpc_endpoint" "gateway" {
  for_each          = toset(["s3", "dynamodb"])
  vpc_id            = data.aws_vpc.default.id
  service_name      = "com.amazonaws.${var.region}.${each.key}"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.private.id]
}

resource "aws_security_group" "lambda" {
  name        = "${local.name}-lambda"
  description = "Lambdas: nothing in; out to the database, the NAT and the endpoints"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_egress_rule" "lambda_out" {
  security_group_id = aws_security_group.lambda.id
  description       = "The database, and everything else through the NAT"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_vpc_security_group_ingress_rule" "db_from_lambda" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_security_group.lambda.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}
