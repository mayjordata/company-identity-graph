# 0003 · Raw-layer persistence

**Date:** 2026-11-07
**Status:** Decided
**Milestone:** v0.1

## Context
The trial notebook downloaded ‘latest’ on every run, so results changed without any code change. Before the first full load (484 MB zipped, ~3.49M Level 1 records), I need to decide what the raw layer is for, how it’s stored, which publishes it keeps, and for how long. GLEIF publishes three times a day (00:00, 08:00, 16:00 UTC), each with a full file and deltas (LastDay ≈ 2.5 MB, ~18k records). About 12% of entities change in a month, and GLEIF serves every publish back to 2018. I have 122 GiB of free disk. I’m used to working without access to upstream history, so even though the archive exists, I want to own everything I need inside my operating window (30 days) and rely on GLEIF’s archive only for anything older.

## Options considered
* **Raw Layer Purpose:** Replay / Audit and lineage / Decoupling / Debugging / History
* **Format:** Parquet / `.duckdb`/ both
* **Pinning:** always "latest" / every publish / one per day
* **Storage:** snapshots only / deltas only / hybrid

## Decision
1. **Purpose** of raw layer will be for replay, audit & lineage, and debugging. No long-term history beyond a 30-day operating window; GLEIF’s archive covers anything older.
2. **What counts as raw** this will include file conversions from zip to parquet and I will delete the zip after converting it; GLEIF's archive is my backup copy. 
3. **Format** I am going with Parquet format for 3 reasons: other tools can read it, no single-writer limit, and immutable files suit an append-only layer.
4. **Reproducibility** I will limit to one publish per day at 16:00 UTC, identified by its publish time, not the download date.
    * Rerun behavior - A publish counts as loaded only when its _manifest.json exists. The manifest is written last, after the Parquet file is written and its row count matches GLEIF’s record_count. On rerun, a publish with a manifest is skipped; one without a manifest is treated as incomplete, deleted and reloaded. A completed publish is never overwritten.
    * Failure fallback - Because loads are pinned to a specific publish (date + 16:00 UTC), not ‘latest’, a failed or missed run is caught up by loading that same publish later, since GLEIF keeps it. A gap check lists any day in the 30-day window with no manifest.
    * Path layout

      ```
      data/raw/gleif/
        lei2/                                 # Level 1: entities
          full/
            publish_date=2026-11-08/          # a Sunday
              lei2_full.parquet
              _manifest.json
          delta_lastday/
            publish_date=2026-11-09/
              lei2_delta_lastday.parquet
              _manifest.json
        rr/                                   # Level 2: parent relationships (v0.4), same shape
      ```
    * Why it looks like this:
        * **`publish_date=` folders (Hive partitioning).** DuckDB and Spark read `publish_date` back as a column, and filtering on it skips the other folders. One publish per day means the date alone is unique. The full timestamp goes in the manifest.
        * **Separate `full/` and `delta_lastday/` trees.** A single pattern reads one kind of file without mixing them up: `read_parquet('data/raw/gleif/lei2/full/*/*.parquet', hive_partitioning = true)`.
        * **A folder per dataset** leaves room for `rr` and `repex` without changing anything.
        * **Retention becomes “delete folders older than N days”**, which is easy to do safely.
    * Manifest fields:
        * the publish timestamp
        * source URL
        * GLEIF’s `record_count` and the rows actually written
        * `cdf_version`
        * the zip's size and **SHA-256 hash**
        * when it was downloaded
        * the git commit of the loader

5. **Snapshots and deltas** These will contain a weekly full snapshot (on Sundays) kept for 5 weeks, daily LastDay delta kept for 30 days. The purpose of this is to enable a reconciliation check in which combining a base snapshot plus replayed deltas should equal the next weekly snapshot. Any observed difference alerts me of a bug or a gap. Also the snapshot can serve as a restore point if the replayed state gets corrupted. 
Apply deltas in publish order, detect changes by comparing record contents, and never use LastUpdateDate to define a time window.
6. **Layer Boundary** As mentioned before converted files will stay in the raw layer, but the running state will live in the cleaned layer.
7. **Scope for v0.1:** load only the first full `lei2` snapshot and its manifest. The daily delta loads, retention cleanup, apply step and reconciliation check are built in v1.0 (incremental runs). Level 2 (`rr`) uses the same layout starting in v0.4.

## Trade-offs
* No raw zip: The raw layer isn’t a byte-for-byte copy of what GLEIF sent. Audit then depends on the conversion being lossless, so reading everything as text matters.
* Relying on GLEIF beyond 30 days: debugging anything older means downloading it again and being uncertain whether they will continue to retain historical files.
* One publish a day: I am deliberately skipping two of three publishes, so the data can be up to a day behind GLEIF.
* Hybrid: choosing means there is more to build. I need the apply step, it has to be safe to repeat, and need the reconciliation check.
* Parquet: Choosing this means no UPDATE capabilities, and many small files over time. A table format (Delta or Iceberg) may be needed later.

## Revisit if...
GLEIF’s retention changes, the disk budget of 5 GB is exceeded, or I eventually move to monthly after the project completion.
