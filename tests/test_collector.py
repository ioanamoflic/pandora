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
