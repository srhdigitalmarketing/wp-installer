"""Interactive terminal panel and scriptable command entry points."""
import argparse
import contextlib
import getpass
import json
import os
from pathlib import Path
import sys

from . import __version__
from .core import Manager, DATA
from .locking import operation_lock_status, lock_busy_message
from .migrate import Migration
from .migrate_target import TargetMigration


def ask(label, default=None):
    suffix = f' [{default}]' if default is not None else ''
    answer = input(label + suffix + ': ').strip()
    if not answer and default is not None:
        return default
    if not answer:
        raise ValueError(label + ' wajib diisi.')
    return answer


def password_prompt():
    password = getpass.getpass('Password (Enter = otomatis): ')
    if not password:
        return None
    if password != getpass.getpass('Ulangi password: '):
        raise ValueError('Password tidak cocok.')
    return password


def show_sites(manager):
    sites = manager.sites()
    if not sites:
        print('Belum ada situs.')
    for site in sites:
        print(f'{site["id"]}  {site["primary"]}  [{site["status"]}]')
        if site.get('aliases'):
            print('              Alias: ' + ', '.join(site['aliases']))
        if site.get('secondary'):
            print('              Redirect -> Primary (301): ' + ', '.join(site['secondary']))
    return sites


def select_site(manager):
    sites = show_sites(manager)
    if not sites:
        raise ValueError('Install WordPress terlebih dahulu.')
    default = sites[0]['primary'] if len(sites) == 1 else None
    return manager.site(ask('ID/domain situs', default))['id']


def _configuration_selection(manager):
    """Collect setup choices before acquiring the write-operation lock."""
    if manager.config and manager.config.get('setup_complete', True):
        return
    if manager.config:
        cfg = manager.config
        print('Melanjutkan setup server yang sebelumnya terhenti...')
        return cfg['stack'], cfg['database']
    print('Setup awal VPS bersih (berlaku untuk seluruh situs).')
    stack = ask('Web server: 1=Nginx, 2=Apache', '1')
    database = ask('Database: 1=MariaDB, 2=MySQL', '1')
    if stack not in ('1', '2') or database not in ('1', '2'):
        raise ValueError('Pilihan harus 1 atau 2.')
    return ('nginx' if stack == '1' else 'apache',
            'mariadb' if database == '1' else 'mysql')


def configure(manager):
    selection = _configuration_selection(manager)
    if selection:
        run_operation(manager.setup, *selection)


def install_interactive(manager, host=None, email=None):
    host = host or ask('Domain primary')
    email = email or ask('Email admin / Let\'s Encrypt')
    title = ask('Judul situs', 'WordPress')
    admin = ask('Username admin', 'wpadmin')
    password = password_prompt()
    selection = _configuration_selection(manager)

    def install():
        # Keep setup and installation serialized as one composite action.
        # Manager reads current configuration/sites from disk under this lock.
        if selection:
            manager.setup(*selection)
        return manager.install(host, email, title, admin, password)

    site, password = run_operation(install)
    print(f'\nWordPress siap: https://{site["primary"]}/wp-admin/')
    print(f'Username: {admin}\nPassword: {password}')
    print(f'Kredensial root-only: {manager.data}/credentials/{site["id"]}.json')


def pma_interactive(manager, host=None, email=None):
    host = host or ask('Domain khusus phpMyAdmin (contoh db.example.com)')
    email = email or ask('Email Let\'s Encrypt')
    user = ask('Username Basic Auth', 'panel')
    pma, password = run_operation(manager.install_pma, host, email, user, password_prompt())
    print(f'phpMyAdmin: https://{pma["domain"]}/\nBasic Auth: {user}\nPassword: {password}')
    print('Setelah Basic Auth, login menggunakan user database situs (bukan akun root).')


def confirm(text, token):
    if input(f'{text}\nKetik {token} untuk lanjut: ').strip() != token:
        raise ValueError('Operasi dibatalkan.')


def add_domain_interactive(manager):
    identifier = select_site(manager)
    host = ask('Domain baru')
    kind = ask('Jenis domain: 1=Alias, 2=Redirect ke primary (301)', '1')
    www = ask('Tambahkan www juga? 1=Ya, 2=Tidak', '2')
    if kind not in ('1', '2') or www not in ('1', '2'):
        raise ValueError('Pilihan harus 1 atau 2.')
    role = 'alias' if kind == '1' else 'redirect'
    site = run_operation(manager.add_domain, identifier, host, kind=role, www=www == '1')
    if role == 'alias':
        print(f'Alias terpasang: {host}; menggunakan situs {site["primary"]}.')
    else:
        print('Redirect terpasang -> https://' + site['primary'] + ' (301).')


def set_primary_interactive(manager):
    identifier = select_site(manager)
    aliases = manager.site(identifier).get('aliases', [])
    if not aliases:
        raise ValueError('Tambahkan domain sebagai Alias melalui Add domain terlebih dahulu.')
    print('Alias yang dapat dijadikan primary: ' + ', '.join(aliases))
    host = ask('Domain yang dijadikan primary', aliases[0] if len(aliases) == 1 else None)
    confirm('URL WordPress akan diganti dan backup dibuat. Primary lama menjadi Alias.', host)
    site, backup = run_operation(manager.set_primary, identifier, host)
    print(f'Primary: {site["primary"]}\nBackup: {backup}')


def migrate_interactive(manager, host=None, username=None, port=22):
    sites = show_sites(manager)
    if not sites:
        raise ValueError('Install WordPress terlebih dahulu sebelum migrasi.')
    host = host or ask('IP server baru')
    username = username or ask('Username SSH server baru', 'root')
    password = getpass.getpass('Password SSH server baru (tidak disimpan): ')
    if not password:
        raise ValueError('Password SSH wajib diisi di terminal.')
    confirm(f'Migrasi {len(sites)} situs ke {host}. Snapshot dibuat saat WordPress dalam maintenance. '
            'Server sumber dipertahankan; perubahan setelah snapshot tidak disinkronkan.', 'MIGRASI')
    report = run_operation(Migration(manager).migrate, host, username, password, port=port)
    print(f'\nServer tujuan siap: {report["host"]}\nBackup sumber: {report["backup"]}')
    print('Arahkan DNS A/AAAA domain berikut ke server baru: ' + ', '.join(report['domains']))
    print('Auto-SSL berjalan di server baru dan menerbitkan sertifikat setelah domain mencapainya.')
    print('Periksa di server baru: sudo wpi migration-status')


def show_repair(report):
    labels = {'healthy': 'Sehat', 'resolved': 'Perbaikan berhasil',
              'unresolved': 'Belum terselesaikan'}
    print(f"{report['primary']}: {labels.get(report['status'], report['status'])}")
    for name, value in report.get('checks', {}).items():
        if isinstance(value, dict):
            print(f"  {name}: HTTP {value['status']} ({value['scheme']}); "
                  + ('OK' if value['ok'] else 'gagal'))
        else:
            print(f"  {name}: " + ('OK' if value else 'gagal'))
    for action in report.get('actions', []):
        print('  Tindakan: ' + json.dumps(action, ensure_ascii=False))
    if report.get('preserved_config'):
        print('Config sebelum repair: ' + str(report['preserved_config']))
    if report.get('session_reset'):
        print('Konfigurasi dibuat ulang; silakan login ulang ke WordPress.')
    if report.get('status') == 'unresolved':
        print('Diagnosis belum menemukan perbaikan yang berhasil. Periksa error log PHP/web '
              'dan kompatibilitas plugin/theme. Database dan konten tidak di-restore.')
    if report.get('errors'):
        print('Hasil pemeriksaan: ' + ', '.join(report['errors']))


def show_php_settings(report):
    effective = report['effective']
    manual = report['manual']
    print('Pengaturan PHP berlaku untuk seluruh situs WPI dan phpMyAdmin (pool bersama).')
    print(f"Memory: {effective['memory_mib']}M; "
          f"upload: {effective['upload_mib']}M; POST: {effective['post_mib']}M; "
          f"web: {report.get('web_body_mib', effective['post_mib'])}M.")
    print('Memory: ' + ('manual' if 'memory_limit_mb' in manual else 'otomatis')
          + '; upload: ' + ('manual' if 'upload_max_filesize_mb' in manual else 'otomatis'))
    print(f"Kapasitas worker menurut resource: {report['capacity']}; "
          'jumlah proses aktif tetap mengikuti traffic dan resource.')
    if report.get('backup'):
        print('Backup pengaturan: ' + str(report['backup']))


def php_settings_interactive(manager):
    report = manager.php_settings_status()
    show_php_settings(report)
    mode = ask('1=Ubah limit, 2=Kembali otomatis', '1')
    if mode == '2':
        result = run_operation(manager.set_php_settings, reset=True)
    elif mode == '1':
        print('Masukkan MB, contoh 500 atau 500M; auto = mengikuti resource server.')
        manual = report['manual']
        memory = ask('PHP memory limit', str(manual.get('memory_limit_mb', 'auto')))
        upload = ask('Maksimum upload file', str(manual.get('upload_max_filesize_mb', 'auto')))
        result = run_operation(manager.set_php_settings, memory_limit=memory,
                               upload_max_filesize=upload)
    else:
        raise ValueError('Pilihan harus 1 atau 2.')
    show_php_settings(result)


def redis_interactive(manager):
    print(json.dumps(manager.redis_status(), ensure_ascii=False, indent=2, sort_keys=True))
    mode = ask('Redis: 1=Aktifkan situs, 2=Kosongkan cache situs, 3=Nonaktifkan situs, 0=Kembali', '0')
    if mode == '0':
        return
    actions = {'1': manager.enable_redis, '2': manager.redis_flush, '3': manager.redis_disable}
    if mode not in actions:
        raise ValueError('Pilihan harus 0, 1, 2, atau 3.')
    identifier = select_site(manager)
    report = run_operation(actions[mode], identifier)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


def show_file_editor(report):
    state = lambda enabled: 'Aktif' if enabled else 'Nonaktif'
    print(f"{report['primary']}: Editor menurut konfigurasi: {state(report['enabled'])}.")
    managed = report['managed_enabled']
    print('Pengaturan WPI: ' + ('Belum ditetapkan' if managed is None else state(managed)) + '.')
    if report['blocked_by_file_mods']:
        print('DISALLOW_FILE_MODS aktif; editor diblokir oleh konfigurasi WordPress.')
        print('DISALLOW_FILE_EDIT: ' + ('mengizinkan editor' if report['configured_enabled']
                                        else 'memblokir editor') + '.')
    if 'changed' in report:
        print('Pengaturan editor disimpan.' if report['changed'] else 'Pengaturan sudah sesuai.')
    if report.get('backup'):
        print('Backup wp-config.php: ' + str(report['backup']))


def file_editor_interactive(manager):
    identifier = select_site(manager)
    show_file_editor(manager.file_editor_status(identifier))
    mode = ask('Editor file plugin / theme: 1=Aktifkan, 2=Nonaktifkan, 0=Kembali', '0')
    if mode == '0':
        return
    if mode not in ('1', '2'):
        raise ValueError('Pilihan harus 0, 1, atau 2.')
    show_file_editor(run_operation(manager.set_file_editor, identifier, enabled=mode == '1'))


def show_network(report):
    labels = {'ready': 'Siap', 'waiting_dns': 'Menunggu DNS domain',
              'retry': 'Akan dicoba kembali otomatis', 'needs_ip': 'IP baru belum terdeteksi',
              'disabled': 'Belum diaktifkan', 'waiting_setup': 'Menunggu setup WPI',
              'pending': 'Menunggu kesiapan domain / SSL', 'unchecked': 'Menunggu pemeriksaan',
              'issuing': 'Penerbitan SSL berlangsung', 'retry_ssl': 'SSL akan dicoba kembali otomatis'}
    print('Jaringan VPS: ' + labels.get(report.get('status'), 'Perlu diperiksa') + '.')
    print('IP saat ini: ' + (', '.join(report.get('current_ips', [])) or 'Belum terdeteksi') + '.')
    if report.get('previous_ips'):
        print('IP sebelumnya: ' + ', '.join(report['previous_ips']) + '.')
    print('Sinkronisasi otomatis: ' + ('Aktif' if report.get('enabled') else 'Nonaktif') + '.')
    for domain in report.get('domains', []):
        print('  ' + domain['host'] + ': ' + labels.get(domain.get('status'), 'Perlu diperiksa') + '.')
    if report.get('pending_domains'):
        print('Domain belum siap: ' + ', '.join(report['pending_domains']) + '.')
    if report.get('changed'):
        print('Konfigurasi WPI disinkronkan.')
    if report.get('backup'):
        print('Backup konfigurasi: ' + str(report['backup']))


def ip_change_interactive(manager):
    print('Gunakan setelah IP baru diterapkan oleh penyedia VPS pada server yang sama.')
    print('DNS A/AAAA domain perlu diarahkan ke IP baru pada provider DNS Anda.')
    address = ask('IP baru (auto = deteksi otomatis)', 'auto')
    show_network(run_operation(manager.change_server_ip,
                               None if address.lower() == 'auto' else address))


def menu(manager):
    choices = [
        ('1', 'Install WordPress otomatis'), ('2', 'Daftar situs & domain'),
        ('3', 'Add domain'), ('4', 'Set as Primary'),
        ('5', 'Delete domain'), ('6', 'Install phpMyAdmin'),
        ('7', 'Delete panel phpMyAdmin'), ('8', 'Backup situs + database'),
        ('9', 'Restore backup'), ('10', 'SSL / perbaiki instalasi SSL'),
        ('11', 'Update WordPress core'), ('12', 'Status & diagnosis'),
        ('13', 'Lihat kredensial situs'), ('14', 'Lanjutkan instalasi gagal'),
        ('15', 'Migrasi otomatis ke server baru'),
        ('16', 'Auto repair situs / error 500'), ('17', 'PHP memory limit & upload size'),
        ('18', 'Optimalkan Redis & PHP'), ('19', 'Status / kelola cache Redis'),
        ('20', 'Editor file plugin / theme'),
        ('21', 'Ganti IP VPS / sinkronisasi jaringan'),
        ('0', 'Keluar'),
    ]
    while True:
        print('\n' + '=' * 78)
        print(f' WPI — WordPress Installer  v{__version__}'.center(78))
        cfg = manager.config
        print((' Ubuntu CLI | ' + (f'{cfg["stack"]} / {cfg["database"]} / PHP {cfg["php_version"]}'
                                  if cfg else 'Setup otomatis pada instalasi pertama')).center(78))
        print('=' * 78)
        for i in range(0, len(choices), 2):
            left = f'({choices[i][0]}) {choices[i][1]}'
            right = f'({choices[i+1][0]}) {choices[i+1][1]}' if i + 1 < len(choices) else ''
            print(left.ljust(max(40, len(left) + 2)) + right)
        print('=' * 78)
        choice = input('Masukkan nomor: ').strip()
        try:
            if choice == '0':
                return
            elif choice == '1':
                install_interactive(manager)
            elif choice == '2':
                show_sites(manager)
            elif choice == '3':
                add_domain_interactive(manager)
            elif choice == '4':
                set_primary_interactive(manager)
            elif choice == '5':
                identifier = select_site(manager)
                host = ask('Domain yang dihapus')
                confirm('Lepas domain dari vhost dan SSL situs.', host)
                run_operation(manager.remove_domain, identifier, host)
                print('Domain dilepas; situs dan database tetap tersedia.')
            elif choice == '6':
                pma_interactive(manager)
            elif choice == '7':
                confirm('Hapus akses browser phpMyAdmin. Database situs tetap tersedia.', 'HAPUS PANEL')
                run_operation(manager.remove_pma)
                print('Panel phpMyAdmin dilepas; database tetap tersedia.')
            elif choice == '8':
                print('Backup lengkap: ' + str(run_operation(manager.backup, select_site(manager))))
            elif choice == '9':
                identifier = select_site(manager)
                folder = ask('Path folder backup lengkap')
                confirm('Restore akan mengganti file dan database situs. Backup kondisi sekarang dibuat.', 'RESTORE')
                _, safety = run_operation(manager.restore, identifier, folder)
                print('Restore selesai. Backup sebelum restore: ' + str(safety))
            elif choice == '10':
                run_operation(manager.retry_install_ssl, select_site(manager))
                print('SSL aktif. Renewal timer Certbot sudah dikonfigurasi.')
            elif choice == '11':
                print('Update selesai. Backup: ' + str(run_operation(manager.update_wordpress, select_site(manager))))
            elif choice == '12':
                print('\n'.join(manager.doctor()))
            elif choice == '13':
                identifier = select_site(manager)
                path = manager.data / 'credentials' / (identifier + '.json')
                print(path.read_text(encoding='utf-8'))
            elif choice == '14':
                site, password = run_operation(manager.resume_install, select_site(manager))
                print(f'https://{site["primary"]}/wp-admin/\nUsername: {site["admin"]}\nPassword: {password}')
            elif choice == '15':
                migrate_interactive(manager)
            elif choice == '16':
                show_repair(run_operation(manager.repair_site, select_site(manager)))
            elif choice == '17':
                php_settings_interactive(manager)
            elif choice == '18':
                print(json.dumps(run_operation(manager.optimize), ensure_ascii=False, indent=2, sort_keys=True))
            elif choice == '19':
                redis_interactive(manager)
            elif choice == '20':
                file_editor_interactive(manager)
            elif choice == '21':
                ip_change_interactive(manager)
            else:
                print('Pilihan tidak dikenal.')
        except (ValueError, RuntimeError, OSError) as error:
            print('Gagal: ' + str(error))
        input('\nTekan Enter untuk kembali ke panel...')


@contextlib.contextmanager
def operation_lock():
    # Serialize changes, while idle menus and read-only commands remain usable.
    import fcntl
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (DATA / 'operation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A real holder exists. Match the descriptor's device/inode against
            # kernel records; a leftover file or its contents prove nothing.
            report = operation_lock_status(DATA, lock_stat=os.fstat(lock.fileno()))
            raise ValueError(lock_busy_message(report)) from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def run_operation(action, *args, **kwargs):
    """Lock only the actual mutation, after prompts and confirmations finish."""
    with operation_lock():
        return action(*args, **kwargs)


def parser():
    result = argparse.ArgumentParser(description='WPI: panel WordPress otomatis untuk Ubuntu.')
    result.add_argument('--version', action='version', version=__version__)
    commands = result.add_subparsers(dest='command')
    commands.add_parser('menu')
    commands.add_parser('list')
    commands.add_parser('status')
    commands.add_parser('lock-status', help='Lihat PID pemegang kunci operasi tanpa mengubah server.')
    commands.add_parser('autotune-enable', help='Aktivasi otomatis saat upgrade instalasi WPI.')
    commands.add_parser('autotune-tick', help='Perintah internal timer PHP-FPM.')
    commands.add_parser('autotune-status', help='Lihat kapasitas dan keputusan PHP-FPM otomatis.')
    commands.add_parser('optimize', help='Aktifkan Redis dan optimalkan PHP sesuai resource server.')
    commands.add_parser('redis-status', help='Status cache Redis per situs tanpa mengubah server.')
    commands.add_parser('performance-tick', help='Perintah internal timer resource Redis.')
    commands.add_parser('ip-status', help='Lihat IP VPS dan status sinkronisasi jaringan tanpa perubahan.')
    commands.add_parser('network-tick', help='Perintah internal sinkronisasi IP dan SSL otomatis.')
    commands.add_parser('network-enable', help='Aktivasi sinkronisasi jaringan otomatis saat upgrade WPI.')
    ip_change = commands.add_parser('ip-change', help='Sinkronisasi WPI setelah IP VPS yang sama diganti provider.')
    ip_change.add_argument('address', nargs='?', help='IPv4/IPv6 publik baru; kosong untuk deteksi otomatis.')
    redis_enable = commands.add_parser('redis-enable', help='Aktifkan cache Redis untuk situs.')
    redis_enable.add_argument('site', nargs='?', help='ID/domain; kosong untuk seluruh situs aktif.')
    for name in ('redis-flush', 'redis-disable'):
        command = commands.add_parser(name)
        command.add_argument('site')
    repair = commands.add_parser('repair', help='Diagnosis dan repair situs yang dipilih.')
    repair.add_argument('site')
    repair.add_argument('--check', action='store_true', help='Diagnosis saja, tanpa mengubah server.')
    editor = commands.add_parser('file-editor', help='Lihat atau ubah editor file plugin/theme per situs.')
    editor.add_argument('site', help='ID/domain situs.')
    editor_mode = editor.add_mutually_exclusive_group()
    editor_mode.add_argument('--enable', action='store_true', help='Aktifkan editor file plugin/theme.')
    editor_mode.add_argument('--disable', action='store_true', help='Nonaktifkan editor file plugin/theme.')
    settings = commands.add_parser('php-settings', help='Lihat atau ubah memory/upload seluruh situs.')
    settings.add_argument('--memory-limit', help='MB, 500M, 1G, atau auto.')
    settings.add_argument('--upload-max-filesize', help='MB, 128M, 1G, atau auto.')
    settings.add_argument('--reset', action='store_true', help='Kembalikan kedua limit ke otomatis.')
    migration = commands.add_parser('migrate', help='Migrasikan semua situs ke Ubuntu baru lewat SSH.')
    migration.add_argument('--host', help='IP server tujuan.')
    migration.add_argument('--user', dest='username', help='Username SSH tujuan.')
    migration.add_argument('--port', type=int, default=22, help='Port SSH (default 22).')
    commands.add_parser('migration-status', help='Lihat migrasi dan penerbitan SSL otomatis.')
    commands.add_parser('migration-ssl-tick', help='Perintah internal auto-SSL server tujuan.')
    migration_import = commands.add_parser('migration-import', help='Perintah internal impor snapshot SSH.')
    migration_import.add_argument('bundle')
    migration_import.add_argument('--sha256', required=True)
    migration_import.add_argument('--migration-id', required=True)
    setup = commands.add_parser('setup')
    setup.add_argument('--stack', choices=['nginx', 'apache'], default='nginx')
    setup.add_argument('--database', choices=['mariadb', 'mysql'], default='mariadb')
    for name in ('install', 'pma-install'):
        command = commands.add_parser(name)
        command.add_argument('domain', nargs='?')
        command.add_argument('--email')
    for name in ('add-domain', 'set-primary', 'change-domain', 'delete-domain'):
        command = commands.add_parser(name)
        command.add_argument('site')
        command.add_argument('domain')
        if name == 'add-domain':
            command.add_argument('--type', dest='kind', choices=['alias', 'redirect'], default='alias')
            command.add_argument('--www', action='store_true', help='Tambahkan hostname www juga.')
        elif name == 'set-primary':
            command.add_argument('--old-domain', choices=['alias', 'redirect', 'remove'], default='alias')
    for name in ('backup', 'ssl', 'retry-install', 'update'):
        command = commands.add_parser(name)
        command.add_argument('site')
    restore = commands.add_parser('restore')
    restore.add_argument('site')
    restore.add_argument('backup')
    commands.add_parser('pma-delete')
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    if sys.platform != 'linux' or os.geteuid() != 0:
        print('Jalankan sebagai root di Ubuntu: sudo wpi', file=sys.stderr)
        return 1
    manager = Manager()
    try:
        command = args.command or 'menu'
        # Menus do not hold a lock while waiting for input. The background
        # controller has its own lock; read-only commands need neither lock.
        if command == 'lock-status':
            print(json.dumps(operation_lock_status(DATA), ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'autotune-tick':
            print(json.dumps(manager.autotune_tick(), ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'autotune-status':
            print(json.dumps(manager.autotune_status(), ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'redis-status':
            print(json.dumps(manager.redis_status(), ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'ip-status':
            show_network(manager.network_status())
            return 0
        if command == 'ip-change':
            show_network(run_operation(manager.change_server_ip, args.address))
            return 0
        if command == 'network-enable':
            print(json.dumps(run_operation(manager.enable_network), ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'network-tick':
            acquired = False
            try:
                with operation_lock():
                    acquired = True
                    report = manager.network_tick()
            except ValueError:
                if acquired:
                    raise
                report = {'skipped': 'operation-busy'}
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'performance-tick':
            acquired = False
            try:
                with operation_lock():
                    acquired = True
                    report = manager.performance_tick()
            except ValueError:
                if acquired:
                    raise
                report = {'skipped': 'operation-busy'}
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'migration-status':
            print(json.dumps({'outgoing': Migration(manager).status(),
                              'incoming': TargetMigration(manager).status()},
                             ensure_ascii=False, sort_keys=True))
            return 0
        if command == 'repair':
            if args.check:
                report = manager.repair_site(args.site, check_only=True)
            else:
                report = run_operation(manager.repair_site, args.site)
            show_repair(report)
            return 1 if report['status'] == 'unresolved' else 0
        if command == 'file-editor':
            if args.enable or args.disable:
                report = run_operation(manager.set_file_editor, args.site, enabled=args.enable)
            else:
                report = manager.file_editor_status(args.site)
            show_file_editor(report)
            return 0
        if command == 'php-settings':
            if args.reset and (args.memory_limit is not None or args.upload_max_filesize is not None):
                raise ValueError('--reset tidak digabung dengan pengaturan limit.')
            if args.reset or args.memory_limit is not None or args.upload_max_filesize is not None:
                report = run_operation(manager.set_php_settings, memory_limit=args.memory_limit,
                                       upload_max_filesize=args.upload_max_filesize, reset=args.reset)
            else:
                report = manager.php_settings_status()
            show_php_settings(report)
            return 0
        if command == 'menu':
            menu(manager)
        elif command == 'setup':
            run_operation(manager.setup, args.stack, args.database)
        elif command == 'autotune-enable':
            print(json.dumps(run_operation(manager.enable_autotune), ensure_ascii=False, sort_keys=True))
        elif command == 'optimize':
            print(json.dumps(run_operation(manager.optimize), ensure_ascii=False, sort_keys=True))
        elif command == 'redis-enable':
            print(json.dumps(run_operation(manager.enable_redis, args.site), ensure_ascii=False, sort_keys=True))
        elif command == 'redis-flush':
            print(json.dumps(run_operation(manager.redis_flush, args.site), ensure_ascii=False, sort_keys=True))
        elif command == 'redis-disable':
            print(json.dumps(run_operation(manager.redis_disable, args.site), ensure_ascii=False, sort_keys=True))
        elif command == 'migrate':
            migrate_interactive(manager, args.host, args.username, args.port)
        elif command == 'migration-import':
            print(json.dumps(run_operation(TargetMigration(manager).import_bundle,
                                           args.bundle, args.sha256, args.migration_id),
                             ensure_ascii=False, sort_keys=True))
        elif command == 'migration-ssl-tick':
            print(json.dumps(run_operation(TargetMigration(manager).ssl_tick),
                             ensure_ascii=False, sort_keys=True))
        elif command == 'list':
            show_sites(manager)
        elif command == 'status':
            print('\n'.join(manager.doctor()))
        elif command == 'install':
            install_interactive(manager, args.domain, args.email)
        elif command == 'pma-install':
            pma_interactive(manager, args.domain, args.email)
        elif command == 'pma-delete':
            confirm('Hapus akses browser phpMyAdmin; database tetap tersedia.', 'HAPUS PANEL')
            run_operation(manager.remove_pma)
        elif command == 'add-domain':
            run_operation(manager.add_domain, args.site, args.domain, kind=args.kind, www=args.www)
        elif command == 'set-primary':
            confirm('Jadikan Alias sebagai primary; URL WordPress diganti dan backup dibuat.', args.domain)
            site, backup = run_operation(manager.set_primary, args.site, args.domain, old_domain=args.old_domain)
            print(f'Primary: {site["primary"]}\nBackup: {backup}')
        elif command == 'change-domain':
            confirm('Ganti primary dan lepas domain lama; backup otomatis.', args.domain)
            site, backup = run_operation(manager.change_primary, args.site, args.domain)
            print(f'Primary: {site["primary"]}\nBackup: {backup}')
        elif command == 'delete-domain':
            confirm('Lepas domain dari situs; file WordPress dan database tetap tersedia.', args.domain)
            run_operation(manager.remove_domain, args.site, args.domain)
        elif command == 'backup':
            print(run_operation(manager.backup, args.site))
        elif command == 'restore':
            confirm('Restore file dan database situs.', 'RESTORE')
            _, safety = run_operation(manager.restore, args.site, args.backup)
            print('Restore selesai. Backup sebelum restore: ' + str(safety))
        elif command == 'ssl':
            run_operation(manager.retry_install_ssl, args.site)
        elif command == 'retry-install':
            site, password = run_operation(manager.resume_install, args.site)
            print(f'https://{site["primary"]}/wp-admin/\nUsername: {site["admin"]}\nPassword: {password}')
        elif command == 'update':
            print('Update selesai. Backup: ' + str(run_operation(manager.update_wordpress, args.site)))
    except (ValueError, RuntimeError, OSError) as error:
        print('Gagal: ' + str(error), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print('\nPanel ditutup. Data yang sudah dibuat tetap tersedia.')
        return 130
    return 0


if __name__ == '__main__':
    sys.exit(main())
