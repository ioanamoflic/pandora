"""Exercise decomposition coordination without importing optional quantum packages."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]


def source_definition(relative_path, name, *, member=None, namespace=None):
    tree = ast.parse((ROOT / relative_path).read_text())
    node = next(item for item in tree.body if getattr(item, 'name', None) == name)
    if member:
        node = next(item for item in node.body if getattr(item, 'name', None) == member)
    module = ast.Module(
        body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), node],
        type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {} if namespace is None else namespace
    exec(compile(module, relative_path, 'exec'), namespace)
    return namespace[member or name]


Builder = source_definition('src/pandora/translation/circuit_to_dag.py', 'PandoraWindowedBuilder')


class ParallelExecutionTests(unittest.TestCase):
    def test_builders_allocate_disjoint_gate_ids_for_every_worker(self):
        for workers in (1, 2, 12):
            allocated = []
            for worker in range(workers):
                builder = Builder(label=str(worker), id_start=worker, id_step=workers)
                allocated.extend(builder._new_id() for _ in range(25))
            self.assertEqual(sorted(allocated), list(range(workers * 25)))

    def test_default_builder_ids_remain_sequential(self):
        builder = Builder()
        self.assertEqual([builder._new_id() for _ in range(4)], [0, 1, 2, 3])

    def test_invalid_id_ranges_are_rejected(self):
        for settings in ({'id_start': -1}, {'id_step': 0}):
            with self.assertRaises(ValueError):
                Builder(**settings)

    def test_worker_processes_exactly_its_slices(self):
        seen, closed = [], []

        class Database:
            def __init__(self, config):
                pass

            async def connect(self):
                pass

            async def close(self):
                closed.append(True)

        class WorkerBuilder:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def consume(self, batch):
                return [batch]

            def finalize(self):
                return []

        inserted = []

        class Repo:
            def __init__(self, db):
                pass

            async def insert_copy(self, out):
                inserted.extend(out)

        def decompose_op_range(op, window_size, child_start, child_end, expected_children, on_child):
            end = expected_children if child_end is None else child_end
            for unit in range(child_start, end):
                seen.append((op, unit))
                if on_child:
                    on_child()
                yield [(op, unit)]

        worker_main = source_definition(
            'src/pandora/multithreading/parallel_decompose.py', '_worker_main',
            namespace={
                'PandoraDB': Database,
                'GateRepository': Repo,
                'PandoraWindowedBuilder': WorkerBuilder,
                'decompose_op_range': decompose_op_range,
            },
        )
        ops = ['a', 'b', 'c']
        slices = [(0, 3, 5, 5), (1, 0, 1, 1), (2, 0, 2, 7)]
        totals, done = [-1, -1], [0, 0]
        asyncio.run(worker_main(1, 2, ops, slices, 100, progress_totals=totals, progress_done=done))
        expected = [('a', 3), ('a', 4), ('b', 0), ('c', 0), ('c', 1)]
        self.assertEqual(seen, expected)
        self.assertEqual(inserted, expected)
        self.assertEqual(totals[1], 5)
        self.assertEqual(done[1], 5)
        self.assertEqual(closed, [True])

    def test_worker_failures_reach_parent(self):
        for exitcodes in ([0, 0], [0, 1], [-9, 0]):
            processes = []

            class FakeProcess:
                def __init__(self, **kwargs):
                    self.exitcode = exitcodes[len(processes)]
                    self.joined = False
                    processes.append(self)

                def start(self):
                    pass

                def join(self):
                    self.joined = True

                def is_alive(self):
                    return False

            monitored = []

            class FakeProgress:
                def __init__(self, totals, done, **kwargs):
                    pass

                def monitor(self, is_running):
                    monitored.append(is_running())

            decompose = source_definition(
                'src/pandora/db/service.py', 'PandoraService', member='parallel_decompose',
                namespace={
                    'Process': FakeProcess,
                    'worker_entry': object(),
                    'create_counters': lambda n: ([-1] * n, [0] * n),
                    'NodeProgress': FakeProgress,
                    'build_high_level_ops': lambda N: ['op'],
                    'plan_rsa_work': lambda ops, c, nc, nprocs: ([[(0, 0, 1, 1)]] * nprocs, [[0.0, 1.0]], 1.0),
                    'slice_cost': lambda prefixes, slices: 0.5,
                    'time': __import__('time'),
                    'gc': __import__('gc'),
                },
            )
            service = SimpleNamespace(window_size=100)
            if any(exitcodes):
                with self.assertRaisesRegex(RuntimeError, 'RSA decomposition failed'):
                    decompose(service, nprocs=2)
            else:
                decompose(service, nprocs=2)
            self.assertTrue(all(p.joined for p in processes))
            self.assertEqual(monitored, [False])


def load_module(relative_path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PartitionPlanTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        self.np = np
        self.partition = load_module('src/pandora/multithreading/partition.py', 'pandora_partition')

    def random_prefixes(self, rng, n_ops):
        prefixes = []
        for _ in range(n_ops):
            k = int(rng.choice([1, 1, 3, 40]))
            costs = rng.choice([1.0, 1.0, 2800.0], size=k)
            prefixes.append(self.np.concatenate([[0.0], self.np.cumsum(costs)]))
        return prefixes

    def test_every_unit_is_assigned_exactly_once_in_order(self):
        rng = self.np.random.default_rng(7)
        for n_ops, nodes, workers in ((1, 1, 1), (5, 3, 4), (40, 7, 5), (3, 10, 8)):
            prefixes = self.random_prefixes(rng, n_ops)
            n_units = [len(p) - 1 for p in prefixes]
            cuts = self.partition.plan_cuts(prefixes, nodes * workers)
            self.assertEqual(len(cuts), nodes * workers + 1)
            self.assertEqual(cuts[0], (0, 0))
            self.assertEqual(cuts[-1], (n_ops, 0))
            covered = []
            for part in range(nodes * workers):
                for i, start, end, total in self.partition.worker_slices(cuts, part, n_units):
                    self.assertEqual(total, n_units[i])
                    self.assertLess(start, end)
                    covered.extend((i, j) for j in range(start, end))
            expected = [(i, j) for i, k in enumerate(n_units) for j in range(k)]
            self.assertEqual(covered, expected)

    def test_loads_are_balanced_to_within_one_unit(self):
        np = self.np
        # 8 CtrlScaleModAdd-like ops of 64 units each, plus cheap single-unit ops.
        heavy = np.concatenate([[0.0], np.cumsum([1.0, 2800.0, 1.0] * 64)])
        light = np.array([0.0, 1.0])
        prefixes = [light] * 10 + [heavy, heavy, light] * 4 + [light] * 10
        n_units = [len(p) - 1 for p in prefixes]
        parts = 37
        cuts = self.partition.plan_cuts(prefixes, parts)
        loads = [self.partition.slice_cost(prefixes, self.partition.worker_slices(cuts, k, n_units))
                 for k in range(parts)]
        total = sum(p[-1] for p in prefixes)
        self.assertAlmostEqual(sum(loads), total)
        self.assertLessEqual(max(loads), total / parts + 2800.0 + 2.0)
        self.assertGreater(min(loads), total / parts - 2800.0 - 2.0)

    def test_more_workers_than_units_leaves_some_idle(self):
        prefixes = [self.np.array([0.0, 5.0])] * 3
        cuts = self.partition.plan_cuts(prefixes, 8)
        slices = [self.partition.worker_slices(cuts, k, [1, 1, 1]) for k in range(8)]
        self.assertEqual(sorted(s[0][0] for s in slices if s), [0, 1, 2])


class ProgressReportTests(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'pandora_progress', ROOT / 'src/pandora/multithreading/progress.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.NodeProgress = module.NodeProgress

    def test_summary_waits_for_every_worker_total(self):
        progress = self.NodeProgress([5, -1], [2, 0], node_id=1, n_nodes=4, interval=1)
        line = progress.summary_line(*progress.snapshot())
        self.assertIn('node 1/4', line)
        self.assertIn('preparing circuit (1/2 workers ready)', line)

    def test_summary_and_file_show_units_done(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'progress.txt'
            progress = self.NodeProgress([4, 6], [4, 1], progress_file=str(path), interval=1)
            progress.report()
            text = path.read_text()
        self.assertIn('5/10 units  50.0%', text)
        self.assertIn('workers done 1/2', text)
        self.assertIn('worker 0 [' + '#' * 30 + '] 100.0% 4/4', text)
        self.assertIn('worker 1', text)

    def test_monitor_reports_until_workers_exit(self):
        progress = self.NodeProgress([1], [0], interval=0)
        states = iter([True, True, False])
        progress.monitor(lambda: next(states), poll=0)


if __name__ == '__main__':
    unittest.main()
