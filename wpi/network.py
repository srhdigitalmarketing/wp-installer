"""Adapt WPI-owned services after the provider assigns a new server address.

The provider owns the interface/gateway, and the DNS provider owns DNS. This
module never edits network interfaces, routing, firewall, SSH, or WordPress URLs.
"""
from __future__ import annotations

import copy
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import time
import urllib.error
import urllib.request

from . import core
from .web import HEADER, WebStack


SERVICE_HEADER = '# Managed by WPI network.\n'
MAX_STATE = 2 * 1024 * 1024


def _safe(path):
    path = Path(path)
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError('Menolak symlink pada data jaringan WPI.')
    return path


def _public(value):
    if not isinstance(value, str) or value != value.strip() or '%' in value:
        raise ValueError('Masukkan alamat IPv4/IPv6 publik tanpa port atau prefix.')
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ValueError('Masukkan alamat IPv4/IPv6 publik yang valid.') from None
    if not address.is_global or address.is_multicast:
        raise ValueError('IP baru harus alamat publik; loopback/private/reserved tidak diterima.')
    return str(address)


def _sort(values):
    return sorted(set(values), key=lambda value: (ipaddress.ip_address(value).version,
                                                int(ipaddress.ip_address(value))))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


class Network:
    def __init__(self, manager):
        self.manager = manager
        self.path = manager.data / 'network.json'
        self.units = Path('/etc/systemd/system')

    def _state(self):
        path = _safe(self.path)
        if not path.exists():
            return {}
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATE:
            raise ValueError('Data jaringan WPI tidak valid.')
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) or value.get('schema') != 1:
                raise ValueError
            if type(value.get('enabled')) is not bool:
                raise ValueError
            for key in ('current_ips', 'previous_ips', 'assigned_ips', 'nat_ips'):
                if not isinstance(value.get(key, []), list):
                    raise ValueError
                for address in value.get(key, []):
                    _public(address)
            if not isinstance(value.get('domains', {}), dict):
                raise ValueError
            for host, item in value.get('domains', {}).items():
                if core.domain(host) != host or not isinstance(item, dict):
                    raise ValueError
                if item.get('kind') not in ('wordpress', 'phpmyadmin') or item.get('status') not in (
                        'unchecked', 'waiting_dns', 'issuing', 'retry_ssl', 'ready'):
                    raise ValueError
                if type(item.get('next_attempt')) not in (int, float) or item['next_attempt'] < 0:
                    raise ValueError
                if not isinstance(item.get('dns_ips'), list):
                    raise ValueError
                for address in item['dns_ips']:
                    _public(address)
            return value
        except (ValueError, TypeError):
            raise ValueError('Format data jaringan WPI tidak valid.') from None

    def _save(self, state):
        _safe(self.manager.data).mkdir(parents=True, exist_ok=True, mode=0o700)
        _safe(self.path)
        WebStack._atomic_file(self.path, (json.dumps(state, indent=2) + '\n').encode(), 0o600)

    def _assigned_ips(self):
        try:
            result = self.manager.runner(['ip', '-j', 'address', 'show'], check=False, timeout=15)
            if result.returncode:
                raise ValueError
            rows = json.loads(result.stdout)
            if not isinstance(rows, list):
                raise ValueError
            values = []
            for interface in rows:
                for address in interface.get('addr_info', []):
                    if address.get('scope') != 'global' or address.get('preferred_life_time') == 0:
                        continue
                    if set(address.get('flags', [])) & {'tentative', 'dadfailed', 'deprecated'}:
                        continue
                    if any(address.get(flag) is True for flag in ('tentative', 'dadfailed', 'deprecated')):
                        continue
                    try:
                        values.append(_public(address.get('local')))
                    except ValueError:
                        continue
            return _sort(values)
        except (ValueError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
            raise ValueError('IP interface belum dapat dideteksi. Periksa jaringan VPS; pengaturan tidak diubah.') from None

    def _dns(self, host):
        try:
            answers = socket.getaddrinfo(core.domain(host), 80, type=socket.SOCK_STREAM)
            return _sort(_public(row[4][0]) for row in answers)
        except (ValueError, OSError):
            return []

    def _sites(self):
        _safe(self.manager.data / 'sites')
        for item in (self.manager.data / 'sites').glob('*.json'):
            _safe(item)
        sites = []
        for site in self.manager.sites():
            if site.get('status') != 'active':
                continue
            if not re.fullmatch(r'[a-f0-9]{12}', str(site.get('id', ''))):
                raise ValueError('Identitas situs jaringan tidak valid.')
            root = _safe(site['root'])
            if root != Path(core.WWW) / site['id'] / 'public' or not root.is_dir():
                raise ValueError('Root situs jaringan bukan direktori WPI yang valid.')
            core.email_address(site['email'])
            for host in core.site_hosts(site):
                core.domain(host)
            sites.append(site)
        return sites

    def _records(self, sites=None):
        records = {}
        for site in self._sites() if sites is None else sites:
            for host in core.site_hosts(site):
                records[host] = {'host': host, 'site_id': site['id'], 'root': site['root'],
                                 'email': site['email'], 'kind': 'wordpress'}
        pma = self.manager.config.get('phpmyadmin')
        if pma:
            host = core.domain(pma['domain'])
            records[host] = {'host': host, 'kind': 'phpmyadmin',
                             'root': str(core.WWW / 'pma-acme'),
                             'email': core.email_address(pma['email'])}
        return records

    def _probe(self, host, root, connect=None):
        """Require our unpredictable static token, with no proxy or redirects."""
        host = core.domain(host)
        if connect is None and not self._dns(host):
            return False
        root = _safe(root)
        if not root.is_dir():
            return False
        directory = _safe(root / '.well-known' / 'acme-challenge')
        directory.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.chmod(directory.parent, 0o755)
        os.chmod(directory, 0o755)
        token = 'wpi-network-' + secrets.token_hex(16)
        payload = secrets.token_hex(32).encode()
        path = directory / token
        with path.open('xb') as output:
            os.chmod(path, 0o644)
            output.write(payload)
        target = connect or host
        if ':' in target:
            target = '[' + target + ']'
        request = urllib.request.Request(f'http://{target}/.well-known/acme-challenge/{token}',
                                         headers={'Host': host, 'Cache-Control': 'no-cache',
                                                  'User-Agent': 'WPI-network/1'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(request, timeout=5) as response:
                return response.status == 200 and response.read(1024) == payload
        except (urllib.error.URLError, OSError, ValueError):
            return False
        finally:
            path.unlink(missing_ok=True)

    def _report(self, state, records=None, **extra):
        records = self._records() if records is None else records
        domains = [{'host': host, 'status': state.get('domains', {}).get(host, {}).get('status', 'unchecked'),
                    'dns_ips': state.get('domains', {}).get(host, {}).get('dns_ips', [])}
                   for host in records]
        pending = [row['host'] for row in domains if row['status'] != 'ready']
        status = ('disabled' if not state.get('enabled') else
                  'needs_ip' if not state.get('current_ips') else
                  'pending' if pending else 'ready')
        return {'enabled': state.get('enabled', False), 'status': status,
                'current_ips': state.get('current_ips', []),
                'previous_ips': state.get('previous_ips', []),
                'pending_domains': pending, 'domains': domains, **extra}

    def status(self):
        return self._report(self._state())

    def enable(self):
        if not self.manager.config or not self.manager.config.get('setup_complete', True):
            return {'enabled': False, 'status': 'waiting_setup', 'changed': False}
        state = self._state()
        _safe(self.units).mkdir(parents=True, exist_ok=True)
        files = {
            'wpi-network.service': SERVICE_HEADER + '[Unit]\nDescription=WPI server IP adaptation\n'
                'After=network-online.target\nWants=network-online.target\n[Service]\n'
                'Type=oneshot\nUMask=0077\nExecStart=/usr/local/bin/wpi network-tick\n',
            'wpi-network.timer': SERVICE_HEADER + '[Unit]\nDescription=Check WPI server IP changes\n'
                '[Timer]\nOnBootSec=90s\nOnUnitActiveSec=5min\nRandomizedDelaySec=15\n'
                'Persistent=true\n[Install]\nWantedBy=timers.target\n',
        }
        for name, content in files.items():
            path = _safe(self.units / name)
            if path.exists() and not path.read_text().startswith(SERVICE_HEADER):
                raise ValueError('Unit jaringan sudah ada dan bukan milik WPI.')
        for name, content in files.items():
            path = self.units / name
            WebStack._atomic_file(path, content.encode(), 0o644)
        if not state:
            try:
                assigned = self._assigned_ips()
            except ValueError:
                assigned = []
            state = {'schema': 1, 'enabled': True, 'current_ips': assigned,
                     'assigned_ips': assigned, 'nat_ips': [], 'previous_ips': [], 'domains': {}}
            self._save(state)
        elif not state.get('enabled'):
            state['enabled'] = True
            self._save(state)
        self.manager.runner(['systemctl', 'daemon-reload'])
        self.manager.runner(['systemctl', 'enable', '--now', 'wpi-network.timer'])
        return self._report(state, changed=False)

    @staticmethod
    def _reconcile(state, records, reset=False):
        previous = state.get('domains', {})
        state['domains'] = {}
        for host, record in records.items():
            old = previous.get(host, {})
            same = old.get('kind') == record['kind'] and old.get('site_id') == record.get('site_id')
            state['domains'][host] = copy.deepcopy(old) if same and not reset else {
                'kind': record['kind'], 'site_id': record.get('site_id'),
                'status': 'unchecked', 'next_attempt': old.get('next_attempt', 0)
                if same and old.get('status') in ('issuing', 'retry_ssl') else 0, 'dns_ips': []}

    def _backup(self, state, web, changes):
        base = _safe(self.manager.data / 'network-backups')
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(base, 0o700)
        folder = base / (dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + secrets.token_hex(8))
        folder.mkdir(mode=0o700)
        WebStack._atomic_file(folder / 'network.json', (json.dumps(state) + '\n').encode(), 0o600)
        for name in changes:
            target = _safe(web.available / name)
            if target.exists():
                content = target.read_bytes()
                if not content.startswith(HEADER.encode()):
                    raise ValueError('Konfigurasi jaringan bukan milik WPI.')
                WebStack._atomic_file(folder / name, content, 0o600)
        return folder

    def _process_domains(self, state, records, limit=None):
        now = int(time.time())
        processed = 0
        for host in sorted(state['domains'], key=lambda name: state['domains'][name].get('next_attempt', 0)):
            # Re-read current ownership before every effect, including ACME.
            current_records = self._records()
            record = current_records.get(host)
            pending = state['domains'][host]
            if record != records.get(host):
                state['domains'].pop(host, None)
                self._save(state)
                continue
            if pending.get('status') == 'ready' or now < pending.get('next_attempt', 0):
                continue
            if limit is not None and processed >= limit:
                break
            processed += 1
            pending['dns_ips'] = self._dns(host)
            if not self._probe(host, record['root']):
                pending.update(status='waiting_dns', next_attempt=now + 300)
                self._save(state)
                continue
            web = self.manager.web
            activation_pending = pending.get('status') in ('issuing', 'retry_ssl')
            issued = False
            try:
                if not web.certificate_ready(host):
                    pending.update(status='issuing', next_attempt=now + 3600)
                    self._save(state)
                    web.obtain_certificate(host, record['email'], record['root'])
                    issued = True
                # Recheck ownership after issuance and before activating even
                # a pre-existing certificate from an interrupted prior attempt.
                if self._records().get(host) != record:
                    state['domains'].pop(host, None)
                    self._save(state)
                    continue
                if record['kind'] == 'wordpress':
                    site = self.manager.site(record['site_id'])
                    if host not in site.get('tls', []) or issued or activation_pending:
                        old_site = copy.deepcopy(site)
                        metadata = self.manager.data / 'sites' / (site['id'] + '.json')
                        original = _safe(metadata).read_bytes()
                        site.setdefault('tls', [])
                        if host not in site['tls']:
                            site['tls'].append(host)
                        activated = False
                        try:
                            web.write_site(site)
                            activated = True
                            self.manager.save_site(site)
                        except BaseException:
                            WebStack._atomic_file(_safe(metadata), original, 0o600)
                            if activated:
                                try:
                                    web.write_site(old_site)
                                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                                    pass
                            raise
                elif issued or activation_pending:
                    web.install_phpmyadmin(host, '/usr/share/phpmyadmin', '/etc/wpi/pma.htpasswd')
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                pending.update(status='retry_ssl', next_attempt=now + 3600)
                self._save(state)
                continue
            pending.update(status='ready', next_attempt=0)
            self._save(state)

    def _configuration_changed(self, web, changes):
        for name, content in changes.items():
            target = _safe(web.available / name)
            if not target.exists() or target.read_bytes() != content.encode():
                return True
            link = web.enabled / name
            if not link.is_symlink() or not web._link_targets(link, target, os.readlink(link)):
                return True
        return False

    def apply(self, address=None, _domain_limit=None):
        if not self.manager.config or not self.manager.config.get('setup_complete', True):
            raise ValueError('Selesaikan setup WPI sebelum menyesuaikan IP server.')
        requested = _public(address) if address is not None else None
        assigned = self._assigned_ips()
        previous = self._state()
        sites = self._sites()
        records = self._records(sites)
        nat = previous.get('nat_ips', [])
        if requested and requested not in assigned:
            if not any(self._probe(host, record['root'], connect=requested) for host, record in records.items()):
                raise ValueError('IP baru belum terbukti menuju VPS ini. Terapkan IP dari provider VPS dahulu; '
                                 'untuk NAT pastikan HTTP port 80 mencapai server ini.')
            nat = [requested]
        elif requested:
            nat = []
        addresses = _sort([*assigned, *nat])
        state = copy.deepcopy(previous) if previous else {'schema': 1, 'domains': {}, 'previous_ips': []}
        address_changed = addresses != previous.get('current_ips', [])
        state.update(enabled=True, assigned_ips=assigned, nat_ips=nat, current_ips=addresses)
        if address_changed:
            state['previous_ips'] = previous.get('current_ips', [])
        self._reconcile(state, records, reset=address_changed)
        if not addresses:
            if state != previous:
                self._save(state)
            return self._report(state, records, changed=state != previous)
        web = self.manager.web
        pma = self.manager.config.get('phpmyadmin')
        changes = web.body_limit_contents(sites, pma)
        config_changed = self._configuration_changed(web, changes)
        backup = None
        if address_changed or config_changed:
            backup = self._backup(previous, web, changes)
            original = self.path.read_bytes() if self.path.exists() else None

            def verify():
                for host, record in records.items():
                    for attempt in range(10):
                        if self._probe(host, record['root'], connect='127.0.0.1'):
                            break
                        if attempt < 9:
                            time.sleep(0.2)
                    else:
                        raise RuntimeError('Pemeriksaan HTTP lokal gagal; konfigurasi jaringan dikembalikan.')
                self._save(state)

            try:
                web.write_managed_sites(sites, pma, verify=verify)
            except BaseException:
                if original is None:
                    self.path.unlink(missing_ok=True)
                else:
                    WebStack._atomic_file(_safe(self.path), original, 0o600)
                raise
        elif state != previous:
            self._save(state)
        before_domains = copy.deepcopy(state['domains'])
        self._process_domains(state, records, limit=_domain_limit)
        changed = address_changed or config_changed or state != previous or state['domains'] != before_domains
        return self._report(state, self._records(), changed=changed, backup=str(backup) if backup else None)

    def tick(self):
        state = self._state()
        if not state.get('enabled'):
            return self._report(state, changed=False)
        try:
            assigned = self._assigned_ips()
        except ValueError:
            return self._report(state, changed=False, error='address_detection_unavailable')
        if assigned != state.get('assigned_ips', []):
            return self.apply(_domain_limit=3)
        previous = copy.deepcopy(state)
        records = self._records()
        self._reconcile(state, records)
        if state != previous:
            self._save(state)
        if state.get('current_ips'):
            self._process_domains(state, records, limit=3)
        return self._report(state, self._records(), changed=state != previous)
