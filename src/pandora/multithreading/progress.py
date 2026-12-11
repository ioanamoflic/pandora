"""Per-node progress reporting for the parallel decomposition.

Every worker owns one slot in two shared int64 arrays:
  totals[w] -- work units (children of high-level ops) assigned to worker w (-1 until it is known)
  done[w]   -- units worker w has decomposed
Workers only ever write their own slot, so no locking is needed. The parent
process (one per node) reads the arrays and reports.

Output:
  * one summary line on stdout every PANDORA_PROGRESS_INTERVAL seconds (default 30)
  * PANDORA_PROGRESS_FILE (if set) rewritten with a bar per worker, so it can
    be checked from the login node: cat $RUN_DIR/node-*/progress.txt
"""
import multiprocessing
import os
import time
from datetime import timedelta
from typing import Callable, Optional, Sequence


def create_counters(nprocs: int):
    totals = multiprocessing.Array("q", [-1] * nprocs, lock=False)
    done = multiprocessing.Array("q", [0] * nprocs, lock=False)
    return totals, done


def _bar(done: int, total: int, width: int = 30) -> str:
    if total <= 0:
        return "[" + "?" * width + "]" if total < 0 else "[" + "#" * width + "]"
    filled = min(width, (done * width) // total)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _pct(done: int, total: int) -> str:
    if total < 0:
        return "  ?  "
    if total == 0:
        return "100.0%"
    return f"{100.0 * done / total:5.1f}%"


def _fmt_duration(seconds: float) -> str:
    return str(timedelta(seconds=int(seconds)))


class NodeProgress:
    def __init__(
        self,
        totals: Sequence[int],
        done: Sequence[int],
        node_id: int = 0,
        n_nodes: int = 1,
        progress_file: Optional[str] = None,
        interval: Optional[float] = None,
    ):
        self.totals = totals
        self.done = done
        self.node_id = node_id
        self.n_nodes = n_nodes
        self.progress_file = progress_file if progress_file is not None else os.environ.get("PANDORA_PROGRESS_FILE")
        self.interval = interval if interval is not None else float(os.environ.get("PANDORA_PROGRESS_INTERVAL", "30"))
        self.start = time.monotonic()

    def snapshot(self):
        totals = list(self.totals)
        done = list(self.done)
        return totals, done

    def summary_line(self, totals, done, status: str = "") -> str:
        elapsed = time.monotonic() - self.start
        known = all(t >= 0 for t in totals)
        n_total = sum(t for t in totals if t >= 0)
        n_done = sum(done)
        workers_finished = sum(1 for t, d in zip(totals, done) if t >= 0 and d >= t)
        if known:
            eta = ""
            if 0 < n_done < n_total:
                eta = f" eta {_fmt_duration(elapsed * (n_total - n_done) / n_done)}"
            body = f"{_bar(n_done, n_total)} {n_done}/{n_total} units {_pct(n_done, n_total)}{eta}"
        else:
            ready = sum(1 for t in totals if t >= 0)
            body = f"{_bar(0, -1)} preparing circuit ({ready}/{len(totals)} workers ready)"
        tail = f" | workers done {workers_finished}/{len(totals)} | elapsed {_fmt_duration(elapsed)}"
        return f"[pandora node {self.node_id}/{self.n_nodes}] {body}{tail}{status}"

    def detail(self, totals, done, status: str = "") -> str:
        lines = [time.strftime("%Y-%m-%d %H:%M:%S"), self.summary_line(totals, done, status), ""]
        width = len(str(len(totals) - 1))
        for w, (t, d) in enumerate(zip(totals, done)):
            count = f"{d}/{t}" if t >= 0 else "preparing"
            lines.append(f"  worker {w:>{width}} {_bar(d, t)} {_pct(d, t)} {count}")
        return "\n".join(lines) + "\n"

    def report(self, status: str = "") -> None:
        totals, done = self.snapshot()
        print(self.summary_line(totals, done, status), flush=True)
        if self.progress_file:
            tmp = self.progress_file + ".tmp"
            try:
                with open(tmp, "w") as stream:
                    stream.write(self.detail(totals, done, status))
                os.replace(tmp, self.progress_file)
            except OSError as exc:
                print(f"[pandora node {self.node_id}] cannot write progress file: {exc}", flush=True)

    def monitor(self, is_running: Callable[[], bool], poll: float = 1.0) -> None:
        """Report every `interval` seconds until is_running() returns False."""
        next_report = time.monotonic()
        while is_running():
            if time.monotonic() >= next_report:
                self.report()
                next_report = time.monotonic() + self.interval
            time.sleep(poll)
        self.report(" | all workers exited")
