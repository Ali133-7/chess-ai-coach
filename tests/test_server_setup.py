"""Installer safety boundaries and recovery; live Linux smoke is separate in CI."""
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import server_setup as setup
from scripts.promote_release import render_compose


class ServerSetupTests(unittest.TestCase):
    def test_rejects_shell_dns_and_root_path_injection(self):
        for value in ('https://chess.example', 'chess.example;id', '*.example.com',
                      '127.0.0.1', 'example.com/path', 'test.local', 'a..com'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                setup.domain_name(value)
        self.assertEqual(setup.domain_name('Chess.Example.org'), 'chess.example.org')
        for value in ('/', '/opt', '/var/lib', '/opt/../etc/chess', '/opt/chess;id', '/opt/chess studio'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                setup.safe_root(value)

    @unittest.skipIf(os.name == 'nt', 'Linux absolute path semantics')
    def test_symlink_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)
            (path / 'real').mkdir()
            (path / 'link').symlink_to(path / 'real', target_is_directory=True)
            with self.assertRaises(ValueError):
                setup.safe_root(str(path / 'link'))

    def test_remote_docker_is_rejected_before_any_command(self):
        with patch.object(setup.shutil, 'which', return_value='/usr/bin/docker'), \
             patch.dict(os.environ, {'DOCKER_HOST': 'ssh://another-server'}), \
             patch.object(setup, 'run') as run:
            with self.assertRaises(ValueError):
                setup.docker_ready()
        run.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'Linux socket binding semantics')
    def test_port_conflict_is_detected_without_killing_owner(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            with self.assertRaises(OSError):
                setup.available_port(listener.getsockname()[1])
            self.assertGreater(listener.fileno(), -1)

    def test_unmanaged_directory_and_unknown_marker_are_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / 'existing.txt'
            old.write_text('working deployment')
            with self.assertRaises(ValueError):
                setup.managed_state(root)
            setup.save(root / 'installation.json', {'format': 999, 'root': str(root)})
            with self.assertRaises(ValueError):
                setup.managed_state(root)
            self.assertEqual(old.read_text(), 'working deployment')

    def test_existing_install_rerun_never_rebuilds_or_rewrites(self):
        args = Mock(root=Path('/opt/chess-test'), port=8001, domain='')
        state = {'commit': 'a'*40, 'port': 8001, 'domain': '', 'phase': 'ready'}
        with patch.object(setup, 'trusted_parent'), patch.object(setup, 'health', return_value={'healthy': True}), \
             patch.object(setup, 'run') as run, patch.object(setup, 'atomic') as atomic:
            self.assertTrue(setup.install(args, state, 'a'*40, {})['healthy'])
        run.assert_not_called()
        atomic.assert_not_called()
        with self.assertRaises(ValueError):
            setup.install(args, state, 'b'*40, {})

    def test_generated_compose_keeps_private_binding_and_coordinated_release(self):
        source = setup.compose_text(Path('/opt/chess-test'), 'sha256:'+'a'*64, 18001, 'chess-test')
        image = setup.REPOSITORY + '@sha256:' + 'b'*64
        updated = render_compose(source, setup.SERVICES, image)
        self.assertEqual(updated.count(image), 4)
        self.assertIn('127.0.0.1:18001:8001', updated)
        self.assertNotIn('80:80', updated)
        self.assertEqual(updated.count('max-size: "10m"'), 4)
        self.assertEqual(updated.count('cap_drop: ["ALL"]'), 4)
        self.assertIn('service_healthy', updated)

    def test_failed_encrypted_backup_restarts_services_and_preserves_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'data').mkdir()
            (root / 'runtime').mkdir()
            (root / 'data/studio.sqlite3').touch()
            with patch.object(setup, 'resources'), patch.object(setup, 'run', side_effect=RuntimeError('restore drill failed')), \
                 patch.object(setup, 'dc') as dc, patch.object(setup, 'wait_health') as health:
                with self.assertRaisesRegex(RuntimeError, 'restore drill failed'):
                    setup.backup(root, {})
            self.assertEqual(dc.call_args_list[0].args[1], 'stop')
            self.assertEqual(dc.call_args_list[-1].args[1], 'up')
            health.assert_called_once()
            config = json.loads((root / 'runtime/backup.json').read_text())
            self.assertNotIn(str(root / 'secrets'), config['private_includes'])

    def test_disk_budget_reserves_restore_and_migration_space(self):
        meminfo = 'MemTotal: 8388608 kB\nMemAvailable: 6291456 kB\n'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(Path, 'read_text', return_value=meminfo), \
                 patch.object(setup.shutil, 'disk_usage', return_value=Mock(free=2*1024**3)):
                with self.assertRaisesRegex(ValueError, 'Insufficient free disk'):
                    setup.resources(root)

    @unittest.skipIf(os.name == 'nt', 'Git archive test runs on Linux')
    def test_archive_excludes_ignored_secrets_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td)
            source = parent / 'git'
            source.mkdir()
            def git(*args):
                subprocess.run(['git', '-C', str(source), *args], check=True, capture_output=True)
            git('init')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Installer test')
            (source / '.gitignore').write_text('.env\n')
            (source / '.env').write_text('PRIVATE_KEY=never-copy')
            (source / 'app.py').write_text('print("test")')
            git('add', '.')
            git('commit', '-m', 'test')
            setup.archive_source(source, parent / 'snapshot')
            self.assertFalse((parent / 'snapshot/.env').exists())
            (source / 'escape').symlink_to('/etc/passwd')
            git('add', 'escape')
            git('commit', '-m', 'unsafe link')
            with self.assertRaisesRegex(ValueError, 'unsafe entries'):
                setup.archive_source(source, parent / 'unsafe')

    @unittest.skipIf(os.name == 'nt', 'Linux path parser')
    def test_mutation_defaults_to_plan_and_rejects_unpinned_upgrade(self):
        args = setup.parser().parse_args(['install'])
        setup.validate_args(args)
        self.assertFalse(args.apply)
        args = setup.parser().parse_args(['upgrade', '--image', setup.REPOSITORY + ':latest', '--commit', 'a'*40])
        with self.assertRaisesRegex(ValueError, 'pinned'):
            setup.validate_args(args)


if __name__ == '__main__':
    unittest.main()
