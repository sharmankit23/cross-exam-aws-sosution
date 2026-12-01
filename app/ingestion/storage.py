"""Where the original files are kept.

The rest of the code asks for put() and get() and never names a folder or a bucket, so the
store can change without touching it. Two stores, picked by STORAGE_BACKEND:

  local   a folder. The tests.
  s3      an S3 bucket. On AWS the API and each Lambda are separate machines with
          their own disks, so a file the API stored on its disk could never be read by a Lambda.

Files are stored under their fingerprint, so the same bytes are stored once, whatever they are
called, and a name can never overwrite another file. Both stores use the same key:
`<first 2 hex>/<sha256><suffix>`.

Get() returns the BYTES, not a path. A path only exists on one machine; bytes can come
from anywhere.
"""

from __future__ import annotations

from pathlib import Path

from app.config import settings


def key(sha256: str, name: str) -> str:
    """Where a file lives inside the store: by fingerprint, keeping only the name's suffix."""
    return f"{sha256[:2]}/{sha256}{Path(name).suffix.lower()}"


class LocalStorage:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put(self, sha256: str, name: str, data: bytes) -> None:
        """Store the bytes (once)."""
        p = self.root / key(sha256, name)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(p)  # appears complete or not at all

    def get(self, sha256: str, name: str) -> bytes | None:
        p = self.root / key(sha256, name)
        return p.read_bytes() if p.exists() else None


class S3Storage:
    """The same two calls on an S3 bucket.

    Who may use the bucket is not in the code: on AWS the task's IAM role grants it (no keys
    anywhere); in the tests a fake S3 (moto) accepts any key. boto3 finds either by itself.
    """

    def __init__(self, bucket: str, prefix: str = "", endpoint_url: str = ""):
        import boto3
        from botocore.config import Config

        self.bucket, self.prefix = bucket, prefix
        self.s3 = boto3.client("s3", endpoint_url=endpoint_url or None,
                               config=Config(retries={"mode": "standard", "max_attempts": 5},
                                             connect_timeout=5, read_timeout=30))

    def _key(self, sha256: str, name: str) -> str:
        return self.prefix + key(sha256, name)

    def _exists(self, k: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.s3.head_object(Bucket=self.bucket, Key=k)
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise  # no permission, no bucket: say so, do not pretend the file is missing

    def put(self, sha256: str, name: str, data: bytes) -> None:
        """Store the bytes (once). An upload stores each file, and reading it stores it again
        (ingest_bytes keeps older rows' originals): the HEAD avoids sending the bytes twice.
        S3 writes an object whole or not at all, so no temporary name is needed."""
        k = self._key(sha256, name)
        if not self._exists(k):
            self.s3.put_object(Bucket=self.bucket, Key=k, Body=data)

    def get(self, sha256: str, name: str) -> bytes | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self._key(sha256, name))["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None


def make_storage():
    """The store STORAGE_BACKEND names. Checked here, not in the settings: only processes that keep files (the
    API, the Lambdas) import this module, and they fail at start without a bucket; the screen's server, which
    never touches a file, does not need one."""
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise ValueError("STORAGE_BACKEND=s3 needs S3_BUCKET")
        return S3Storage(settings.s3_bucket, settings.s3_prefix, settings.s3_endpoint_url)
    return LocalStorage(settings.storage_dir)


storage = make_storage()
