# The originals: every uploaded file, by its SHA-256 (app/ingestion/storage.py's S3Storage).
# Private: nobody reads the bucket directly; the API serves originals itself.

resource "aws_s3_bucket" "originals" {
  bucket        = "${local.name}-originals-${local.account_id}-${var.region}" # names are global
  force_destroy = true                                                        # `destroy` empties and deletes it: a learning deploy keeps no documents
}

resource "aws_s3_bucket_public_access_block" "originals" {
  bucket                  = aws_s3_bucket.originals.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "originals" {
  bucket = aws_s3_bucket.originals.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
