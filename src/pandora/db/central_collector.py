"""One collector for a whole Pandora job: visits every node's PostgreSQL in turn.

The launcher starts it inside the job (on the first allocated node) before the
per-node containers. Each node writes `node-<id>/endpoint` (host, port, user,
database) once its PostgreSQL is up; the collector connects over the cluster
network with the job's password (`db-password` in the run directory, mode 600)
and cycles through the nodes, one query at a time:

  exact  SELECT label, count(*) FROM linked_circuit GROUP BY label
         rows per worker; a full scan, so slow once tables hold billions of rows
  fast   n_tup_ins of linked_circuit from pg_stat_user_tables
         rows per node from PostgreSQL's own insert counter; cheap at any size

When a node's decomposition ends it creates `node-<id>/finished` and keeps its
database up until the collector has written `node-<id>/final-count`; such nodes
are served before continuing the round. The collector exits once every node
has a final count or has stopped (`node-<id>/stopped`).

Output (in the run directory):
  collector.log          one line per visit, plus a summary line per round
  collector-status.txt   current table of all nodes, rewritten every round

Run as a script (it imports collector.py from the same directory):
  python3 central_collector.py --run-dir RUN_DIR --nodes 300 --workers 56 --mode fast
"""
import argparse
import asyncio
import os
import sys
import time

import asyncpg

from collector import count_rows

FAST_QUERY = (
    "SELECT coalesce(sum(n_tup_ins), 0)::bigint FROM pg_stat_user_tables WHERE relname = $1"
)
MAX_FINAL_ATTEMPTS = 3


def now_stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def log(message):
    print(f"{now_stamp()} {message}", flush=True)


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as stream:
        stream.write(text)
    os.replace(tmp, path)


class Node:
    def __init__(self, node_id, directory):
        self.id = node_id
        self.dir = directory
        self.endpoint = None
        self.conn = None
        self.total = None
        self.counts = None
        self.updated = None
        self.prev_total = None
        self.prev_time = None
        self.final_attempts = 0
        self.note = ""

    def path(self, name):
        return os.path.join(self.dir, name)

    def has(self, name):
        return os.path.exists(self.path(name))

    def load_endpoint(self):
        if self.endpoint is None and self.has("endpoint"):
            with open(self.path("endpoint")) as stream:
                fields = stream.read().split("\n")
            if len(fields) >= 4 and fields[1].strip().isdigit():
                self.endpoint = (fields[0].strip(), int(fields[1]), fields[2].strip(), fields[3].strip())
        return self.endpoint

    @property
    def terminal(self):
        return self.has("final-count") or self.has("stopped")

    @property
    def needs_final(self):
        return self.has("finished") and not self.terminal and self.load_endpoint() is not None

    @property
    def state(self):
        if self.has("final-count"):
            return "done"
        if self.has("stopped"):
            return "stopped"
        if self.has("finished"):
            return "finishing"
        if self.endpoint is None:
            return "starting"
        return "running"


class CentralCollector:
    def __init__(self, args, password):
        self.args = args
        self.password = password
        self.nodes = [Node(i, os.path.join(args.run_dir, f"node-{i}")) for i in range(args.nodes)]

    async def close(self, node):
        if node.conn is not None:
            try:
                node.conn.terminate()
            except Exception:
                pass
        node.conn = None

    async def query(self, node):
        if node.conn is None or node.conn.is_closed():
            host, port, user, database = node.endpoint
            node.conn = await asyncpg.connect(
                host=host, port=port, user=user, database=database,
                password=self.password, timeout=10,
            )
            await node.conn.execute("SET lock_timeout = '5s'")
            await node.conn.execute("SET application_name = 'pandora-central-collector'")
        if self.args.mode == "fast":
            total = await node.conn.fetchval(FAST_QUERY, self.args.table)
            return int(total), None
        counts = await count_rows(node.conn, self.args.table, self.args.workers)
        return sum(counts.values()), counts

    def line(self, node, total, counts, now, final):
        parts = [f"node={node.id}"]
        if final:
            parts.append("FINAL")
        parts.append(f"total={total}")
        if node.prev_total is not None and not final:
            delta = total - node.prev_total
            rate = delta / max(now - node.prev_time, 1e-9)
            parts += [f"delta={delta:+d}", f"rate={rate:.1f}/s"]
        if counts:
            parts += [f"w{label}={n}" for label, n in counts.items()]
        return " ".join(parts)

    async def visit(self, node, final=False):
        try:
            total, counts = await asyncio.wait_for(self.query(node), self.args.timeout)
        except asyncpg.UndefinedTableError:
            node.note = "waiting for table"
            log(f"node={node.id} waiting for table {self.args.table}")
            if final:
                self.give_up_final(node, "table missing")
            return
        except (OSError, asyncio.TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
            node.note = f"{type(exc).__name__}"
            log(f"node={node.id} error: {type(exc).__name__}: {exc}")
            await self.close(node)
            if final:
                self.give_up_final(node, f"{type(exc).__name__}: {exc}")
            return
        now = time.monotonic()
        text = self.line(node, total, counts, now, final)
        log(text)
        node.total, node.counts, node.updated, node.note = total, counts, now_stamp(), ""
        node.prev_total, node.prev_time = total, now
        if final:
            write_atomic(node.path("final-count"), f"{now_stamp()} {text}\n")
            await self.close(node)

    def give_up_final(self, node, reason):
        node.final_attempts += 1
        if node.final_attempts >= MAX_FINAL_ATTEMPTS:
            log(f"node={node.id} FINAL count failed {node.final_attempts} times ({reason}); releasing the node")
            write_atomic(node.path("final-count"), f"{now_stamp()} node={node.id} FINAL count failed: {reason}\n")

    async def serve_finished(self):
        for node in self.nodes:
            if node.needs_final:
                await self.visit(node, final=True)

    def write_status(self, round_no):
        counts = {}
        for node in self.nodes:
            counts[node.state] = counts.get(node.state, 0) + 1
        total = sum(n.total or 0 for n in self.nodes)
        lines = [
            f"{now_stamp()}  round {round_no}  mode={self.args.mode}  total rows={total:,}",
            "  " + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())),
            "",
            f"  {'node':>5}  {'endpoint':<28} {'state':<10} {'rows':>15}  updated",
        ]
        for node in self.nodes:
            ep = f"{node.endpoint[0]}:{node.endpoint[1]}" if node.endpoint else "-"
            rows = f"{node.total:,}" if node.total is not None else "-"
            lines.append(f"  {node.id:>5}  {ep:<28} {node.state:<10} {rows:>15}  {node.updated or '-'} {node.note}")
        write_atomic(os.path.join(self.args.run_dir, "collector-status.txt"), "\n".join(lines) + "\n")
        return counts, total

    async def run(self):
        log(f"central collector: {len(self.nodes)} nodes, mode={self.args.mode}, interval={self.args.interval}s")
        round_no = 0
        prev_total = prev_time = None
        while True:
            round_no += 1
            started = time.monotonic()
            for node in self.nodes:
                await self.serve_finished()
                if node.terminal or node.load_endpoint() is None:
                    continue
                await self.visit(node)
            await self.serve_finished()
            states, total = self.write_status(round_no)
            now = time.monotonic()
            rate = ""
            if prev_time is not None:
                rate = f" rate={(total - prev_total) / max(now - prev_time, 1e-9):.1f}/s"
            prev_total, prev_time = total, now
            summary = " ".join(f"{k}={v}" for k, v in sorted(states.items()))
            log(f"round={round_no} {summary} total={total}{rate} (round took {now - started:.1f}s)")
            if all(node.terminal for node in self.nodes):
                log("all nodes have a final count or stopped; collector exiting")
                break
            # Keep serving finishing nodes promptly while waiting for the next round.
            deadline = time.monotonic() + self.args.interval
            while time.monotonic() < deadline:
                await self.serve_finished()
                await asyncio.sleep(min(self.args.poll, max(0.0, deadline - time.monotonic())))
        for node in self.nodes:
            await self.close(node)
        return 0


def parse_args(argv=None):
    env = os.environ
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-dir", required=True, help="The job's run directory (contains node-<id>/)")
    parser.add_argument("--nodes", type=int, required=True)
    parser.add_argument("--workers", type=int, default=0, help="Workers per node (exact mode lists idle workers as 0)")
    parser.add_argument("--mode", choices=("exact", "fast"), default=env.get("PANDORA_COLLECT_MODE", "exact"))
    parser.add_argument("--interval", type=float, default=float(env.get("PANDORA_COLLECT_INTERVAL", "60")),
                        help="Seconds between rounds (default 60)")
    parser.add_argument("--timeout", type=float, default=float(env.get("PANDORA_COLLECT_TIMEOUT", "900")),
                        help="Give up on one node's query after this many seconds (default 900)")
    parser.add_argument("--poll", type=float, default=5.0, help="How often to check for finished nodes while idle")
    parser.add_argument("--table", default="linked_circuit")
    parser.add_argument("--password-file", default=None, help="Default: RUN_DIR/db-password")
    args = parser.parse_args(argv)
    if args.nodes < 1:
        parser.error("--nodes must be positive")
    if not args.table.replace("_", "").isalnum():
        parser.error("--table must be a plain table name")
    return args


def main(argv=None):
    args = parse_args(argv)
    with open(args.password_file or os.path.join(args.run_dir, "db-password")) as stream:
        password = stream.read().strip()
    try:
        return asyncio.run(CentralCollector(args, password).run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
