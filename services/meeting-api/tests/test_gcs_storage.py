"""Tests for the native GCS storage backend (issue #1).

A fake google-cloud-storage client is injected into GCSStorageClient so these
tests need neither the SDK nor GCP credentials. The fake mirrors the real
download_as_bytes inclusive-end semantics, which is the load-bearing contract
for the 206/Range playback path.
"""

import logging

import pytest

from meeting_api import storage as storage_mod
from meeting_api.storage import GCSStorageClient, create_storage_client


# --------------------------------------------------------------------------
# Fake google-cloud-storage client
# --------------------------------------------------------------------------

class _FakeBlob:
    def __init__(self, store, counters, bucket, name):
        self._store = store
        self._counters = counters
        self._bucket = bucket
        self.name = name
        self.chunk_size = None

    @property
    def size(self):
        data = self._store.get((self._bucket, self.name))
        return len(data) if data is not None else None

    def _record_upload(self, method, timeout, retry):
        self._counters["uploads"].append(
            {"method": method, "name": self.name, "chunk_size": self.chunk_size, "timeout": timeout}
        )
        self._counters["upload_retries"].append(retry)

    def upload_from_string(self, data, content_type=None, timeout=60, retry=None):
        self._record_upload("upload_from_string", timeout, retry)
        self._store[(self._bucket, self.name)] = bytes(data)

    def upload_from_filename(self, src, content_type=None, timeout=60, retry=None):
        self._record_upload("upload_from_filename", timeout, retry)
        with open(src, "rb") as fh:
            self._store[(self._bucket, self.name)] = fh.read()

    def download_as_bytes(self, start=None, end=None):
        self._counters["download_as_bytes"] += 1
        data = self._store[(self._bucket, self.name)]
        if start is None and end is None:
            return data
        # Real google-cloud-storage treats `end` as INCLUSIVE.
        stop = (end + 1) if end is not None else None
        return data[start:stop]

    def download_to_filename(self, dest):
        with open(dest, "wb") as fh:
            fh.write(self._store[(self._bucket, self.name)])

    def delete(self):
        del self._store[(self._bucket, self.name)]

    def exists(self):
        return (self._bucket, self.name) in self._store

    def generate_signed_url(self, **kwargs):
        self._counters["signed_url_tokens"].append(kwargs.get("access_token"))
        return f"https://signed.example/{self._bucket}/{self.name}?sig=1"


class _FakeBucket:
    def __init__(self, store, counters, name):
        self._store = store
        self._counters = counters
        self.name = name

    def blob(self, path):
        return _FakeBlob(self._store, self._counters, self.name, path)

    def get_blob(self, path):
        self._counters["get_blob"] += 1
        if (self.name, path) in self._store:
            return _FakeBlob(self._store, self._counters, self.name, path)
        return None


class FakeGCSClient:
    def __init__(self):
        self.store = {}
        self.counters = {
            "download_as_bytes": 0,
            "get_blob": 0,
            "uploads": [],
            "upload_retries": [],
            "signed_url_tokens": [],
        }

    def bucket(self, name):
        return _FakeBucket(self.store, self.counters, name)

    def list_blobs(self, bucket, prefix=None, max_results=None):
        keys = sorted(
            name for (b, name) in self.store
            if b == bucket and (prefix is None or name.startswith(prefix))
        )
        if max_results is not None:
            keys = keys[:max_results]
        return [_FakeBlob(self.store, self.counters, bucket, k) for k in keys]


@pytest.fixture
def gcs():
    fake = FakeGCSClient()
    client = GCSStorageClient(bucket="test-bucket", client=fake)
    return client, fake


# --------------------------------------------------------------------------
# Range / size — the correctness traps
# --------------------------------------------------------------------------

def test_download_file_range_is_inclusive_single_byte(gcs):
    client, _ = gcs
    client.upload_file("k", b"0123456789", content_type="application/octet-stream")
    # Inclusive end: (0, 0) must return exactly ONE byte.
    assert client.download_file_range("k", 0, 0) == b"0"
    assert client.download_file_range("k", 2, 4) == b"234"
    assert client.download_file_range("k", 7, 9) == b"789"


def test_get_file_size_does_not_download_body(gcs):
    client, fake = gcs
    client.upload_file("k", b"0123456789")
    assert client.get_file_size("k") == 10
    # Must use metadata (get_blob), never fetch the body.
    assert fake.counters["download_as_bytes"] == 0
    assert fake.counters["get_blob"] >= 1


def test_get_file_size_missing_raises(gcs):
    client, _ = gcs
    with pytest.raises(FileNotFoundError):
        client.get_file_size("nope")


# --------------------------------------------------------------------------
# Existence / round-trip / listing
# --------------------------------------------------------------------------

def test_upload_download_roundtrip(gcs):
    client, _ = gcs
    client.upload_file("a/b/c", b"hello")
    assert client.download_file("a/b/c") == b"hello"


def test_file_exists(gcs):
    client, _ = gcs
    assert client.file_exists("missing") is False
    client.upload_file("present", b"x")
    assert client.file_exists("present") is True


def test_upload_and_download_file_path(gcs, tmp_path):
    client, _ = gcs
    src = tmp_path / "src.bin"
    src.write_bytes(b"streamed-bytes")
    client.upload_file_path("obj", str(src))
    dest = tmp_path / "dest.bin"
    client.download_file_to_path("obj", str(dest))
    assert dest.read_bytes() == b"streamed-bytes"


# --------------------------------------------------------------------------
# Upload chunking — large objects must fit a slow uplink (2026-12-16)
# --------------------------------------------------------------------------

def _clear_upload_env(monkeypatch):
    monkeypatch.delenv("GCS_UPLOAD_CHUNK_BYTES", raising=False)
    monkeypatch.delenv("GCS_UPLOAD_TIMEOUT_SECONDS", raising=False)


def test_uploads_send_8mib_chunks_with_a_per_request_timeout(monkeypatch, tmp_path):
    # SDK defaults send a 90 MB file as ONE 100 MiB request under a 60 s
    # timeout, which a ~0.4 MB/s uplink cannot finish. Both upload paths
    # must set an explicit chunk size and timeout instead.
    _clear_upload_env(monkeypatch)
    fake = FakeGCSClient()
    client = GCSStorageClient(bucket="test-bucket", client=fake)
    src = tmp_path / "audio.mp3"
    src.write_bytes(b"mp3")

    client.upload_file_path("a.mp3", str(src), content_type="audio/mpeg")
    client.upload_file("b.wav", b"wav", content_type="audio/wav")

    assert fake.counters["uploads"] == [
        {"method": "upload_from_filename", "name": "a.mp3", "chunk_size": 8 * 1024 * 1024, "timeout": 120.0},
        {"method": "upload_from_string", "name": "b.wav", "chunk_size": 8 * 1024 * 1024, "timeout": 120.0},
    ]


@pytest.mark.parametrize("timeout_raw", [None, "300"])
def test_upload_retry_budget_leaves_room_to_resend_a_timed_out_request(
    monkeypatch, tmp_path, timeout_raw
):
    # The SDK's default retry budget is 120 s per request. With a 120 s
    # request timeout, one stalled request used all of it and the whole
    # upload failed without a resend. The budget must outlast the timeout,
    # while keeping the SDK's own decision about which errors to retry.
    gcs_retry = pytest.importorskip("google.cloud.storage.retry")
    _clear_upload_env(monkeypatch)
    if timeout_raw is not None:
        monkeypatch.setenv("GCS_UPLOAD_TIMEOUT_SECONDS", timeout_raw)
    fake = FakeGCSClient()
    client = GCSStorageClient(bucket="test-bucket", client=fake)
    src = tmp_path / "audio.mp3"
    src.write_bytes(b"mp3")

    client.upload_file_path("a.mp3", str(src))
    client.upload_file("b.wav", b"wav")

    timeout = client.upload_timeout_seconds
    for retry in fake.counters["upload_retries"]:
        assert retry is not None
        assert retry.timeout == timeout * storage_mod.GCS_UPLOAD_RETRY_BUDGET_TIMEOUTS
        assert retry.timeout >= 2 * timeout
        assert retry._predicate is gcs_retry.DEFAULT_RETRY._predicate
    assert len(fake.counters["upload_retries"]) == 2


def test_upload_tuning_env_overrides_are_rounded_to_sdk_rules(monkeypatch):
    _clear_upload_env(monkeypatch)
    monkeypatch.setenv("GCS_UPLOAD_CHUNK_BYTES", "1000000")
    monkeypatch.setenv("GCS_UPLOAD_TIMEOUT_SECONDS", "300")
    client = GCSStorageClient(bucket="test-bucket", client=FakeGCSClient())
    # Rounded down to a multiple of 256 KiB, which the SDK requires.
    assert client.upload_chunk_bytes == 3 * 256 * 1024
    assert client.upload_timeout_seconds == 300.0

    monkeypatch.setenv("GCS_UPLOAD_CHUNK_BYTES", "1")
    client = GCSStorageClient(bucket="test-bucket", client=FakeGCSClient())
    assert client.upload_chunk_bytes == 256 * 1024


@pytest.mark.parametrize("chunk_raw", ["abc", "0", "-5"])
@pytest.mark.parametrize("timeout_raw", ["abc", "0", "-1", "inf", "nan"])
def test_invalid_upload_tuning_falls_back_to_defaults_with_warning(
    monkeypatch, caplog, chunk_raw, timeout_raw
):
    _clear_upload_env(monkeypatch)
    monkeypatch.setenv("GCS_UPLOAD_CHUNK_BYTES", chunk_raw)
    monkeypatch.setenv("GCS_UPLOAD_TIMEOUT_SECONDS", timeout_raw)
    with caplog.at_level(logging.WARNING):
        client = GCSStorageClient(bucket="test-bucket", client=FakeGCSClient())
    assert client.upload_chunk_bytes == storage_mod.GCS_UPLOAD_CHUNK_BYTES_DEFAULT
    assert client.upload_timeout_seconds == storage_mod.GCS_UPLOAD_TIMEOUT_SECONDS_DEFAULT
    messages = " ".join(r.message for r in caplog.records)
    assert "GCS_UPLOAD_CHUNK_BYTES" in messages
    assert "GCS_UPLOAD_TIMEOUT_SECONDS" in messages


@pytest.mark.parametrize("chunk_raw", [None, "1000000", "1", "123456789"])
def test_chunk_sizes_are_accepted_by_the_real_sdk(monkeypatch, chunk_raw):
    gcs_sdk = pytest.importorskip("google.cloud.storage")
    _clear_upload_env(monkeypatch)
    if chunk_raw is not None:
        monkeypatch.setenv("GCS_UPLOAD_CHUNK_BYTES", chunk_raw)
    blob = gcs_sdk.Blob("k", bucket=None)
    # The real setter raises ValueError for sizes the API would reject.
    blob.chunk_size = storage_mod._gcs_upload_chunk_bytes()
    assert blob.chunk_size % (256 * 1024) == 0


def test_list_objects_sorted(gcs):
    client, _ = gcs
    for k in ["p/000002.bin", "p/000000.bin", "p/000001.bin", "other/x"]:
        client.upload_file(k, b"x")
    assert client.list_objects("p/") == ["p/000000.bin", "p/000001.bin", "p/000002.bin"]


def test_list_objects_bounded_truncates_and_warns(gcs, caplog):
    client, _ = gcs
    for i in range(10):
        client.upload_file(f"p/{i:06d}.bin", b"x")
    with caplog.at_level(logging.WARNING):
        keys = client.list_objects_bounded("p/", max_keys=4)
    assert len(keys) == 4
    assert keys == sorted(keys)
    assert any("truncated" in r.message for r in caplog.records)


def test_delete_removes_object(gcs):
    client, _ = gcs
    client.upload_file("k", b"x")
    assert client.file_exists("k") is True
    client.delete_file("k")
    assert client.file_exists("k") is False


def test_gcs_requires_explicit_bucket(monkeypatch):
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    monkeypatch.setenv("MINIO_BUCKET", "legacy-minio-bucket")
    with pytest.raises(ValueError, match="GCS_BUCKET is required"):
        GCSStorageClient(client=FakeGCSClient())


# --------------------------------------------------------------------------
# Signed URLs — fall back, never fail silently
# --------------------------------------------------------------------------

def test_presigned_url_success(gcs, monkeypatch):
    client, _ = gcs
    client.upload_file("k", b"x")

    class _Creds:
        service_account_email = "sa@example.iam.gserviceaccount.com"
        token = "tok"

    monkeypatch.setattr(client, "_get_signing_credentials", lambda: _Creds())
    url = client.get_presigned_url("k", expires=600)
    assert url is not None
    assert url.startswith("https://signed.example/")


def test_presigned_url_returns_none_when_signing_unavailable(gcs, monkeypatch, caplog):
    client, _ = gcs
    client.upload_file("k", b"x")

    def _boom():
        raise RuntimeError("no signBlob permission")

    monkeypatch.setattr(client, "_get_signing_credentials", _boom)
    with caplog.at_level(logging.WARNING):
        url = client.get_presigned_url("k")
    # None signals the caller to fall back to /raw — and it is logged, not silent.
    assert url is None
    assert any("signed-URL generation unavailable" in r.message for r in caplog.records)


class _ExpiringCreds:
    """google-auth style credentials whose token can be expired on demand."""

    service_account_email = None

    def __init__(self):
        self.token = None
        self.expired = False
        self.refreshes = 0

    @property
    def valid(self):
        return self.token is not None and not self.expired

    def refresh(self, request):
        self.refreshes += 1
        self.token = f"tok-{self.refreshes}"
        self.expired = False


def test_signing_refreshes_the_token_after_it_expires(gcs, monkeypatch):
    # The first token used to be cached forever, so every signed URL after
    # about an hour failed with 401 and playback fell back to /raw.
    google_auth = pytest.importorskip("google.auth")
    client, fake = gcs
    client.signing_sa = "signer@example.iam.gserviceaccount.com"
    client.upload_file("k", b"x")
    creds = _ExpiringCreds()
    defaults = []

    def _default():
        defaults.append(1)
        return creds, "project"

    monkeypatch.setattr(google_auth, "default", _default)

    assert client.get_presigned_url("k") is not None
    assert client.get_presigned_url("k") is not None
    creds.expired = True
    assert client.get_presigned_url("k") is not None

    # ADC is loaded once; the token is refreshed only when it is invalid.
    assert len(defaults) == 1
    assert creds.refreshes == 2
    assert fake.counters["signed_url_tokens"] == ["tok-1", "tok-1", "tok-2"]


def test_signing_retries_after_a_failed_refresh(gcs, monkeypatch, caplog):
    google_auth = pytest.importorskip("google.auth")
    client, fake = gcs
    client.signing_sa = "signer@example.iam.gserviceaccount.com"
    client.upload_file("k", b"x")
    creds = _ExpiringCreds()
    real_refresh = creds.refresh
    failures = [RuntimeError("token endpoint unreachable")]

    def _flaky_refresh(request):
        if failures:
            raise failures.pop()
        real_refresh(request)

    creds.refresh = _flaky_refresh
    monkeypatch.setattr(google_auth, "default", lambda: (creds, "project"))

    with caplog.at_level(logging.WARNING):
        assert client.get_presigned_url("k") is None
    assert client.get_presigned_url("k") is not None
    assert fake.counters["signed_url_tokens"] == ["tok-1"]


# --------------------------------------------------------------------------
# Factory dispatch
# --------------------------------------------------------------------------

def test_factory_dispatches_gcs(monkeypatch):
    created = {}

    class _Stub:
        def __init__(self, *a, **k):
            created["yes"] = True

    monkeypatch.setattr(storage_mod, "GCSStorageClient", _Stub)
    client = create_storage_client("gcs")
    assert isinstance(client, _Stub)
    assert created.get("yes") is True
