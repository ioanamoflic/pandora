"""Exercise Slurm submission and per-node container setup without a cluster."""
import json
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOCK_TOOL = '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ['TOOL_LOG'], 'a') as stream:
    stream.write(json.dumps({'tool': name, 'args': args,
                            'repo': os.environ.get('PANDORA_REPO_DIR')}) + '\\n')
if name == 'sbatch':
    print('Submitted batch job 123')
elif name == 'srun':
    tasks = int(next(arg.split('=', 1)[1] for arg in args if arg.startswith('--ntasks=')))
    command = args[args.index('bash'):]
    for rank in range(tasks):
        result = subprocess.run(command, env=dict(os.environ, SLURM_PROCID=str(rank)))
        if result.returncode:
            sys.exit(result.returncode)
elif name in ('singularity', 'apptainer') and os.environ.get('FAIL_RANK'):
    if 'PANDORA_NODE_ID=' + os.environ['FAIL_RANK'] in args:
        sys.exit(7)
'''


class ClusterLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / 'image with spaces.sif'
        self.image.touch()
        for name in ('sbatch', 'srun', 'singularity', 'apptainer'):
            executable = self.root / name
            executable.write_text(MOCK_TOOL)
            executable.chmod(0o755)
        self.log = self.root / 'tools.jsonl'
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(('SLURM_', 'PANDORA_'))}
        self.env.update(
            PATH=str(self.root) + ':' + os.environ['PATH'],
            TOOL_LOG=str(self.log), PANDORA_IMAGE=str(self.image),
            PANDORA_DATA_ROOT=str(self.root / 'scratch with spaces'),
            PANDORA_LOG_DIR=str(self.root / 'logs'),
            PANDORA_ACCOUNT='project_test',
        )
        self.args = ['main.py', '--config', 'config with spaces.json', 'rsa',
                     '--nodes', '3', '--nproc', '4', '--n', '64']

    def run_launcher(self, name='run_apptainer_lumi.sh', args=None):
        return subprocess.run(['bash', str(ROOT / name), *(self.args if args is None else args)],
                              env=self.env, text=True, capture_output=True)

    def calls(self, tool):
        return [entry['args'] for line in self.log.read_text().splitlines()
                if (entry := json.loads(line))['tool'] == tool]

    def test_batch_requests_nodes_and_workers_per_node(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        batch, = self.calls('sbatch')
        for option in ('--nodes=3', '--ntasks=3', '--ntasks-per-node=1', '--cpus-per-task=4'):
            self.assertIn(option, batch)
        self.assertEqual(batch[-len(self.args):], self.args)
        self.assertIn('Submitted batch job 123', result.stdout)

    def test_each_rank_gets_its_own_database_and_complete_arguments(self):
        for launcher, runtime in [('run_apptainer_lumi.sh', 'singularity'),
                                  ('run_apptainer_toubkal.sh', 'apptainer')]:
            with self.subTest(launcher=launcher):
                self.log.unlink(missing_ok=True)
                self.env.update(SLURM_JOB_ID='123', SLURM_JOB_NUM_NODES='3', SLURM_CPUS_PER_TASK='4')
                result = self.run_launcher(launcher)
                self.assertEqual(result.returncode, 0, result.stderr)
                step, = self.calls('srun')
                for option in ('--nodes=3', '--ntasks=3', '--ntasks-per-node=1',
                               '--cpus-per-task=4', '--kill-on-bad-exit=1'):
                    self.assertIn(option, step)
                calls = self.calls(runtime)
                containers = [c for c in calls if '/pandora/apptainer/run_node.sh' in c]
                self.assertEqual(len(containers), 3)
                collector, = [c for c in calls if '/pandora/src/pandora/db/central_collector.py' in c]
                self.assertEqual(collector[collector.index('--nodes') + 1], '3')
                self.assertEqual(collector[collector.index('--workers') + 1], '4')
                run_dir = Path(next(a for a in collector if a.endswith(':/pandora-runs')).rsplit(':', 1)[0])
                password = run_dir / 'db-password'
                self.assertEqual(password.stat().st_mode & 0o777, 0o600)
                self.assertEqual(len(password.read_text()), 48)
                directories = []
                host = subprocess.run(['hostname', '-s'], capture_output=True, text=True).stdout.strip()
                for rank, command in enumerate(containers):
                    self.assertIn(f'PANDORA_NODE_ID={rank}', command)
                    self.assertIn('PANDORA_NODE_COUNT=3', command)
                    self.assertIn('PANDORA_WORKER_COUNT=4', command)
                    self.assertIn('/pandora/apptainer/run_node.sh', command)
                    self.assertEqual(command[-len(self.args):], self.args)
                    binding = next(arg for arg in command if arg.endswith(':/pandora-run'))
                    directory = Path(binding.rsplit(':', 1)[0])
                    # Named after the host; this mock runs every rank on one machine,
                    # so the later ranks append their node ID.
                    self.assertEqual(directory.name, f'node-{host}' if rank == 0 else f'node-{host}-{rank}')
                    self.assertEqual((directory / 'node-id').read_text(), f'{rank}\n')
                    self.assertTrue((directory / 'pgdata').is_dir())
                    self.assertEqual(directory.parent, run_dir)
                    node_password = directory / 'db-password'
                    self.assertEqual(node_password.read_text(), password.read_text())
                    self.assertEqual(node_password.stat().st_mode & 0o777, 0o600)
                    self.assertIn('PANDORA_COLLECTOR=1', command)
                    directories.append(directory)
                self.assertEqual(len(set(directories)), 3)
                self.assertFalse(self.calls('sbatch'))

    def test_collector_can_be_disabled(self):
        self.env.update(SLURM_JOB_ID='123', PANDORA_COLLECTOR='0')
        result = self.run_launcher('run_apptainer_toubkal.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls('apptainer')
        self.assertEqual(len(calls), 3)
        self.assertFalse(any('/pandora/src/pandora/db/central_collector.py' in c for c in calls))
        for command in calls:
            node_dir = Path(next(a for a in command if a.endswith(':/pandora-run')).rsplit(':', 1)[0])
            self.assertFalse((node_dir / 'db-password').exists())
            self.assertFalse((node_dir.parent / 'db-password').exists())

    def test_bad_resources_fail_before_submission(self):
        for args in (['main.py', 'rsa', '--nodes', '0'],
                     ['main.py', 'rsa', '--nproc=-1'],
                     ['main.py', 'rsa', '--container_id', '0']):
            with self.subTest(args=args):
                self.assertNotEqual(self.run_launcher(args=args).returncode, 0)
        self.assertFalse(self.log.exists())

    def test_existing_allocation_must_fit_request(self):
        self.env.update(SLURM_JOB_ID='123', SLURM_JOB_NUM_NODES='2')
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Allocation has 2 nodes', result.stderr)
        self.assertFalse(self.log.exists())

    def test_failure_in_one_node_fails_the_job(self):
        self.env.update(SLURM_JOB_ID='123', FAIL_RANK='1')
        self.assertEqual(self.run_launcher().returncode, 7)

    def test_equals_syntax_and_cpu_override(self):
        self.env['PANDORA_CPUS'] = '6'
        args = ['main.py', 'rsa', '--nodes=2', '--nproc=4']
        result = self.run_launcher(args=args)
        self.assertEqual(result.returncode, 0, result.stderr)
        batch, = self.calls('sbatch')
        self.assertIn('--nodes=2', batch)
        self.assertIn('--cpus-per-task=6', batch)
        self.assertEqual(batch[-len(args):], args)

    def test_large_job_selects_standard_partition(self):
        result = self.run_launcher(args=['main.py', 'rsa', '--nodes=5', '--nproc=4'])
        self.assertEqual(result.returncode, 0, result.stderr)
        batch, = self.calls('sbatch')
        self.assertIn('--partition=standard', batch)

    def test_spooled_batch_script_uses_original_repository(self):
        spooled = self.root / 'slurm_script'
        spooled.write_text((ROOT / 'run_apptainer_lumi.sh').read_text())
        self.env.update(SLURM_JOB_ID='123', PANDORA_REPO_DIR=str(ROOT))
        result = subprocess.run(['bash', str(spooled), *self.args],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        step, = self.calls('srun')
        self.assertIn(str(ROOT / 'apptainer/slurm_node.sh'), step)
        for container in self.calls('singularity'):
            self.assertIn(str(ROOT) + ':/pandora', container)

    def test_submission_exports_repository_path(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        batch = next(json.loads(line) for line in self.log.read_text().splitlines()
                     if json.loads(line)['tool'] == 'sbatch')
        self.assertEqual(batch['repo'], str(ROOT))

    def test_spooled_script_finds_checkout_without_exported_path(self):
        spooled = self.root / 'slurm_script'
        shutil.copyfile(ROOT / 'run_apptainer_lumi.sh', spooled)
        self.env.update(SLURM_JOB_ID='123', SLURM_SUBMIT_DIR=str(ROOT))
        result = subprocess.run(['bash', str(spooled), *self.args], cwd=self.root,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        step, = self.calls('srun')
        self.assertIn(str(ROOT / 'apptainer/slurm_node.sh'), step)

    def test_toubkal_spooled_script_finds_original_checkout(self):
        spooled = self.root / 'slurm_script'
        shutil.copyfile(ROOT / 'run_apptainer_toubkal.sh', spooled)
        self.env.update(SLURM_JOB_ID='123', SLURM_SUBMIT_DIR=str(ROOT))
        result = subprocess.run(['bash', str(spooled), *self.args], cwd=self.root,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        step, = self.calls('srun')
        self.assertIn(str(ROOT / 'apptainer/slurm_node.sh'), step)
        for container in self.calls('apptainer'):
            self.assertIn(str(ROOT) + ':/pandora', container)

    def test_incomplete_checkout_reports_missing_helper(self):
        checkout = self.root / 'incomplete-checkout'
        checkout.mkdir()
        self.env['PANDORA_REPO_DIR'] = str(checkout)
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Missing launcher helper:', result.stderr)
        self.assertIn('cluster_util.sh', result.stderr)
        self.assertFalse(self.log.exists())


if __name__ == '__main__':
    unittest.main()
