"""Preview how an RSA run will be split across nodes x workers.

Uses the same op list, cost estimates and planner as the real run
(pandora.multithreading.parallel_decompose.plan_rsa_work), so what it prints is
what the workers will get. Run it inside the Pandora container, e.g. on Toubkal:

    singularity exec --bind $PWD:/pandora --env PYTHONPATH=/pandora/src \\
        apptainer/images/pandora.sif \\
        python3 /pandora/benchmarking/plan_partition.py --n 2048 --nodes 300 --workers 56 --rate 2500

Building the op list needs ~0.8 GB at n=512, ~3 GB at n=1024 and roughly
10 GB at n=2048, so run large sizes on a compute node.

--rate is gates (rows) per second per worker: take it from collector.log of a
short real run on the same machine type (the `rate=` value divided by the
number of workers on that node).

Printed per strategy: busy workers, efficiency (mean / max load) and the
largest per-worker load in estimated gates (and hours with --rate):
  old split : equal op *counts* per node and worker (before the change)
  planned   : cost-balanced (op, child) ranges, as parallel_decompose does now
"""
import argparse
import collections
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))


def old_split_loads(op_costs, nodes, workers):
    cum = np.concatenate([[0.0], np.cumsum(op_costs)])
    m = len(op_costs)
    loads = []
    for c in range(nodes):
        cs, ce = (m * c) // nodes, (m * (c + 1)) // nodes
        k = ce - cs
        for p in range(workers):
            loads.append(cum[cs + (k * (p + 1)) // workers] - cum[cs + (k * p) // workers])
    return np.array(loads)


def report(name, loads, rate):
    loads = np.asarray(loads)
    busy = int((loads > 0.01 * loads.max()).sum())
    line = (f"  {name:<10} busy workers {busy:>7,}/{len(loads):,}   efficiency {100 * loads.mean() / loads.max():5.1f}%"
            f"   max load {loads.max():.3g} gates")
    if rate:
        line += f" (~{loads.max() / rate / 3600:.1f} h)"
    print(line, flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, required=True, help="RSA modulus bit size")
    ap.add_argument("--nodes", type=int, required=True)
    ap.add_argument("--workers", type=int, required=True, help="workers per node (--nproc)")
    ap.add_argument("--rate", type=float, default=None, help="gates/s per worker, from collector.log")
    args = ap.parse_args()

    from pandora.multithreading.parallel_decompose import build_high_level_ops
    from pandora.multithreading.partition import plan_cuts, slice_cost, worker_slices
    from pandora.util.qualtran_util import unit_cost_prefix

    t0 = time.time()
    ops = build_high_level_ops(args.n)
    cache = {}
    prefixes = [unit_cost_prefix(op, cache) for op in ops]
    print(f"n={args.n}: {len(ops):,} high-level ops, {sum(len(p) - 1 for p in prefixes):,} work units "
          f"(built in {time.time() - t0:.0f}s)")

    op_costs = np.array([p[-1] for p in prefixes])
    total = op_costs.sum()
    by_type = collections.defaultdict(lambda: [0, 0.0])
    for op, cost in zip(ops, op_costs):
        bloq = getattr(op.gate, "bloq", op.gate)
        entry = by_type[type(bloq).__name__]
        entry[0] += 1
        entry[1] += cost
    for name, (count, cost) in sorted(by_type.items(), key=lambda kv: -kv[1][1])[:5]:
        print(f"  {name:>18}: {count:>8,} ops  {100 * cost / total:5.1f}% of the work")

    W = args.nodes * args.workers
    print(f"  estimated total {total:.3g} gates; ideal per worker {total / W:.3g}"
          + (f" (~{total / W / args.rate / 3600:.1f} h)" if args.rate else ""))
    print(f"\n{args.nodes} nodes x {args.workers} workers = {W:,} workers")
    report("old split", old_split_loads(op_costs, args.nodes, args.workers), args.rate)
    n_units = [len(p) - 1 for p in prefixes]
    cuts = plan_cuts(prefixes, W)
    report("planned", [slice_cost(prefixes, worker_slices(cuts, k, n_units)) for k in range(W)], args.rate)


if __name__ == "__main__":
    main()
