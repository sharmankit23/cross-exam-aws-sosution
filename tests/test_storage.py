"""What the cloud changes, checked without the cloud.

  * Both stores keep the same promise: bytes in, the same bytes out, stored once, under the fingerprint.
  * With S3 (a fake one, moto, in this process) an upload goes the whole way: the API stores the bytes,
    the reader takes them from S3, the screen's "original" link serves them from S3.
  * The database address built from parts survives any password, and keeps sslmode.
  * Trace links in X-Ray's form.

This module runs after test_end_to_end (files run in name order): it re-uploads a demo file, which the
month end must still see as new.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import as_user

DEMO = Path("demo-data/files")
BUCKET = "crossexam-test-originals"


@pytest.fixture
def fake_s3(monkeypatch):
    """A fake S3 in this process, with the bucket Terraform would make. No network, no account."""
    from moto import mock_aws

    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        import boto3

        s3 = boto3.client("s3")
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        yield s3


def _stores(tmp_path, fake_s3):
    from app.ingestion.storage import LocalStorage, S3Storage

    return {"local": LocalStorage(tmp_path), "s3": S3Storage(BUCKET, "originals/")}


@pytest.mark.parametrize("kind", ["local", "s3"])
def test_both_stores_keep_the_same_promise(kind, tmp_path, fake_s3):
    store = _stores(tmp_path, fake_s3)[kind]
    sha = "ab" + "0" * 62
    assert store.get(sha, "invoice.PDF") is None, "nothing yet: None, not an error"
    store.put(sha, "invoice.PDF", b"%PDF-1.7 first")
    store.put(sha, "another name.pdf", b"%PDF-1.7 second")  # same fingerprint: stored once, never overwritten
    assert store.get(sha, "whatever.pdf") == b"%PDF-1.7 first", "found by fingerprint and suffix, not by name"


def test_s3_keys_and_one_upload_per_file(fake_s3):
    from app.ingestion.storage import S3Storage

    store, puts = S3Storage(BUCKET, "originals/"), []
    real_put = store.s3.put_object
    store.s3.put_object = lambda **kw: puts.append(kw["Key"]) or real_put(**kw)
    sha = "cd" + "1" * 62
    for _ in range(3):
        store.put(sha, "Lorry Receipt.JPG", b"\xff\xd8 jpeg")
    assert puts == [f"originals/cd/{sha}.jpg"], "the bytes go up once; later puts only ask (HEAD)"
    keys = [o["Key"] for o in fake_s3.list_objects_v2(Bucket=BUCKET)["Contents"]]
    assert keys == [f"originals/cd/{sha}.jpg"]


def test_s3_without_its_bucket_fails_loudly(fake_s3):
    from botocore.exceptions import ClientError

    from app.ingestion.storage import S3Storage

    with pytest.raises(ClientError):  # a wrong bucket or a missing permission is not "file not found"
        S3Storage("no-such-bucket").put("ef" + "2" * 62, "a.pdf", b"x")


def test_an_upload_goes_through_s3_end_to_end(api, queue, fake_s3, monkeypatch):
    """The API stores the upload in S3, the reader takes it from S3, the screen's link serves it from S3."""
    import app.api.main as api_module
    import app.services.pipeline as pipeline
    from app.ingestion.storage import S3Storage, key

    s3_store = S3Storage(BUCKET, "originals/")
    monkeypatch.setattr(pipeline, "storage", s3_store)
    monkeypatch.setattr(api_module, "storage", s3_store)

    f = DEMO / "0003_ewaybill.json"
    data = f.read_bytes()
    r = api.post("/batches", files=[("files", (f.name, data))], data={"name": "via S3", "priority": "urgent"},
                 headers=as_user("meera"))
    assert r.status_code == 202
    queue.drain()
    [item] = api.get(f"/batches/{r.json()['id']}").json()["items"]
    assert item["status"] in ("read", "known"), item  # known when the month end ran first in this session

    import hashlib

    sha = hashlib.sha256(data).hexdigest()
    body = fake_s3.get_object(Bucket=BUCKET, Key="originals/" + key(sha, f.name))["Body"].read()
    assert body == data, "the bytes are in the bucket, under the fingerprint"

    original = api.get(f"/files/{item['file_id']}/original")
    assert original.status_code == 200 and original.content == data, "served from S3, not from a disk"
    assert original.headers["content-type"].startswith("application/json")
    assert original.headers["content-disposition"] == "inline; filename*=utf-8''0003_ewaybill.json"


def test_database_address_from_parts():
    import psycopg
    from sqlalchemy.engine import make_url

    from app.config import Settings

    pw = "p@ss:w/rd#?%1"  # every character that breaks a hand-written URL
    s = Settings(db_host="crossexam.abc.ap-south-1.rds.amazonaws.com", db_password=pw, db_sslmode="require")
    url = make_url(s.database_url)
    assert (url.drivername, url.host, url.port, url.database, url.username) == \
        ("postgresql+psycopg", "crossexam.abc.ap-south-1.rds.amazonaws.com", 5432, "crossexam", "crossexam")
    assert url.password == pw and url.query["sslmode"] == "require"
    # The checkpointer hands the same address to psycopg directly: libpq must read it the same way.
    info = psycopg.conninfo.conninfo_to_dict(s.database_url.replace("postgresql+psycopg://", "postgresql://", 1))
    assert info["password"] == pw and info["sslmode"] == "require"
    assert Settings().database_url.startswith("postgresql+psycopg://"), "no DB_HOST: DATABASE_URL as before"


def test_s3_needs_a_bucket_where_files_are_kept(monkeypatch):
    from app.config import Settings
    from app.ingestion import storage

    monkeypatch.setattr(storage, "settings", Settings(storage_backend="s3", s3_bucket=""))
    with pytest.raises(ValueError, match="S3_BUCKET"):
        storage.make_storage()


def test_the_screen_server_starts_with_only_its_own_settings():
    """The web container gets API_URL, SERVICE_NAME and LOG_FORMAT and nothing else (infra/main/ecs.tf): loading the
    settings must not demand what only the API and the Lambdas need."""
    import subprocess
    import sys

    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONPATH": ".", "API_URL": "http://localhost:8000",
           "SERVICE_NAME": "web", "LOG_FORMAT": "json"}
    r = subprocess.run([sys.executable, "-c", "import app.ui.server"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]


def test_trace_links_in_xray_form(monkeypatch):
    import app.api.main as api_module
    from app.config import xray_trace_id

    tid = "0af7651916cd43dd8448eb211c80319c"
    assert xray_trace_id(tid) == "1-0af76519-16cd43dd8448eb211c80319c"
    monkeypatch.setattr(api_module.settings, "trace_url",
                        "https://ap-south-1.console.aws.amazon.com/cloudwatch/home?region=ap-south-1#xray:traces/{xray_trace_id}")
    assert api_module._trace_url(tid).endswith("#xray:traces/1-0af76519-16cd43dd8448eb211c80319c")
    monkeypatch.setattr(api_module.settings, "trace_url", "http://traces.test/{trace_id}")
    assert api_module._trace_url(tid) == f"http://traces.test/{tid}", "the plain form still works"


@pytest.mark.parametrize("method,path,allowed", [
    ("GET", "/numbers", True), ("GET", "/ops", True), ("GET", "/stats", True), ("GET", "/packs/3", True),
    ("POST", "/numbers", False), ("GET", "/readyz", False), ("GET", "/audit", False), ("GET", "/docs", False),
])
def test_the_screen_forwards_only_what_it_uses(method, path, allowed):
    """The screen's server (app/ui/server.py) forwards a fixed list of API calls: the Numbers view's two, not
    the internal ones (readiness, the whole audit log, the API's own docs)."""
    import re

    from app.ui.server import ALLOWED

    assert any(method == m and re.fullmatch(p, path) for m, p in ALLOWED) is allowed
