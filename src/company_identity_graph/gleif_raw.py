"""Load one GLEIF Golden Copy full file into the raw layer (decision 0003).

One call loads one pinned publish:

    zip (temp) -> CSV (temp) -> Parquet -> row-count check -> _manifest.json

The manifest is written last and is the only "done" marker. A publish
with a manifest is skipped; a folder without one is a failed earlier
run, so it is deleted and reloaded. A completed publish is never
overwritten.

Run it from the repo root:

    uv run python -m company_identity_graph.gleif_raw --publish 20261108-1600
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import requests

API = "https://goldencopy.gleif.org/api/v2/golden-copies/publishes"
PINNED_TIME = "1600"  # 0003 decision 4: keep the 16:00 UTC publish of each day
MANIFEST = "_manifest.json"
CHUNK = 1 << 20  # 1 MiB


class LoadError(RuntimeError):
    """The publish couldn't be loaded completely. No manifest was written."""


def parse_publish(publish: str) -> datetime:
    """'20261108-1600' -> 2026-11-08 16:00 UTC. That's GLEIF's own ID format."""
    ts = datetime.strptime(publish, "%Y%m%d-%H%M").replace(tzinfo=UTC)
    if publish[-4:] != PINNED_TIME:
        raise ValueError(
            f"{publish}: 0003 pins the {PINNED_TIME} UTC publish of each day"
        )
    return ts


def partition_dir(root: Path, dataset: str, kind: str, ts: datetime) -> Path:
    return root / dataset / kind / f"publish_date={ts:%Y-%m-%d}"


def fetch_full_file_meta(
    session: requests.Session, dataset: str, ts: datetime
) -> dict[str, Any]:
    """GLEIF's metadata for one publish's full CSV: url, record_count, size, cdf_version."""
    resp = session.get(f"{API}/{dataset}/{ts:%Y%m%d-%H%M}", timeout=30)
    resp.raise_for_status()
    data = resp.json()["data"]
    # GLEIF writes "2026-11-08 16:00:00" with no zone; their publish times are UTC.
    got = datetime.strptime(data["publish_date"], "%Y-%m-%d %H:%M:%S").replace(
        tzinfo=UTC
    )
    if got != ts:
        raise LoadError(
            f"asked for publish {ts:%Y-%m-%d %H:%M} UTC, API returned {got:%Y-%m-%d %H:%M}"
        )
    return data["full_file"]["csv"]


def download(session: requests.Session, url: str, dest: Path, attempts: int = 3) -> str:
    """Stream url to dest and return its SHA-256. Retries the whole file on network or 5xx errors."""
    for attempt in range(1, attempts + 1):
        sha = hashlib.sha256()
        try:
            with session.get(url, stream=True, timeout=(30, 300)) as resp:
                resp.raise_for_status()
                with dest.open("wb") as f:
                    for chunk in resp.iter_content(CHUNK):
                        f.write(chunk)
                        sha.update(chunk)
            return sha.hexdigest()
        except requests.RequestException as err:
            # Retry dropped connections (including mid-file) and GLEIF 5xx. A 4xx won't fix itself.
            status = getattr(err.response, "status_code", None)
            if attempt == attempts or (status is not None and status < 500):
                raise
            time.sleep(10 * attempt)  # back off; one file, no hammering
    raise AssertionError("unreachable")


def extract_single_csv(zip_path: Path, dest_dir: Path) -> Path:
    with zipfile.ZipFile(zip_path) as zf:
        members = [m for m in zf.namelist() if m.endswith(".csv")]
        if len(members) != 1:
            raise LoadError(f"expected one CSV in {zip_path.name}, found {members}")
        # Extract by name into our own temp dir; never trust paths inside the zip.
        out = dest_dir / Path(members[0]).name
        with zf.open(members[0]) as src, out.open("wb") as dst:
            shutil.copyfileobj(src, dst, CHUNK)
    return out


def csv_to_parquet(csv_path: Path, parquet_path: Path) -> tuple[int, int]:
    """Convert as text (all_varchar), the same way the notebook reads it. Returns (rows, columns)."""
    src = str(csv_path).replace("'", "''")
    dst = str(parquet_path).replace("'", "''")
    con = duckdb.connect()
    try:
        con.execute(
            f"""
            COPY (
              SELECT * FROM read_csv('{src}', header = true, all_varchar = true,
                                     delim = ',', quote = '"', escape = '"')
            ) TO '{dst}' (FORMAT parquet, COMPRESSION zstd)
            """
        )
        # hive_partitioning = false: DuckDB 2.0 otherwise reads publish_date=... from the
        # folder name and adds it as a column, so the column count would be off by one.
        scan = f"read_parquet('{dst}', hive_partitioning = false)"
        rows = con.execute(f"SELECT COUNT(*) FROM {scan}").fetchall()[0][0]
        cols = len(con.execute(f"DESCRIBE SELECT * FROM {scan}").fetchall())
    finally:
        con.close()
    return rows, cols


def loader_git_commit() -> dict[str, Any]:
    here = Path(__file__).resolve().parent
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=here,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=here,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None}
    return {"commit": sha, "dirty": dirty}


def load_full(
    publish: str,
    dataset: str = "lei2",
    root: Path = Path("data/raw/gleif"),
    session: requests.Session | None = None,
) -> Path:
    """Load one full file into root/<dataset>/full/publish_date=YYYY-MM-DD/. Returns that folder."""
    ts = parse_publish(publish)
    out_dir = partition_dir(root, dataset, "full", ts)
    manifest_path = out_dir / MANIFEST

    if manifest_path.exists():
        print(f"skip: {out_dir} already has a manifest")
        return out_dir
    if out_dir.exists():
        print(f"incomplete: {out_dir} has no manifest; deleting and reloading")
        shutil.rmtree(out_dir)

    # A killed run (SIGKILL, power loss) can't clean up its temp folder. One writer at a
    # time (decision 0001), so any .tmp-* folder here is an orphan.
    if root.exists():
        for orphan in root.glob(".tmp-*"):
            print(f"cleanup: removing leftover {orphan}")
            shutil.rmtree(orphan)

    session = session or requests.Session()
    started = time.monotonic()
    meta = fetch_full_file_meta(session, dataset, ts)

    out_dir.mkdir(parents=True)
    parquet_path = out_dir / f"{dataset}_full.parquet"

    # Zip and CSV live in a temp folder next to the data (same disk), deleted either way.
    with tempfile.TemporaryDirectory(dir=root, prefix=".tmp-") as tmp:
        tmp_dir = Path(tmp)
        zip_path = tmp_dir / "download.zip"
        downloaded_at = datetime.now(UTC)
        sha256 = download(session, meta["url"], zip_path)
        zip_size = zip_path.stat().st_size
        if zip_size != meta["size"]:
            raise LoadError(f"zip is {zip_size} bytes, GLEIF says {meta['size']}")

        csv_path = extract_single_csv(zip_path, tmp_dir)
        zip_path.unlink()  # 0003 decision 2: the zip isn't kept; GLEIF's archive is the backup
        rows, cols = csv_to_parquet(csv_path, parquet_path)

    if rows != meta["record_count"]:
        raise LoadError(
            f"wrote {rows} rows, GLEIF's record_count is {meta['record_count']}"
        )

    manifest = {
        "dataset": dataset,
        "kind": "full",
        "publish_ts_utc": ts.isoformat(),
        "source_url": meta["url"],
        "cdf_version": meta["cdf_version"],
        "record_count": meta["record_count"],
        "rows_written": rows,
        "columns": cols,
        "zip_size_bytes": zip_size,
        "zip_sha256": sha256,
        "parquet_size_bytes": parquet_path.stat().st_size,
        "downloaded_at_utc": downloaded_at.isoformat(timespec="seconds"),
        "load_seconds": round(time.monotonic() - started, 1),
        "loader_git": loader_git_commit(),
    }
    # Write to a temp name, then rename: a crash can't leave a half-written "done" marker.
    tmp_manifest = out_dir / f".{MANIFEST}.tmp"
    tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
    tmp_manifest.rename(manifest_path)
    print(f"loaded: {rows:,} rows -> {parquet_path}")
    return out_dir


def main() -> None:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--publish", required=True, help="GLEIF publish ID, e.g. 20261108-1600 (UTC)"
    )
    p.add_argument("--dataset", default="lei2", choices=["lei2", "rr", "repex"])
    p.add_argument("--root", type=Path, default=Path("data/raw/gleif"))
    args = p.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    load_full(args.publish, args.dataset, args.root)


if __name__ == "__main__":
    main()
