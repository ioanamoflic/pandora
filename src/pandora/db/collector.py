"""Per-node collector: periodically count the rows each worker has written.

All workers on a node COPY into the same table (linked_circuit); each row's
`label` column holds the id of the worker that produced it. The collector
connects to the node's own PostgreSQL (the launcher picks a free port and
exports PGHOST/PGPORT/PGUSER) and logs one line per poll:

    2026-12-11T12:00:00 node=0 total=123456 delta=+2345 rate=39.1/s w0=61000 w1=62456

During cluster runs the job-wide central_collector.py (which reuses
count_rows from here) does the counting. This script remains for checking a
single database by hand, from inside a node's container:
    python3 src/pandora/db/collector.py --database postgres --interval 60
    python3 src/pandora/db/collector.py --once
"""
import argparse
import asyncio
import os
import sys
import time

import asyncpg

COUNT_QUERY = "SELECT label, count(*) AS n FROM {table} GROUP BY label"


def _worker_sort_key(label):
    try:
        return (0, int(label), "")
    except (TypeError, ValueError):
        return (1, 0, str(label))


async def connect(args):
    conn = await asyncpg.connect(
        host=args.host,
        port=args.port,
        user=args.user,
        database=args.database,
        timeout=10,
    )
    # Never queue behind DROP/CREATE in build_pandora for long, and never
    # hold up the workers' inserts.
    await conn.execute("SET lock_timeout = '5s'")
    await conn.execute("SET application_name = 'pandora-collector'")
    return conn


async def count_rows(conn, table, n_workers):
    rows = await conn.fetch(COUNT_QUERY.format(table=table))
    counts = {r["label"]: r["n"] for r in rows}
    # Workers that have not inserted anything yet still get a column.
    for w in range(n_workers):
        counts.setdefault(str(w), 0)
    return dict(sorted(counts.items(), key=lambda kv: _worker_sort_key(kv[0])))


def format_line(node_id, counts, previous_total, previous_time, now):
    total = sum(counts.values())
    parts = [time.strftime("%Y-%m-%dT%H:%M:%S"), f"node={node_id}", f"total={total}"]
    if previous_total is not None:
        delta = total - previous_total
        rate = delta / max(now - previous_time, 1e-9)
        parts += [f"delta={delta:+d}", f"rate={rate:.1f}/s"]
    parts += [f"w{label}={n}" for label, n in counts.items()]
    return " ".join(parts), total


async def run(args):
    conn = None
    previous_total = previous_time = None
    while True:
        try:
            if conn is None or conn.is_closed():
                conn = await connect(args)
            counts = await count_rows(conn, args.table, args.workers)
            now = time.monotonic()
            line, previous_total = format_line(args.node_id, counts, previous_total, previous_time, now)
            previous_time = now
            print(line, flush=True)
        except asyncpg.UndefinedTableError:
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} node={args.node_id} waiting for table {args.table}", flush=True)
        except (OSError, asyncio.TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} node={args.node_id} error: {type(exc).__name__}: {exc}", flush=True)
            if conn is not None:
                await conn.close(timeout=5)
            conn = None
            if args.once:
                return 1
        if args.once:
            break
        await asyncio.sleep(args.interval)
    if conn is not None:
        await conn.close()
    return 0


def parse_args(argv=None):
    env = os.environ
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=env.get("PGHOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(env.get("PGPORT", "5432")))
    parser.add_argument("--user", default=env.get("PGUSER"))
    parser.add_argument("--database", default=env.get("PGDATABASE", "postgres"))
    parser.add_argument("--table", default="linked_circuit")
    parser.add_argument("--workers", type=int, default=int(env.get("PANDORA_WORKER_COUNT", "0")),
                        help="Number of workers on this node (so idle workers are listed with 0 rows)")
    parser.add_argument("--node-id", default=env.get("PANDORA_NODE_ID", "0"))
    parser.add_argument("--interval", type=float, default=float(env.get("PANDORA_COLLECT_INTERVAL", "60")),
                        help="Seconds between polls (default 60)")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    args = parser.parse_args(argv)
    if not args.table.replace("_", "").isalnum():
        parser.error("--table must be a plain table name")
    return args


def main(argv=None):
    try:
        return asyncio.run(run(parse_args(argv)))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
