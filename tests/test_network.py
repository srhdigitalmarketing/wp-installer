"""Address adaptation stays isolated, recoverable, and independent of OS/DNS APIs."""
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from wpi import core
from wpi.network import Network, _NoRedirect, _public
from wpi.web import HEADER


class FakeLink:
    def __init__(self, name):
        self.name = name

    def is_symlink(self):
        return True


class FakeLinks:
    def __truediv__(self, name):
        return FakeLink(name)


class FakeWeb:
    def __init__(self, base):
        self.available = base / 'available'
        self.available.mkdir()
        self.enabled = FakeLinks()
        self.service = 'nginx'
        self.calls, self.issued = [], []
        self.certificates = True
        self.fail_activation = False
        self.fail_acme = False

    def body_limit_contents(self, sites, pma=None):
        values = {'wpi-' + site['id'] + '.conf': HEADER + 'listen 80;\n# ' + site['primary']
                  for site in sites}
        if pma:
            values['wpi-pma.conf'] = HEADER + '# ' + pma['domain']
        return values

    def write_managed_sites(self, sites, pma=None, verify=None):
        self.calls.append('activate')
        changes = self.body_limit_contents(sites, pma)
        before = {name: (self.available / name).read_bytes() if (self.available / name).exists() else None
                  for name in changes}
        try:
            for name, content in changes.items():
                (self.available / name).write_bytes(content.encode())
            if self.fail_activation:
                raise RuntimeError('Activation failed')
            if verify:
                verify()
        except BaseException:
            for name, content in before.items():
                path = self.available / name
                path.write_bytes(content) if content is not None else path.unlink(missing_ok=True)
            raise

    def _link_targets(self, link, target, recorded):
        return str(target) == recorded

    def certificate_ready(self, host):
        return self.certificates

    def obtain_certificate(self, host, email, root):
        self.issued.append(host)
        if self.fail_acme:
            raise RuntimeError('ACME failed')

    def write_site(self, site):
        self.calls.append(('site', site['id']))

    def install_phpmyadmin(self, *args):
        self.calls.append('pma')


class NetworkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.addresses = ['1.1.1.1']
        self.commands = []

        def runner(argv, **kwargs):
            self.commands.append((argv, kwargs))
            value = json.dumps([{'ifname': 'lo', 'addr_info': [
                {'local': address, 'scope': 'global'} for address in self.addresses]}]) if argv[0] == 'ip' else ''
            return subprocess.CompletedProcess(argv, 0, value, '')

        self.manager = core.Manager(self.base / 'data', self.base / 'backups', runner)
        core.atomic_json(self.manager.data / 'config.json', {'stack': 'nginx', 'php_version': '8.3',
                                                           'setup_complete': True})
        self.www = self.base / 'www'
        self.patch = mock.patch.object(core, 'WWW', self.www)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.root = self.www / 'abcdef123456' / 'public'
        self.root.mkdir(parents=True)
        self.site = {'id': 'abcdef123456', 'primary': 'primary.example.com',
                     'aliases': ['alias.example.com'], 'secondary': ['redirect.example.com'],
                     'root': str(self.root), 'tls': ['primary.example.com', 'alias.example.com', 'redirect.example.com'],
                     'email': 'owner@example.com', 'status': 'active',
                     'redis_cache': {'enabled': True}, 'file_editor_enabled': True}
        self.manager.save_site(self.site)
        self.web = FakeWeb(self.base)
        patch = mock.patch.object(core.Manager, 'web', new_callable=mock.PropertyMock, return_value=self.web)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch('wpi.network.os.readlink', side_effect=lambda link: str(self.web.available / link.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.network = Network(self.manager)
        self.network.units = self.base / 'units'
        self.network._dns = mock.Mock(return_value=['1.1.1.1'])
        self.local_ok, self.public_ok, self.nat_ok = True, True, False
        self.network._probe = mock.Mock(side_effect=lambda host, root, connect=None:
                                        self.public_ok if connect is None else
                                        self.local_ok if connect in ('127.0.0.1', '::1') else self.nat_ok)
        patch = mock.patch('wpi.network.time.sleep')
        patch.start()
        self.addCleanup(patch.stop)

    def baseline(self):
        self.network.enable()
        for name, content in self.web.body_limit_contents([self.site]).items():
            (self.web.available / name).write_bytes(content.encode())
        self.network.apply()
        self.web.calls.clear()

    def test_public_ip_validation_rejects_nonpublic_or_shell_like_input(self):
        for value in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '192.0.2.1', '::1',
                      'fe80::1', 'ff02::1', '1.1.1.1/24', '1.1.1.1:80', '1.1.1.1;id', ' 1.1.1.1', True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _public(value)
        self.assertEqual(_public('2606:4700:4700::1111'), '2606:4700:4700::1111')

    def test_global_loopback_alias_and_ipv6_are_detected_without_excluding_lo(self):
        self.addresses = ['1.1.1.1', '2606:4700:4700::1111', '127.0.0.1', '10.0.0.1']
        self.assertEqual(self.network._assigned_ips(), ['1.1.1.1', '2606:4700:4700::1111'])

    def test_detection_excludes_deprecated_tentative_and_invalid_addresses(self):
        response = [{'addr_info': [{'scope': 'global', 'local': '1.1.1.1', 'flags': ['tentative']},
                                  {'scope': 'global', 'local': '8.8.8.8', 'preferred_life_time': 0},
                                  {'scope': 'global', 'local': '2606:4700:4700::1111', 'tentative': True},
                                  {'scope': 'global', 'local': '2606:4700:4700::1001', 'dadfailed': True},
                                  {'scope': 'global', 'local': '8.8.4.4', 'deprecated': True},
                                  {'scope': 'global', 'local': 'invalid'},
                                  {'scope': 'global', 'local': '9.9.9.9'}]}]
        with mock.patch.object(self.manager, 'runner', return_value=subprocess.CompletedProcess([], 0, json.dumps(response), '')):
            self.assertEqual(self.network._assigned_ips(), ['9.9.9.9'])

    def test_enable_baselines_only_and_readonly_status_has_no_effect(self):
        report = self.network.enable()
        self.assertTrue(report['enabled'])
        self.assertEqual(self.web.calls, [])
        self.assertTrue((self.network.units / 'wpi-network.timer').exists())
        self.assertIn('OnUnitActiveSec=5min', (self.network.units / 'wpi-network.timer').read_text())
        before = self.network.path.read_bytes()
        self.commands.clear()
        self.network.status()
        self.assertEqual(self.commands, [])
        self.assertEqual(self.network.path.read_bytes(), before)
        if os.name != 'nt':
            self.assertEqual(self.network.path.stat().st_mode & 0o777, 0o600)

    def test_foreign_timer_preflight_does_not_write_state_or_replace_unit(self):
        self.network.units.mkdir()
        foreign = self.network.units / 'wpi-network.timer'
        foreign.write_text('Not owned')
        with self.assertRaisesRegex(ValueError, 'bukan milik'):
            self.network.enable()
        self.assertEqual(foreign.read_text(), 'Not owned')
        self.assertFalse(self.network.path.exists())

    def test_change_rewrites_managed_bind_and_preserves_site_and_certificates(self):
        self.baseline()
        before_site = (self.manager.data / 'sites' / (self.site['id'] + '.json')).read_bytes()
        old = self.web.available / ('wpi-' + self.site['id'] + '.conf')
        old.write_bytes((HEADER + 'listen 1.1.1.1:80;').encode())
        self.addresses = ['8.8.8.8']
        report = self.network.apply('8.8.8.8')
        self.assertEqual(report['previous_ips'], ['1.1.1.1'])
        self.assertEqual(report['current_ips'], ['8.8.8.8'])
        self.assertEqual(report['status'], 'ready')
        self.assertNotIn('1.1.1.1:80', old.read_text())
        backup = Path(report['backup'])
        self.assertEqual((backup / old.name).read_text(), HEADER + 'listen 1.1.1.1:80;')
        if os.name != 'nt':
            self.assertEqual((backup / old.name).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.web.issued, [])
        self.assertEqual((self.manager.data / 'sites' / (self.site['id'] + '.json')).read_bytes(), before_site)
        self.assertEqual(self.web.calls, ['activate'])
        self.assertFalse(any(argv[0] in ('netplan', 'ufw', 'iptables', 'mysql', 'runuser') for argv, _ in self.commands))

    def test_local_probe_or_activation_failure_rolls_back_vhosts_and_state(self):
        for cause in ('local', 'activation', 'state'):
            with self.subTest(cause=cause):
                self.local_ok = True
                self.web.fail_activation = False
                self.addresses = ['1.1.1.1']
                self.baseline()
                before_state = self.network.path.read_bytes()
                config = self.web.available / ('wpi-' + self.site['id'] + '.conf')
                before_config = config.read_bytes()
                self.addresses = ['8.8.8.8']
                self.local_ok = cause != 'local'
                self.web.fail_activation = cause == 'activation'
                patch = mock.patch.object(self.network, '_save', side_effect=OSError('disk failure')) if cause == 'state' else mock.patch.object(self.network, '_save', wraps=self.network._save)
                with patch, self.assertRaises((RuntimeError, OSError)):
                    self.network.apply()
                self.assertEqual(self.network.path.read_bytes(), before_state)
                self.assertEqual(config.read_bytes(), before_config)

    def test_idempotent_apply_and_tick_do_not_reload_or_request_certificates(self):
        self.baseline()
        before = self.network.path.read_bytes()
        self.assertFalse(self.network.apply()['changed'])
        self.assertFalse(self.network.tick()['changed'])
        self.assertEqual(self.web.calls, [])
        self.assertEqual(self.web.issued, [])
        self.assertEqual(self.network.path.read_bytes(), before)

    def test_tick_does_not_repair_unrelated_vhost_drift_without_an_ip_change(self):
        self.baseline()
        config = self.web.available / ('wpi-' + self.site['id'] + '.conf')
        config.write_text(HEADER + '# user changed own managed vhost')
        self.network.tick()
        self.assertEqual(self.web.calls, [])
        self.assertIn('user changed', config.read_text())

    def test_waiting_dns_is_not_success_and_tick_retries_after_dns_proof(self):
        self.baseline()
        self.addresses = ['8.8.8.8']
        self.public_ok = False
        with mock.patch('wpi.network.time.time', return_value=1000):
            report = self.network.apply()
        self.assertEqual(report['status'], 'pending')
        self.assertEqual(set(report['pending_domains']), set(core.site_hosts(self.site)))
        self.assertEqual(self.web.issued, [])
        self.public_ok = True
        with mock.patch('wpi.network.time.time', return_value=1301):
            report = self.network.tick()
        self.assertEqual(report['status'], 'ready')
        self.assertEqual(self.web.issued, [])

    def test_existing_proxy_dns_ip_can_pass_instance_nonce_without_record_equality(self):
        self.network._dns.return_value = ['9.9.9.9']
        self.assertEqual(self.network.apply()['status'], 'ready')
        self.assertTrue(all(row['dns_ips'] == ['9.9.9.9'] for row in self.network.status()['domains']))

    def test_unknown_ip_refused_before_config_state_backup_or_reload(self):
        self.baseline()
        before = self.network.path.read_bytes()
        before_backups = list((self.manager.data / 'network-backups').iterdir()) if (self.manager.data / 'network-backups').exists() else []
        with self.assertRaisesRegex(ValueError, 'belum terbukti'):
            self.network.apply('8.8.8.8')
        self.assertEqual(self.web.calls, [])
        self.assertEqual(self.network.path.read_bytes(), before)
        self.assertEqual(list((self.manager.data / 'network-backups').iterdir()) if (self.manager.data / 'network-backups').exists() else [], before_backups)

    def test_nat_requires_instance_proof_and_auto_needs_ip_when_no_public_interface(self):
        self.addresses = ['10.0.0.1']
        self.assertEqual(self.network.apply()['status'], 'needs_ip')
        self.assertEqual(self.web.calls, [])
        self.nat_ok = True
        report = self.network.apply('8.8.8.8')
        self.assertEqual(report['current_ips'], ['8.8.8.8'])
        self.assertEqual(report['status'], 'ready')
        self.assertEqual(self.network._state()['nat_ips'], ['8.8.8.8'])

    def test_missing_certificate_cooldown_is_persisted_before_request_and_survives_ip_change(self):
        self.baseline()
        self.web.certificates = False
        self.web.fail_acme = True
        self.addresses = ['8.8.8.8']
        with mock.patch('wpi.network.time.time', return_value=1000):
            report = self.network.apply()
        self.assertTrue(all(row['status'] == 'retry_ssl' for row in report['domains']))
        self.assertEqual(len(self.web.issued), 3)
        self.addresses = ['9.9.9.9']
        with mock.patch('wpi.network.time.time', return_value=1100):
            self.network.apply()
        self.assertEqual(len(self.web.issued), 3)
        self.assertTrue(all(value['next_attempt'] == 4600 for value in self.network._state()['domains'].values()))

    def test_removed_domain_does_not_get_issued_or_reintroduced_by_timer(self):
        self.baseline()
        self.site['aliases'] = []
        self.manager.save_site(self.site)
        self.network.tick()
        self.assertNotIn('alias.example.com', self.network._state()['domains'])
        self.assertNotIn('alias.example.com', self.network.status()['pending_domains'])

    def test_existing_certificate_activates_missing_tls_metadata_without_new_issuance(self):
        self.site.update(aliases=[], secondary=[], tls=[])
        self.manager.save_site(self.site)
        report = self.network.apply()
        self.assertEqual(report['status'], 'ready')
        self.assertEqual(self.web.issued, [])
        self.assertIn(self.site['primary'], self.manager.site(self.site['id'])['tls'])

    def test_successful_issuance_then_activation_failure_retries_activation_without_reissuance(self):
        self.site.update(aliases=[], secondary=[], tls=[])
        self.manager.save_site(self.site)
        self.web.certificates = False

        def issue(host, email, root):
            saved = self.network._state()['domains'][host]
            self.assertEqual(saved['status'], 'issuing')
            self.assertEqual(saved['next_attempt'], 4600)
            self.web.issued.append(host)
            self.web.certificates = True

        with mock.patch.object(self.web, 'obtain_certificate', side_effect=issue), \
                mock.patch.object(self.web, 'write_site', side_effect=RuntimeError('activation failed')), \
                mock.patch('wpi.network.time.time', return_value=1000):
            first = self.network.apply()
        self.assertEqual(first['domains'][0]['status'], 'retry_ssl')
        self.assertEqual(self.manager.site(self.site['id'])['tls'], [])
        with mock.patch('wpi.network.time.time', return_value=4601):
            second = self.network.tick()
        self.assertEqual(second['status'], 'ready')
        self.assertEqual(self.web.issued, [self.site['primary']])
        self.assertEqual(self.manager.site(self.site['id'])['tls'], [self.site['primary']])

    def test_metadata_failure_after_tls_activation_preserves_metadata_and_restores_old_vhost(self):
        self.site.update(aliases=[], secondary=[], tls=[])
        self.manager.save_site(self.site)
        before = (self.manager.data / 'sites' / (self.site['id'] + '.json')).read_bytes()
        with mock.patch.object(self.manager, 'save_site', side_effect=OSError('disk full')), \
                mock.patch.object(self.web, 'write_site', wraps=self.web.write_site) as activate:
            report = self.network.apply()
        self.assertEqual(report['domains'][0]['status'], 'retry_ssl')
        self.assertEqual((self.manager.data / 'sites' / (self.site['id'] + '.json')).read_bytes(), before)
        self.assertEqual(activate.call_count, 2)
        self.assertEqual(activate.call_args.args[0]['tls'], [])

    def test_automatic_pending_work_is_bounded_and_oldest_hosts_are_not_starved(self):
        self.site['aliases'] += ['extra1.example.com', 'extra2.example.com']
        self.site['tls'] += ['extra1.example.com', 'extra2.example.com']
        self.manager.save_site(self.site)
        self.public_ok = False
        with mock.patch('wpi.network.time.time', return_value=1000):
            self.network.apply()
        self.network._probe.reset_mock()
        self.public_ok = True
        with mock.patch('wpi.network.time.time', return_value=1301):
            report = self.network.tick()
        self.assertEqual(len(self.network._probe.call_args_list), 3)
        self.assertEqual(len(report['pending_domains']), 2)
        self.network._probe.reset_mock()
        with mock.patch('wpi.network.time.time', return_value=1301):
            report = self.network.tick()
        self.assertEqual(len(self.network._probe.call_args_list), 2)
        self.assertEqual(report['status'], 'ready')

    def test_detection_failure_is_safe_and_timer_reports_it_without_mutation(self):
        self.baseline()
        before = self.network.path.read_bytes()
        with mock.patch.object(self.network, '_assigned_ips', side_effect=ValueError('private data')):
            report = self.network.tick()
        self.assertEqual(report['error'], 'address_detection_unavailable')
        self.assertNotIn('private data', json.dumps(report))
        self.assertEqual(before, self.network.path.read_bytes())

    def test_static_probe_requires_exact_nonce_and_cleans_up_token(self):
        self.network._probe = Network._probe.__get__(self.network)

        def response(request, **kwargs):
            token = request.full_url.rsplit('/', 1)[-1]
            payload = (self.root / '.well-known' / 'acme-challenge' / token).read_bytes()
            result = io.BytesIO(payload)
            result.status = 200
            self.assertEqual(request.get_header('Host'), self.site['primary'])
            return result

        opener = mock.Mock()
        opener.open.side_effect = response
        with mock.patch('wpi.network.urllib.request.build_opener', return_value=opener):
            self.assertTrue(self.network._probe(self.site['primary'], self.root, connect='127.0.0.1'))
        self.assertEqual(list((self.root / '.well-known' / 'acme-challenge').iterdir()), [])
        bad = io.BytesIO(b'not our instance')
        bad.status = 200
        opener.open.side_effect = None
        opener.open.return_value = bad
        with mock.patch('wpi.network.urllib.request.build_opener', return_value=opener):
            self.assertFalse(self.network._probe(self.site['primary'], self.root))
        self.assertIsNone(_NoRedirect().redirect_request(None, None, 301, '', {}, 'http://other.example.com'))

    def test_invalid_state_and_foreign_root_are_rejected(self):
        self.network.path.write_text('{bad')
        with self.assertRaisesRegex(ValueError, 'Format data'):
            self.network.status()
        self.network.path.unlink()
        self.site['root'] = str(self.base / 'foreign')
        self.manager.save_site(self.site)
        with self.assertRaisesRegex(ValueError, 'Root situs'):
            self.network.apply()

    @unittest.skipIf(os.name == 'nt', 'Native symlink creation unavailable to Windows runner.')
    def test_symlink_state_or_probe_directory_is_rejected(self):
        outside = self.base / 'outside'
        outside.write_text('outside')
        self.network.path.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.network.status()
        self.assertEqual(outside.read_text(), 'outside')
        self.network.path.unlink()
        elsewhere = self.base / 'elsewhere'
        elsewhere.mkdir()
        (self.root / '.well-known').symlink_to(elsewhere)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            Network._probe(self.network, self.site['primary'], self.root, connect='127.0.0.1')


if __name__ == '__main__':
    unittest.main()
