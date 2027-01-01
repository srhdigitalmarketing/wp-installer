"""IP synchronization exposes status without locks and serializes only mutations."""
import contextlib
import io
import json
import unittest
from unittest import mock

from wpi import cli


class NetworkCLITests(unittest.TestCase):
    def report(self, **extra):
        return {'enabled': True, 'status': 'ready', 'current_ips': ['8.8.8.8'],
                'previous_ips': ['1.1.1.1'], 'domains': [], **extra}

    def invoke(self, args, manager, lock=None):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.sys, 'platform', 'linux'), \
             mock.patch.object(cli.os, 'geteuid', return_value=0, create=True), \
             mock.patch.object(cli, 'Manager', return_value=manager), \
             mock.patch.object(cli, 'operation_lock', lock or mock.Mock(
                 return_value=contextlib.nullcontext())), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = cli.main(args)
        return result, output.getvalue(), errors.getvalue()

    def test_status_remains_readonly_while_operation_is_busy_and_omits_private_fields(self):
        manager = mock.Mock()
        manager.network_status.return_value = self.report(credentials='private-password')
        lock = mock.Mock(side_effect=ValueError('occupied'))
        result, output, errors = self.invoke(['ip-status'], manager, lock)
        self.assertEqual(result, 0)
        self.assertIn('8.8.8.8', output)
        self.assertNotIn('private-password', output + errors)
        self.assertEqual(manager.mock_calls, [mock.call.network_status()])
        lock.assert_not_called()

    def test_explicit_ipv4_ipv6_and_automatic_changes_acquire_one_lock_without_confirmation(self):
        for address in (None, '8.8.8.8', '2606:4700:4700::1111'):
            with self.subTest(address=address):
                events = []

                @contextlib.contextmanager
                def operation():
                    events.append('locked')
                    yield
                    events.append('unlocked')

                manager = mock.Mock()
                manager.change_server_ip.side_effect = lambda value: (
                    events.append(('changed', value)) or self.report(changed=True))
                lock = mock.Mock(side_effect=operation)
                with mock.patch('builtins.input', side_effect=AssertionError('Unexpected prompt')):
                    result, _, _ = self.invoke(['ip-change'] + ([address] if address else []), manager, lock)
                self.assertEqual(result, 0)
                self.assertEqual(events, ['locked', ('changed', address), 'unlocked'])
                self.assertEqual(manager.mock_calls, [mock.call.change_server_ip(address)])
                lock.assert_called_once_with()

    def test_busy_manual_change_does_not_mutate_or_claim_success(self):
        manager = mock.Mock()
        lock = mock.Mock(side_effect=ValueError('Operasi WPI lain sedang berjalan.'))
        result, output, errors = self.invoke(['ip-change', '8.8.8.8'], manager, lock)
        self.assertEqual(result, 1)
        self.assertEqual(output, '')
        self.assertIn('Operasi WPI lain', errors)
        self.assertEqual(manager.mock_calls, [])

    def test_timer_skips_busy_lock_quietly_without_mutating(self):
        manager = mock.Mock()
        lock = mock.Mock(side_effect=ValueError('occupied'))
        result, output, errors = self.invoke(['network-tick'], manager, lock)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output), {'skipped': 'operation-busy'})
        self.assertEqual(errors, '')
        self.assertEqual(manager.mock_calls, [])
        lock.assert_called_once_with()

    def test_timer_serializes_backend_and_does_not_disguise_policy_failure_as_busy(self):
        manager = mock.Mock()
        manager.network_tick.return_value = {'changed': False, 'status': 'ready'}
        lock = mock.Mock(return_value=contextlib.nullcontext())
        result, output, errors = self.invoke(['network-tick'], manager, lock)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output), manager.network_tick.return_value)
        self.assertEqual(errors, '')
        self.assertEqual(manager.mock_calls, [mock.call.network_tick()])
        lock.assert_called_once_with()

        manager.network_tick.side_effect = ValueError('Konfigurasi jaringan tidak valid.')
        result, output, errors = self.invoke(['network-tick'], manager)
        self.assertEqual(result, 1)
        self.assertEqual(output, '')
        self.assertNotIn('operation-busy', errors)
        self.assertIn('Konfigurasi jaringan tidak valid', errors)

    def test_bootstrap_activation_acquires_one_lock_and_calls_only_enable_network(self):
        events = []

        @contextlib.contextmanager
        def operation():
            events.append('locked')
            yield
            events.append('unlocked')

        manager = mock.Mock()
        manager.enable_network.side_effect = lambda: (events.append('enable') or self.report())
        lock = mock.Mock(side_effect=operation)
        result, output, errors = self.invoke(['network-enable'], manager, lock)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output), self.report())
        self.assertEqual(errors, '')
        self.assertEqual(events, ['locked', 'enable', 'unlocked'])
        self.assertEqual(manager.mock_calls, [mock.call.enable_network()])
        lock.assert_called_once_with()

    def test_menu_prompts_before_lock_and_preserves_provider_dns_scope(self):
        for address, expected in (('', None), ('AUTO', None), ('8.8.8.8', '8.8.8.8')):
            with self.subTest(address=address):
                events = []
                manager = mock.Mock()
                manager.config = {'stack': 'nginx', 'database': 'mariadb', 'php_version': '8.3'}
                manager.change_server_ip.return_value = self.report()

                @contextlib.contextmanager
                def operation():
                    events.append('locked')
                    yield

                def prompt(label):
                    events.append('prompt')
                    return next(answers)

                answers = iter(['21', address, '', '0'])
                lock = mock.Mock(side_effect=operation)
                with mock.patch('builtins.input', side_effect=prompt):
                    result, output, _ = self.invoke(['menu'], manager, lock)
                self.assertEqual(result, 0)
                self.assertIn('(21) Ganti IP VPS / sinkronisasi jaringan', output)
                self.assertIn('sinkronisasi jaringan  (0) Keluar', output)
                self.assertIn('diterapkan oleh penyedia VPS', output)
                self.assertIn('DNS A/AAAA', output)
                self.assertEqual(events[:3], ['prompt', 'prompt', 'locked'])
                self.assertEqual(manager.mock_calls, [mock.call.change_server_ip(expected)])
                lock.assert_called_once_with()

    def test_parser_accepts_only_one_optional_address(self):
        self.assertIsNone(cli.parser().parse_args(['ip-change']).address)
        self.assertEqual(cli.parser().parse_args(['ip-change', '8.8.8.8']).address, '8.8.8.8')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            cli.parser().parse_args(['ip-change', '8.8.8.8', '1.1.1.1'])
        self.assertEqual(error.exception.code, 2)

    def test_human_report_distinguishes_pending_dns_from_completed_and_omits_unknown_data(self):
        manager = mock.Mock()
        manager.change_server_ip.return_value = self.report(
            status='waiting_dns', pending_domains=['example.com'], changed=True,
            domains=[{'host': 'example.com', 'status': 'waiting_dns', 'DB_PASSWORD': 'private-secret'}],
            backup='/var/lib/wpi/network-backups/fixture', credentials='private-password')
        result, output, errors = self.invoke(['ip-change'], manager)
        self.assertEqual(result, 0)
        self.assertIn('Jaringan VPS: Menunggu DNS domain.', output)
        self.assertIn('example.com: Menunggu DNS domain.', output)
        self.assertIn('Domain belum siap: example.com.', output)
        self.assertIn('Sinkronisasi otomatis: Aktif.', output)
        self.assertIn('Backup konfigurasi: /var/lib/wpi/network-backups/fixture', output)
        self.assertNotIn('private-secret', output + errors)
        self.assertNotIn('private-password', output + errors)
        self.assertNotIn('Jaringan VPS: Siap.', output)

    def test_ssl_retry_is_not_mislabeled_as_dns_failure_and_other_states_have_clear_labels(self):
        manager = mock.Mock()
        manager.network_status.return_value = self.report(
            status='pending', pending_domains=['example.com', 'alias.example.com', 'new.example.com'],
            domains=[{'host': 'example.com', 'status': 'retry_ssl'},
                     {'host': 'alias.example.com', 'status': 'issuing'},
                     {'host': 'new.example.com', 'status': 'unchecked'}])
        result, output, errors = self.invoke(['ip-status'], manager)
        self.assertEqual(result, 0)
        self.assertEqual(errors, '')
        self.assertIn('Jaringan VPS: Menunggu kesiapan domain / SSL.', output)
        self.assertIn('example.com: SSL akan dicoba kembali otomatis.', output)
        self.assertIn('alias.example.com: Penerbitan SSL berlangsung.', output)
        self.assertIn('new.example.com: Menunggu pemeriksaan.', output)
        self.assertNotIn('Menunggu DNS', output)
        self.assertNotIn('DNS belum mencapai', output)

        manager.network_status.return_value = self.report(status='waiting_setup')
        result, output, _ = self.invoke(['ip-status'], manager)
        self.assertEqual(result, 0)
        self.assertIn('Jaringan VPS: Menunggu setup WPI.', output)


if __name__ == '__main__':
    unittest.main()
