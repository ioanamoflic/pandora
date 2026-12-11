"""Check the collector's output without a running PostgreSQL server."""
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.modules.setdefault('asyncpg', types.ModuleType('asyncpg'))


def load(relative_path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load('src/pandora/db/collector.py', 'pandora_collector')


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    async def fetch(self, query):
        self.queries.append(query)
        return self.rows


class CollectorTests(unittest.TestCase):
    def count(self, rows, workers):
        import asyncio
        conn = FakeConnection(rows)
        counts = asyncio.run(collector.count_rows(conn, 'linked_circuit', workers))
        return conn, counts

    def test_counts_are_in_worker_order_and_include_idle_workers(self):
        conn, counts = self.count([{'label': '10', 'n': 5}, {'label': '2', 'n': 7}], workers=3)
        self.assertEqual(list(counts), ['0', '1', '2', '10'])
        self.assertEqual(counts, {'0': 0, '1': 0, '2': 7, '10': 5})
        self.assertIn('GROUP BY label', conn.queries[0])

    def test_line_reports_total_and_rate(self):
        line, total = collector.format_line('3', {'0': 10, '1': 20}, previous_total=10, previous_time=0.0, now=10.0)
        self.assertEqual(total, 30)
        self.assertIn('node=3 total=30 delta=+20 rate=2.0/s w0=10 w1=20', line)

    def test_table_name_is_validated(self):
        with self.assertRaises(SystemExit):
            collector.parse_args(['--table', 'x; drop table y'])


if __name__ == '__main__':
    unittest.main()


# --- Central (job-wide) collector -------------------------------------------

asyncpg_stub = sys.modules['asyncpg']
for _name in ('PostgresError', 'InterfaceError'):
    if not hasattr(asyncpg_stub, _name):
        setattr(asyncpg_stub, _name, type(_name, (Exception,), {}))
if not hasattr(asyncpg_stub, 'UndefinedTableError'):
    asyncpg_stub.UndefinedTableError = type('UndefinedTableError', (asyncpg_stub.PostgresError,), {})
sys.path.insert(0, str(ROOT / 'src/pandora/db'))
central = load('src/pandora/db/central_collector.py', 'pandora_central_collector')


class FakeNodeConnection:
    def __init__(self, server):
        self.server = server
        self.closed = False

    async def execute(self, query):
        pass

    async def fetch(self, query):
        return self.server.on_query('exact')

    async def fetchval(self, query, table):
        return self.server.on_query('fast')

    def is_closed(self):
        return self.closed

    def terminate(self):
        self.closed = True

    async def close(self):
        self.closed = True


class CentralCollectorTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run_dir = Path(self.temp.name)
        self.visits = []
        self.servers = {}
        for node in (0, 2):
            self.add_node(node)

    def node_dir(self, node):
        return self.run_dir / f'node-cn{node:02d}'      # node-<hostname>

    def add_node(self, node):
        self.node_dir(node).mkdir()
        (self.node_dir(node) / 'node-id').write_text(f'{node}\n')

    def endpoint(self, node, port):
        (self.node_dir(node) / 'endpoint').write_text(f'host{node}\n{port}\nuser\npostgres\n')

    def mark(self, node, name):
        (self.node_dir(node) / name).touch()

    def collect(self, mode, script):
        """Run the collector against fake servers; script(visit_number) may change node files."""
        test = self

        class Server:
            def __init__(self, node):
                self.node = node
            def on_query(self, kind):
                test.visits.append((self.node, kind))
                script(len(test.visits))
                if kind == 'fast':
                    return 1000 * (self.node + 1)
                return [{'label': '0', 'n': 5}, {'label': '1', 'n': 7}]

        async def connect(host, port, user, database, password, timeout):
            assert password == 'secret'
            node = int(host[4:])
            return FakeNodeConnection(self.servers.setdefault(node, Server(node)))

        asyncpg_stub.connect = connect
        args = central.parse_args(['--run-dir', str(self.run_dir), '--nodes', '3', '--workers', '2',
                                   '--mode', mode, '--interval', '0', '--poll', '0'])
        import asyncio
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = asyncio.run(central.CentralCollector(args, 'secret').run())
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_round_robin_until_every_node_has_a_final_count(self):
        self.endpoint(0, 5001)
        self.endpoint(2, 5003)          # node 1's directory does not even exist yet

        def script(visit):
            if visit == 2:
                self.add_node(1)
                self.endpoint(1, 5002)
            if visit == 4:
                self.mark(0, 'finished')
            if visit == 6:
                self.mark(1, 'finished')
                self.mark(2, 'stopped')

        log = self.collect('exact', script)
        nodes = [node for node, _ in self.visits]
        self.assertEqual(nodes[:2], [0, 2])          # round 1 skips the node without an endpoint
        self.assertIn(1, nodes[2:4])                 # ... and picks it up in round 2
        final0 = (self.node_dir(0) / 'final-count').read_text()
        self.assertIn('node=0 host=cn00 FINAL total=12 w0=5 w1=7', final0)
        self.assertTrue((self.node_dir(1) / 'final-count').exists())
        self.assertFalse((self.node_dir(2) / 'final-count').exists())
        self.assertIn('collector exiting', log)
        status = (self.run_dir / 'collector-status.txt').read_text()
        self.assertIn('done=2', status)
        self.assertIn('stopped=1', status)
        self.assertIn('host0:5001', status)
        self.assertIn('cn01', status)

    def test_fast_mode_reports_node_totals(self):
        self.add_node(1)
        for node in range(3):
            self.endpoint(node, 5000 + node)

        def script(visit):
            if visit == 3:
                for node in range(3):
                    self.mark(node, 'finished')

        log = self.collect('fast', script)
        self.assertTrue(all(kind == 'fast' for _, kind in self.visits))
        self.assertIn('node=2 host=cn02 FINAL total=3000', (self.node_dir(2) / 'final-count').read_text())
        self.assertIn('total=6000', log)

    def test_unreachable_finished_node_is_released_after_retries(self):
        self.add_node(1)
        self.endpoint(0, 5001)
        self.mark(0, 'finished')
        self.mark(1, 'stopped')
        self.mark(2, 'stopped')

        async def refuse(**kwargs):
            raise OSError('connection refused')

        asyncpg_stub.connect = refuse
        args = central.parse_args(['--run-dir', str(self.run_dir), '--nodes', '3',
                                   '--interval', '0', '--poll', '0'])
        import asyncio
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(central.CentralCollector(args, 'secret').run())
        self.assertIn('FINAL count failed', (self.node_dir(0) / 'final-count').read_text())

    def test_waits_for_nodes_that_never_appeared(self):
        """A missing node directory keeps the collector running (it is still 'starting')."""
        self.endpoint(0, 5001)
        self.endpoint(2, 5003)
        self.mark(0, 'finished')
        self.mark(2, 'finished')
        collector = central.CentralCollector(central.parse_args(
            ['--run-dir', str(self.run_dir), '--nodes', '3']), 'secret')
        collector.discover()
        self.assertEqual([n.id for n in collector.nodes], [0, 2])
        for node in (0, 2):
            (self.node_dir(node) / 'final-count').touch()
        self.assertFalse(collector.all_terminal())
        self.add_node(1)
        self.mark(1, 'stopped')
        collector.discover()
        self.assertTrue(collector.all_terminal())
