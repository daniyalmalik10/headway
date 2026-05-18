"""Command line entry point: `headway <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import time
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from headway.config import get_settings


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def _setup_logging(verbose: bool) -> None:
    h = logging.StreamHandler()
    h.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=[h], force=True)
    for noisy in ("httpx", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _ts(s: str | None) -> int | None:
    return int(datetime.fromisoformat(s).timestamp()) if s else None


def _run_service(name: str) -> None:
    from prometheus_client import start_http_server

    from headway import eventlog
    from headway.services import archiver, ingest, processor

    settings = get_settings()
    conn = eventlog.connect(settings.database_url)
    eventlog.migrate(conn)
    start_http_server(settings.metrics_port)
    module = {"ingest": ingest, "processor": processor, "archiver": archiver}[name]

    async def main() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await module.run(settings, conn, stop)

    asyncio.run(main())


def cmd_load_static(args: argparse.Namespace) -> None:
    from headway import eventlog, static_gtfs

    settings = get_settings()
    conn = eventlog.connect(settings.database_url)
    eventlog.migrate(conn)
    if args.sim:
        from headway.simulator import static_metadata

        meta = static_metadata()
    else:
        path = Path(args.zip or settings.static_gtfs_path)
        if args.download or not path.exists():
            logging.info("downloading static GTFS from %s", settings.static_gtfs_url)
            static_gtfs.download(settings.static_gtfs_url, path, settings.user_agent)
        meta = static_gtfs.extract_rail(path, settings.route_types, settings.agency_names)
    static_gtfs.store(conn, meta)
    print(
        f"loaded {len(meta['routes'])} routes, {len(meta['stops'])} stops, "
        f"{len(meta['patterns'])} patterns, {len(meta['trips'])} trips"
    )


def cmd_simulate(args: argparse.Namespace) -> None:
    from headway import archive
    from headway.differ import SnapshotDiffer
    from headway.simulator import simulate

    differ = SnapshotDiffer()
    start = date.fromisoformat(args.start)

    def events():  # type: ignore[no-untyped-def]
        for ts, trips in simulate(start, args.days, args.interval, args.seed):
            yield from differ.diff(ts, trips)

    n = archive.write_events(Path(args.out), events())
    print(f"wrote {n} events for {args.days} simulated days to {args.out}")


def cmd_replay(args: argparse.Namespace) -> None:
    from headway import archive
    from headway.core import Pipeline, outputs_digest
    from headway.models import Arrival

    settings = get_settings()
    digests = []
    for _ in range(2 if args.twice else 1):
        t0 = time.perf_counter()
        p = Pipeline.create(settings.finalize_grace_s)
        outputs = []
        for _seq, e in archive.read_events(Path(args.archive), _ts(args.start), _ts(args.end)):
            outputs.extend(p.process(e))
        digests.append(outputs_digest(outputs))
        kinds = Counter(
            f"arrival:{o.method}" if isinstance(o, Arrival) else f"{o.kind}:{o.action}"
            for o in outputs
        )
        print(
            json.dumps(
                {
                    "events": p.events_seen,
                    "outputs": dict(sorted(kinds.items())),
                    "digest": digests[-1],
                    "seconds": round(time.perf_counter() - t0, 2),
                }
            )
        )
        if args.out:
            with open(args.out, "w") as f:
                for o in outputs:
                    f.write(json.dumps(o.to_dict()) + "\n")
    if args.twice:
        same = len(set(digests)) == 1
        print("deterministic: " + ("yes" if same else "NO"))
        sys.exit(0 if same else 1)


def cmd_backtest(args: argparse.Namespace) -> None:
    from headway import archive
    from headway.ml.dataset import build_dataset
    from headway.ml.model import backtest

    settings = get_settings()
    events = (
        e for _s, e in archive.read_events(Path(args.archive), _ts(args.start), _ts(args.end))
    )
    df, stats = build_dataset(events, args.sample_every, settings.finalize_grace_s)
    print(f"dataset: {stats.samples_labelled} labelled samples from {stats.events} events")
    model, card = backtest(df, args.label, rounds=args.rounds)
    out_dir = Path(args.model_dir or settings.model_dir)
    model.save(out_dir)
    card_path = Path(args.scorecard or settings.scorecard_path)
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text(json.dumps(card, indent=2))
    print(json.dumps(card["overall"], indent=2))
    print(f"model -> {out_dir}, scorecard -> {card_path}")


def cmd_export_demo(args: argparse.Namespace) -> None:
    from headway import archive, demo, eventlog

    settings = get_settings()
    day = date.fromisoformat(args.date)
    start, end = demo.berlin_ts(day, args.start), demo.berlin_ts(day, args.end)
    card = settings.scorecard_path
    # Replay from the beginning of the archive, as the processor did live.
    events = (e for _seq, e in archive.read_events(Path(args.archive), end_ts=end + 1))
    try:
        meta = demo.export_demo(
            events,
            demo.load_static(eventlog.connect(settings.database_url)),
            day,
            start,
            end,
            Path(args.out),
            json.loads(card.read_text()) if card.exists() else None,
            settings.finalize_grace_s,
        )
    except ValueError as e:
        raise SystemExit(f"export-demo: {e}") from e
    if not card.exists():
        logging.warning("no scorecard at %s; the demo will show none", card)
    print(f"wrote {meta['source']} demo for {args.date} {args.start}-{args.end} to {args.out}")


def cmd_api(args: argparse.Namespace) -> None:
    import uvicorn

    from headway.api.app import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_config=None)


def cmd_sim_server(args: argparse.Namespace) -> None:
    import uvicorn

    from headway.simserver import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_config=None)


def cmd_migrate(_: argparse.Namespace) -> None:
    from headway import eventlog

    eventlog.migrate(eventlog.connect(get_settings().database_url))
    print("schema up to date")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="headway")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate", help="create or update the database schema").set_defaults(
        fn=cmd_migrate
    )
    for name in ("ingest", "processor", "archiver"):
        sub.add_parser(name, help=f"run the {name} service").set_defaults(
            fn=lambda a, n=name: _run_service(n)
        )

    p = sub.add_parser("load-static", help="load rail routes/stops from static GTFS")
    p.add_argument("--sim", action="store_true", help="load the simulator's lines instead")
    p.add_argument("--zip", help="path to a GTFS zip (default: settings.static_gtfs_path)")
    p.add_argument("--download", action="store_true", help="force a fresh download")
    p.set_defaults(fn=cmd_load_static)

    p = sub.add_parser("simulate", help="write simulated days straight into a Parquet archive")
    p.add_argument("--start", default="2026-05-02")
    p.add_argument("--days", type=int, default=8)
    p.add_argument("--interval", type=int, default=30)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--out", default="data/sim-archive")
    p.set_defaults(fn=cmd_simulate)

    p = sub.add_parser("replay", help="re-run the pipeline over the archive and print a digest")
    p.add_argument("--archive", default=str(get_settings().archive_dir))
    p.add_argument("--start", help="ISO datetime, inclusive")
    p.add_argument("--end", help="ISO datetime, exclusive")
    p.add_argument("--twice", action="store_true", help="run twice and fail if outputs differ")
    p.add_argument("--out", help="write outputs as JSON lines")
    p.set_defaults(fn=cmd_replay)

    p = sub.add_parser("backtest", help="build dataset from the archive, train, write scorecard")
    p.add_argument("--archive", default=str(get_settings().archive_dir))
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--label", default="VBB GTFS-RT archive")
    p.add_argument("--sample-every", type=int, default=60)
    p.add_argument("--rounds", type=int, default=300)
    p.add_argument("--model-dir")
    p.add_argument("--scorecard")
    p.set_defaults(fn=cmd_backtest)

    p = sub.add_parser("export-demo", help="save a recorded period as static files for the page")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    p.add_argument("--start", default="07:00", help="HH:MM, Berlin time")
    p.add_argument("--end", default="10:00", help="HH:MM, Berlin time")
    p.add_argument("--archive", default=str(get_settings().archive_dir))
    p.add_argument("--out", default="demo")
    p.set_defaults(fn=cmd_export_demo)

    for name, fn, port in (("api", cmd_api, 8000), ("sim-server", cmd_sim_server, 8001)):
        p = sub.add_parser(name)
        p.add_argument("--host", default="0.0.0.0")
        p.add_argument("--port", type=int, default=port)
        p.set_defaults(fn=fn)

    args = ap.parse_args(argv)
    _setup_logging(args.verbose)
    args.fn(args)


if __name__ == "__main__":
    main()
