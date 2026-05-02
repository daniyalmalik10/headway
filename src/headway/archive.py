"""Cold storage: the event log as hourly-partitioned Parquet files.

The archive holds exactly the events from the log (same seq numbers), so
replaying it through the pipeline reproduces what the processor did live.

Layout: <dir>/date=YYYY-MM-DD/hour=HH/part-<first_seq>-<last_seq>.parquet
(UTC, by feed time). Files are written to a temp name and renamed, so a reader
never sees half a file. If the archiver crashes after a rename but before it
commits its offset, the next run rewrites an overlapping range; readers drop
duplicate seq values, so the archive stays correct without coordination.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from headway.models import Event

SCHEMA = pa.schema(
    [
        ("seq", pa.int64()),
        ("feed_ts", pa.int64()),
        ("type", pa.string()),
        ("payload", pa.string()),
    ]
)

RawRow = tuple[int, int, str, str]  # seq, feed_ts, type, payload json


def _partition(feed_ts: int) -> str:
    dt = datetime.fromtimestamp(feed_ts, UTC)
    return f"date={dt:%Y-%m-%d}/hour={dt:%H}"


def write_rows(root: Path, rows: list[RawRow]) -> list[Path]:
    groups: dict[str, list[RawRow]] = defaultdict(list)
    for r in rows:
        groups[_partition(r[1])].append(r)
    written = []
    for part, grp in sorted(groups.items()):
        d = root / part
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"part-{grp[0][0]:012d}-{grp[-1][0]:012d}.parquet"
        tmp = path.with_suffix(".tmp")
        table = pa.table(list(zip(*grp, strict=True)), schema=SCHEMA)
        pq.write_table(table, tmp, compression="zstd")
        tmp.replace(path)
        written.append(path)
    return written


def write_events(
    root: Path, events: Iterable[Event], start_seq: int = 1, chunk: int = 50_000
) -> int:
    """Write events straight to the archive (used by the simulator)."""
    buf: list[RawRow] = []
    seq = start_seq - 1
    for e in events:
        seq += 1
        buf.append((seq, e.feed_ts, e.type, json.dumps(e.to_payload(), separators=(",", ":"))))
        if len(buf) >= chunk:
            write_rows(root, buf)
            buf = []
    if buf:
        write_rows(root, buf)
    return seq - start_seq + 1


def read_events(
    root: Path, start_ts: int | None = None, end_ts: int | None = None
) -> Iterator[tuple[int, Event]]:
    """Yield (seq, event) in seq order, de-duplicated, optionally by feed time."""
    files = list(Path(root).glob("date=*/hour=*/*.parquet"))
    if not files:
        return
    where = []
    if start_ts is not None:
        where.append(f"feed_ts >= {int(start_ts)}")
    if end_ts is not None:
        where.append(f"feed_ts < {int(end_ts)}")
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    glob = str(Path(root) / "date=*" / "hour=*" / "*.parquet")
    con = duckdb.connect()
    cur = con.execute(
        f"""
        SELECT seq, payload FROM (
          SELECT seq, payload, row_number() OVER (PARTITION BY seq) AS rn
          FROM read_parquet('{glob}', hive_partitioning = false) {clause}
        ) WHERE rn = 1 ORDER BY seq
        """
    )
    while batch := cur.fetchmany(10_000):
        for seq, payload in batch:
            yield int(seq), Event.from_payload(json.loads(payload))
    con.close()
