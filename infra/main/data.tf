# The database: the smallest size, in one Availability Zone, with no public IP.
#
# It is built for a stack that is destroyed after each session: no final snapshot, no deletion
# protection, no automatic backups. Destroying the stack DELETES the database. That is the point here
# (a learning deploy keeps nothing and costs nothing overnight); a real one would turn all three on.

# ---- PostgreSQL 16 (RDS) ----
resource "aws_db_subnet_group" "db" {
  name       = local.name
  subnet_ids = local.subnets
}

resource "aws_db_instance" "db" {
  identifier     = local.name
  engine         = "postgres"
  engine_version = var.postgres_version
  instance_class = var.db_instance_class

  allocated_storage = 20 # GB, the smallest gp3 size
  storage_type      = "gp3"
  storage_encrypted = true

  db_name  = "crossexam"
  username = "crossexam"
  password = random_password.db.result # also in SSM (secrets.tf), where the tasks read it

  db_subnet_group_name   = aws_db_subnet_group.db.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = false

  # pgvector: no setting needed. It ships with RDS PostgreSQL; the API's start runs
  # CREATE EXTENSION IF NOT EXISTS vector (app/db/session.py), which the master user may do.
  # TLS: RDS PostgreSQL 16's default parameter group has rds.force_ssl = 1; the tasks connect with
  # DB_SSLMODE=require.

  backup_retention_period    = 0    # no automatic backups (see the top of this file)
  skip_final_snapshot        = true # `destroy` does not leave a snapshot behind (it would keep costing)
  deletion_protection        = false
  apply_immediately          = true
  auto_minor_version_upgrade = true
}
