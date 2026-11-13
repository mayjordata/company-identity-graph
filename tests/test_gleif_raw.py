"""Loader tests against a fake GLEIF: a tiny zip served by a fake requests session."""

import hashlib
import io
import json
import zipfile

import duckdb
import pytest
import requests

from company_identity_graph import gleif_raw

PUBLISH = "20261108-1600"
CSV = (
    '"LEI","Entity.LegalName","Entity.EntityStatus"\n'
    '"5493001KJTIIGC8Y1R12","Acme, Inc.","ACTIVE"\n'
    '"529900T8BM49AURSDO55","Has ""quotes""",""\n'
)


def make_zip(csv: str = CSV) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("20261108-1600-gleif-goldencopy-lei2-golden-copy.csv", csv)
    return buf.getvalue()


class FakeResponse:
    def __init__(self, payload=None, body=b""):
        self.payload, self.body = payload, body

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i : i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    def __init__(
        self,
        zip_bytes: bytes,
        record_count: int = 2,
        publish_date="2026-11-08 16:00:00",
    ):
        self.zip_bytes = zip_bytes
        self.calls = []
        self.meta = {
            "data": {
                "publish_date": publish_date,
                "full_file": {
                    "csv": {
                        "url": "https://example.test/file.csv.zip",
                        "record_count": record_count,
                        "size": len(zip_bytes),
                        "cdf_version": "LEI_3.1",
                    }
                },
            }
        }

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url.endswith(".zip"):
            return FakeResponse(body=self.zip_bytes)
        return FakeResponse(payload=self.meta)


def test_loads_parquet_and_manifest(tmp_path):
    zip_bytes = make_zip()
    out = gleif_raw.load_full(PUBLISH, root=tmp_path, session=FakeSession(zip_bytes))

    assert out == tmp_path / "lei2" / "full" / "publish_date=2026-11-08"
    manifest = json.loads((out / "_manifest.json").read_text())
    assert manifest["rows_written"] == manifest["record_count"] == 2
    assert manifest["zip_sha256"] == hashlib.sha256(zip_bytes).hexdigest()
    assert manifest["publish_ts_utc"] == "2026-11-08T16:00:00+00:00"
    assert manifest["columns"] == 3

    parquet = out / "lei2_full.parquet"
    rows = duckdb.sql(
        f"SELECT * FROM read_parquet('{parquet}', hive_partitioning = false)"
    ).fetchall()
    assert ("5493001KJTIIGC8Y1R12", "Acme, Inc.", "ACTIVE") in rows
    assert ("529900T8BM49AURSDO55", 'Has "quotes"', None) in rows
    # Only the Parquet and the manifest remain: no zip, no CSV, no temp folder.
    assert sorted(p.name for p in out.iterdir()) == [
        "_manifest.json",
        "lei2_full.parquet",
    ]
    assert [p.name for p in tmp_path.iterdir()] == ["lei2"]


def test_rerun_with_manifest_skips_without_network(tmp_path):
    gleif_raw.load_full(PUBLISH, root=tmp_path, session=FakeSession(make_zip()))
    second = FakeSession(make_zip())
    gleif_raw.load_full(PUBLISH, root=tmp_path, session=second)
    assert second.calls == []


def test_folder_without_manifest_is_reloaded(tmp_path):
    stale = tmp_path / "lei2" / "full" / "publish_date=2026-11-08"
    stale.mkdir(parents=True)
    (stale / "lei2_full.parquet").write_text("half-written")
    out = gleif_raw.load_full(PUBLISH, root=tmp_path, session=FakeSession(make_zip()))
    assert (out / "_manifest.json").exists()


def test_row_count_mismatch_writes_no_manifest(tmp_path):
    with pytest.raises(gleif_raw.LoadError, match="record_count"):
        gleif_raw.load_full(
            PUBLISH, root=tmp_path, session=FakeSession(make_zip(), record_count=3)
        )
    assert not list(tmp_path.rglob("_manifest.json"))


def test_api_returning_a_different_publish_fails(tmp_path):
    session = FakeSession(make_zip(), publish_date="2026-11-09 00:00:00")
    with pytest.raises(gleif_raw.LoadError, match="API returned"):
        gleif_raw.load_full(PUBLISH, root=tmp_path, session=session)


def test_only_the_1600_publish_is_allowed():
    with pytest.raises(ValueError, match="1600"):
        gleif_raw.parse_publish("20261108-0800")


def test_duckdb_adds_publish_date_from_the_folder_name(tmp_path):
    """Documents a DuckDB 2.0 default: Hive partitions are detected from the path."""
    out = gleif_raw.load_full(PUBLISH, root=tmp_path, session=FakeSession(make_zip()))
    cols = [
        r[0]
        for r in duckdb.sql(
            f"DESCRIBE SELECT * FROM read_parquet('{out}/*.parquet')"
        ).fetchall()
    ]
    assert cols[-1] == "publish_date"


class FlakySession(FakeSession):
    """The first zip download drops partway through; the second succeeds."""

    def __init__(self, zip_bytes):
        super().__init__(zip_bytes)
        self.zip_attempts = 0

    def get(self, url, **kwargs):
        if url.endswith(".zip"):
            self.zip_attempts += 1
            if self.zip_attempts == 1:
                self.calls.append(url)
                return DroppedResponse(body=self.zip_bytes)
        return super().get(url, **kwargs)


class DroppedResponse(FakeResponse):
    def iter_content(self, size):
        yield self.body[:10]
        raise requests.exceptions.ChunkedEncodingError("connection dropped")


def test_download_dropped_midway_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(gleif_raw.time, "sleep", lambda s: None)
    zip_bytes = make_zip()
    session = FlakySession(zip_bytes)
    out = gleif_raw.load_full(PUBLISH, root=tmp_path, session=session)
    assert session.zip_attempts == 2
    manifest = json.loads((out / "_manifest.json").read_text())
    assert manifest["zip_sha256"] == hashlib.sha256(zip_bytes).hexdigest()


def test_leftover_temp_folder_is_removed(tmp_path):
    orphan = tmp_path / ".tmp-killed"
    orphan.mkdir()
    (orphan / "download.zip").write_text("partial")
    gleif_raw.load_full(PUBLISH, root=tmp_path, session=FakeSession(make_zip()))
    assert not orphan.exists()
