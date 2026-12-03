"""Private backup coverage. All credentials, repositories and services are fixtures."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location('github_auth_under_test', Path(__file__).resolve().parents[1] / 'src/server/github_backups.py')
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)
TOKEN = 'github_pat_OFFLINE_FIXTURE'
OWNER = 'HungLo2020'


def repository(private=False):
    return {'id': 123, 'name': 'MattMC', 'private': private, 'owner': {'login': OWNER},
            'has_issues': True, 'temp_clone_token': 'temporary_secret_fixture'}


class IsolatedTestCase(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name, value in (('TOKEN_FILE', self.root / 'config/token'),
                            ('WORK_DIRECTORY', self.root / 'work'),
                            ('BACKUP_DESTINATION', self.root / 'archives'),
                            ('SYSTEMD_DIRECTORY', self.root / 'units')):
            self.stack.enter_context(patch.object(b, name, value))
        self.stack.enter_context(patch.object(b.Path, 'home', return_value=self.root))

    def cache(self, token=TOKEN):
        b.write_token(b.TOKEN_FILE, token)


class AuthTests(IsolatedTestCase):
    def test_cache_private_atomic_and_no_temporary_files(self):
        self.cache()
        self.assertEqual(b.read_token(), TOKEN)
        self.assertEqual(stat.S_IMODE(b.TOKEN_FILE.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(b.TOKEN_FILE.parent.stat().st_mode), 0o700)
        with patch.object(b.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.cache('replacement')
        self.assertEqual(b.read_token(), TOKEN)
        self.assertEqual(list(b.TOKEN_FILE.parent.iterdir()), [b.TOKEN_FILE])

    def test_cache_rejects_permissions_and_symlinks(self):
        self.cache()
        b.TOKEN_FILE.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, '0600'):
            b.read_token()
        b.TOKEN_FILE.chmod(0o600)
        b.TOKEN_FILE.parent.chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, '0700'):
            b.read_token()
        b.TOKEN_FILE.parent.chmod(0o700)
        link = b.TOKEN_FILE.with_name('link')
        link.symlink_to(b.TOKEN_FILE)
        with self.assertRaises(OSError):
            b.read_token(link)

    def test_missing_cache_never_contacts_bitwarden_or_changes_backup_data(self):
        with patch.object(b, 'bitwarden_token') as vault, patch.object(b, 'create_archive') as archive, patch.object(b, 'prune') as prune:
            with self.assertRaisesRegex(RuntimeError, 'cache is missing'):
                b.backup()
            vault.assert_not_called()
            archive.assert_not_called()
            prune.assert_not_called()
        self.assertFalse(b.BACKUP_DESTINATION.exists())

    def test_bitwarden_exact_item_name(self):
        client = MagicMock()
        client.item.return_value = {'login': {'username': OWNER, 'password': TOKEN}}
        with patch.dict(sys.modules, {'bitwarden': MagicMock(BitwardenClient=MagicMock(return_value=client))}):
            self.assertEqual(b.bitwarden_token(), TOKEN)
        self.assertEqual([call[0] for call in client.method_calls], ['ensure_session', 'run', 'item'])
        client.run.assert_called_once_with(('bw', 'sync'))
        client.item.assert_called_once_with('Github Backups')

    def test_vault_sync_failure_stops_lookup_and_preserves_cache(self):
        self.cache()
        client = MagicMock()
        client.run.side_effect = RuntimeError('vault sync failed')
        with patch.dict(sys.modules, {'bitwarden': MagicMock(BitwardenClient=MagicMock(return_value=client))}):
            with self.assertRaisesRegex(RuntimeError, 'vault sync failed'):
                b.bitwarden_token()
        client.item.assert_not_called()
        self.assertEqual(b.read_token(), TOKEN)

    def test_setup_uses_cache_with_bitwarden_unavailable(self):
        self.cache()
        with patch.object(b, 'bitwarden_token', side_effect=RuntimeError('logged out')) as vault, patch.object(b, 'discover_repositories', return_value=[repository()]), patch.object(b, 'validate_access') as validate:
            self.assertEqual(b.prepare_token(), TOKEN)
        vault.assert_not_called()
        candidate = validate.call_args.args[2]
        self.assertNotEqual(candidate, b.TOKEN_FILE)
        self.assertFalse(candidate.exists())

    def test_read_only_check_uses_cache_without_bitwarden_or_backup_writes(self):
        self.cache()
        output = io.StringIO()
        with patch.object(b, 'bitwarden_token', side_effect=AssertionError('vault accessed')), patch.object(b, 'discover_repositories', return_value=[repository(True)]), patch.object(b, 'validate_access') as validate, redirect_stdout(output):
            b.check_access()
        validate.assert_called_once()
        self.assertEqual(validate.call_args.args[2], b.TOKEN_FILE)
        self.assertIn('1 private', output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertFalse(b.WORK_DIRECTORY.exists())
        self.assertFalse(b.BACKUP_DESTINATION.exists())
        self.assertEqual(b.read_token(), TOKEN)

    def test_failed_refresh_keeps_old_token_and_never_stops_services(self):
        self.cache()
        for failure in ('vault', 'permissions'):
            with self.subTest(failure=failure), patch.object(b.os, 'geteuid', return_value=1000), patch.object(b, 'bitwarden_token', side_effect=RuntimeError('logged out') if failure == 'vault' else None, return_value='new_fixture'), patch.object(b, 'discover_repositories', return_value=[repository()]), patch.object(b, 'validate_access', side_effect=RuntimeError('denied')), patch.object(b, 'run') as command:
                with self.assertRaises(RuntimeError):
                    b.install(refresh_token=True)
                command.assert_not_called()
                self.assertEqual(b.read_token(), TOKEN)

    def test_discovery_includes_public_private_forks_and_archives_filters_owner(self):
        api = b.GitHub(TOKEN)
        private = dict(repository(True), id=456, name='Private', fork=True, archived=True)
        other = dict(repository(), id=789, owner={'login': 'someone-else'})
        with patch.object(api, 'request', return_value=({'login': OWNER}, {})), patch.object(api, 'pages', return_value=[repository(), private, other]) as pages:
            self.assertEqual(b.discover_repositories(api), [repository(), private])
        pages.assert_called_once_with('/user/repos?visibility=all&affiliation=owner')

    def test_wrong_account_fails_before_discovery(self):
        api = b.GitHub(TOKEN)
        with patch.object(api, 'request', return_value=({'login': 'someone-else'}, {})), patch.object(api, 'pages') as pages:
            with self.assertRaisesRegex(RuntimeError, OWNER):
                b.discover_repositories(api)
            pages.assert_not_called()

    def test_api_authorization_and_binary_accept(self):
        api = b.GitHub(TOKEN)
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {}
        response.read.return_value = b'{"login":"HungLo2020"}'
        with patch.object(api.opener, 'open', return_value=response) as opened:
            value, _ = api.request('https://api.github.com/user')
            self.assertEqual(value['login'], OWNER)
            request = opened.call_args.args[0]
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + TOKEN)
            self.assertEqual(request.get_header('Accept'), 'application/vnd.github+json')
            response.read.side_effect = [b'private asset', b'']
            target = self.root / 'asset'
            api.request('https://api.github.com/repos/owner/repo/releases/assets/1', download=target)
            self.assertEqual(target.read_bytes(), b'private asset')
            self.assertEqual(opened.call_args.args[0].get_header('Accept'), 'application/octet-stream')

    def test_api_auth_failure_has_no_anonymous_fallback(self):
        for code in (401, 403, 404):
            api = b.GitHub(TOKEN)
            error = b.urllib.error.HTTPError('https://api.github.com/user', code, 'denied', {}, io.BytesIO())
            with self.subTest(code=code), patch.object(api.opener, 'open', side_effect=error) as opened:
                with self.assertRaisesRegex(RuntimeError, 'refresh-token') as raised:
                    api.request('https://api.github.com/user')
                self.assertEqual(opened.call_count, 1)
                self.assertNotIn(TOKEN, str(raised.exception))

    def test_request_rejects_foreign_hosts_before_network(self):
        api = b.GitHub(TOKEN)
        with patch.object(api.opener, 'open') as opened:
            for url in ('http://api.github.com/user', 'https://evil.invalid/user', 'https://api.github.com@evil.invalid/user'):
                with self.assertRaises(RuntimeError):
                    api.request(url)
            opened.assert_not_called()

    def test_asset_redirect_strips_credentials_and_rejects_http(self):
        handler = b.GitHubRedirectHandler()
        request = b.urllib.request.Request('https://api.github.com/repos/owner/repo/releases/assets/1', headers={'Authorization': 'Bearer ' + TOKEN})
        redirected = handler.redirect_request(request, None, 302, 'Found', {}, 'https://release-assets.githubusercontent.com/asset?signature=fixture')
        self.assertIsNone(redirected.get_header('Authorization'))
        same_host = handler.redirect_request(request, None, 302, 'Found', {}, 'https://api.github.com/asset')
        self.assertEqual(same_host.get_header('Authorization'), 'Bearer ' + TOKEN)
        with self.assertRaises(RuntimeError):
            handler.redirect_request(request, None, 302, 'Found', {}, 'http://evil.invalid/asset')

    @unittest.skipUnless(shutil.which('git'), 'git required')
    def test_real_git_credential_helper_only_serves_github_and_does_not_erase_cache(self):
        # Exercise the actual subprocess protocol, including shell quoting of paths.
        token_file = self.root / 'space and apostrophe\'s directory/token'
        b.write_token(token_file, TOKEN)
        command = b.git_prefix(token_file)
        result = subprocess.run([*command, 'credential', 'fill'], input='protocol=https\nhost=github.com\n\n', env=b.git_environment(), capture_output=True, text=True, check=True)
        self.assertIn('password=' + TOKEN, result.stdout)
        self.assertNotIn(TOKEN, str(command))
        for protocol, host in (('https', 'evil.invalid'), ('http', 'github.com')):
            denied = subprocess.run([*command, 'credential', 'fill'], input=f'protocol={protocol}\nhost={host}\n\n', env=b.git_environment(), capture_output=True, text=True)
            self.assertNotEqual(denied.returncode, 0)
            self.assertNotIn(TOKEN, denied.stdout + denied.stderr)
        subprocess.run([*command, 'credential', 'reject'], input='protocol=https\nhost=github.com\n\n', env=b.git_environment(), capture_output=True, text=True, check=True)
        self.assertEqual(b.read_token(token_file), TOKEN)

    def test_preflight_checks_git_metadata_and_issues_without_writes(self):
        api = MagicMock()
        with patch.object(b, 'run') as command:
            b.validate_access(api, [repository(True)], b.TOKEN_FILE)
        endpoints = [call.args[0] for call in api.request.call_args_list]
        self.assertTrue(any('/issues?' in endpoint for endpoint in endpoints))
        self.assertTrue(any('/issues/comments?' in endpoint for endpoint in endpoints))
        self.assertTrue(any('/releases?' in endpoint for endpoint in endpoints))
        self.assertIn('ls-remote', command.call_args.args[0])
        self.assertFalse(b.WORK_DIRECTORY.exists())
        self.assertFalse(b.BACKUP_DESTINATION.exists())

    def test_missing_known_repo_fails_job_without_pruning_old_backups(self):
        self.cache()
        metadata = b.WORK_DIRECTORY / OWNER / '123/metadata'
        metadata.mkdir(parents=True)
        (metadata / 'repository.json').write_text(json.dumps(repository()))
        old_archive = b.BACKUP_DESTINATION / OWNER / 'MattMC/backup_2020-01-01_00-00-00_UTC.tar.zst'
        old_archive.parent.mkdir(parents=True)
        old_archive.write_bytes(b'old archive fixture')
        with patch.object(b, 'discover_repositories', return_value=[]), patch.object(b, 'bitwarden_token', side_effect=AssertionError('runtime contacted Bitwarden')), patch.object(b, 'prune') as prune:
            with self.assertRaisesRegex(RuntimeError, 'MattMC.*no longer accessible'):
                b.backup()
            prune.assert_not_called()
        self.assertEqual(old_archive.read_bytes(), b'old archive fixture')

    def test_retiring_deleted_repo_preserves_cache_and_archives_and_other_missing_alerts(self):
        directory = b.WORK_DIRECTORY / OWNER / '123'
        metadata = directory / 'metadata'
        metadata.mkdir(parents=True)
        (metadata / 'repository.json').write_text(json.dumps(repository()))
        (directory / 'repository.git').mkdir()
        (directory / 'repository.git/fixture').write_bytes(b'cached history')
        archive = b.BACKUP_DESTINATION / OWNER / 'MattMC/backup_2020-01-01_00-00-00_UTC.tar.zst'
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b'old backup')
        before = {path: path.read_bytes() for root in (b.WORK_DIRECTORY, b.BACKUP_DESTINATION) for path in root.rglob('*') if path.is_file()}
        b.retire_repository('MattMC')
        self.assertEqual(b.missing_repositories([]), [])
        for path, contents in before.items():
            self.assertEqual(path.read_bytes(), contents)
        other = b.WORK_DIRECTORY / OWNER / '456/metadata'
        other.mkdir(parents=True)
        (other / 'repository.json').write_text(json.dumps(dict(repository(), id=456, name='Other')))
        self.assertIn('Other', b.missing_repositories([])[0])

    def test_reappearing_retired_repository_resumes_backups(self):
        self.cache()
        directory = b.WORK_DIRECTORY / OWNER / '123'
        metadata = directory / 'metadata'
        metadata.mkdir(parents=True)
        (metadata / 'repository.json').write_text(json.dumps(repository()))
        b.retire_repository('MattMC')
        with patch.object(b, 'discover_repositories', return_value=[repository(True)]), patch.object(b, 'update_mirror'), patch.object(b, 'update_metadata'), patch.object(b, 'publish_release_assets'), patch.object(b, 'create_archive') as archive, patch.object(b, 'prune'):
            b.backup()
        self.assertFalse((directory / 'retired.json').exists())
        self.assertEqual(archive.call_args.args[1], b.BACKUP_DESTINATION / OWNER / 'MattMC')
        self.assertIn('MattMC', b.missing_repositories([])[0])

    @unittest.skipUnless(shutil.which('git') and shutil.which('zstd'), 'git/zstd required')
    def test_public_private_public_transition_reuses_mirror_and_restores_archives(self):
        self.cache()
        source = self.root / 'source'
        subprocess.run(['git', 'init', '-b', 'main', str(source)], check=True, capture_output=True)
        (source / 'hello.txt').write_text('public version')
        def commit(message):
            subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
            subprocess.run(['git', '-C', str(source), '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid', 'commit', '-m', message], check=True, capture_output=True)
        commit('public')
        real_run = b.run
        remote = f'https://github.com/{OWNER}/MattMC.git'
        def fixture_git(args, **kwargs):
            # Only replace network transport. Clone/fetch/fsck and tar stay real.
            args = [str(source) if str(arg) == remote else 'protocol.file.allow=always' if str(arg) == 'protocol.file.allow=never' else arg for arg in args]
            return real_run(args, **kwargs)
        mirror = b.WORK_DIRECTORY / OWNER / '123/repository.git'
        now = datetime(2026, 10, 21, tzinfo=timezone.utc)
        with patch.object(b, 'run', side_effect=fixture_git) as commands, patch.object(b, 'bitwarden_token', side_effect=AssertionError('runtime contacted Bitwarden')), patch.object(b.GitHub, 'pages', return_value=[]), patch.object(b, 'datetime', wraps=datetime) as clock:
            for index, private in enumerate((False, True, False)):
                if index:
                    (source / 'hello.txt').write_text('private version' if private else 'public again')
                    commit('visibility transition')
                clock.now.return_value = now + timedelta(hours=6 * index)
                with patch.object(b, 'discover_repositories', return_value=[repository(private)]):
                    b.backup()
                if index == 0:
                    inode = mirror.stat().st_ino
                self.assertEqual(mirror.stat().st_ino, inode)
            self.assertEqual(sum('clone' in call.args[0] for call in commands.call_args_list), 1)
            self.assertEqual(sum('fetch' in call.args[0] for call in commands.call_args_list), 2)
        destination = b.BACKUP_DESTINATION / OWNER / 'MattMC'
        archives = sorted(destination.glob('backup_*.tar.zst'))
        self.assertEqual(len(archives), 3)
        for index, archive in enumerate(archives):
            restored = self.root / f'restored-{index}'
            restored.mkdir()
            subprocess.run(['tar', '--zstd', '-xf', str(archive), '-C', str(restored)], check=True)
            result = subprocess.run(['git', '--git-dir', str(restored / 'repository.git'), 'show', 'HEAD:hello.txt'], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout, ('public version', 'private version', 'public again')[index])
            metadata = json.loads((restored / 'metadata/repository.json').read_text())
            self.assertEqual(metadata['private'], index == 1)
            self.assertNotIn('temp_clone_token', metadata)
            config = (restored / 'repository.git/config').read_text()
            self.assertNotIn(TOKEN, config)
            self.assertNotIn('credential.helper', config)
            self.assertFalse((restored / 'token').exists())
            self.assertEqual(archive.with_name(archive.name + '.sha256').read_text().split()[0], b.file_digest(archive))


class InstallerTests(IsolatedTestCase):
    def command(self, args, **kwargs):
        args = [str(arg) for arg in args]
        if args[0] == 'systemctl':
            prop = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--property='))
            return subprocess.CompletedProcess(args, 0, stdout={'LoadState': 'loaded', 'ActiveState': 'active', 'UnitFileState': 'enabled'}[prop])
        if args[:2] == ['sudo', 'install']:
            shutil.copyfile(args[-2], args[-1])
        elif args[:3] == ['sudo', 'rm', '-f']:
            Path(args[-1]).unlink(missing_ok=True)
        return subprocess.CompletedProcess(args, 0, stdout='')

    def fixture_install(self):
        self.cache()
        installed = self.root / '.local/lib/github-backups/GitHubBackups.py'
        for path, data in ((installed, b'old runtime'), (installed.with_name('zip_backups.py'), b'old archive engine'),
                           (b.SYSTEMD_DIRECTORY / (b.UNIT + '.service'), b'old service'),
                           (b.SYSTEMD_DIRECTORY / (b.UNIT + '.timer'), b'old timer')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return installed

    def test_first_setup_validates_before_stopping_then_installed_helper_reads_cache(self):
        b.SYSTEMD_DIRECTORY.mkdir()
        events = []
        def command(args, **kwargs):
            events.append([str(arg) for arg in args])
            return self.command(args, **kwargs)
        def vault():
            self.assertFalse(b.TOKEN_FILE.exists())
            return TOKEN
        def api_request(api, url, **kwargs):
            return ({'login': OWNER} if url.endswith('/user') else []), {}
        with patch.object(b.os, 'geteuid', return_value=1000), patch.object(b, 'bitwarden_token', side_effect=vault) as vault_read, patch.object(b.GitHub, 'request', autospec=True, side_effect=api_request), patch.object(b.GitHub, 'pages', return_value=[repository(True)]), patch.object(b, 'run', side_effect=command):
            b.install()
        vault_read.assert_called_once()
        self.assertEqual(b.read_token(), TOKEN)
        git_check = next(index for index, args in enumerate(events) if 'ls-remote' in args)
        first_stop = next(index for index, args in enumerate(events) if 'stop' in args)
        self.assertLess(git_check, first_stop)
        installed = self.root / '.local/lib/github-backups/GitHubBackups.py'
        result = subprocess.run([sys.executable, str(installed), '--credential-file', str(b.TOKEN_FILE), '--git-credential', 'get'],
                                input='protocol=https\nhost=github.com\n\n', capture_output=True, text=True, check=True)
        self.assertIn('password=' + TOKEN, result.stdout)
        self.assertFalse(b.BACKUP_DESTINATION.exists())

    def test_failed_first_install_removes_partial_deployment(self):
        b.SYSTEMD_DIRECTORY.mkdir()
        def command(args, **kwargs):
            strings = [str(arg) for arg in args]
            if strings[0] == 'systemctl':
                prop = next(arg.split('=', 1)[1] for arg in strings if arg.startswith('--property='))
                return subprocess.CompletedProcess(strings, 0, stdout='not-found' if prop == 'LoadState' else 'inactive' if prop == 'ActiveState' else '')
            if 'enable' in strings:
                raise RuntimeError('simulated enable failure')
            return self.command(args, **kwargs)
        with patch.object(b.os, 'geteuid', return_value=1000), patch.object(b, 'prepare_token', return_value=TOKEN), patch.object(b, 'run', side_effect=command) as commands:
            with self.assertRaisesRegex(RuntimeError, 'enable failure'):
                b.install()
        self.assertFalse(b.TOKEN_FILE.exists())
        self.assertFalse((self.root / '.local/lib/github-backups/GitHubBackups.py').exists())
        self.assertEqual(list(b.SYSTEMD_DIRECTORY.iterdir()), [])
        self.assertFalse(any('start' in call.args[0] for call in commands.call_args_list))
        self.assertFalse(b.BACKUP_DESTINATION.exists())

    def test_successful_refresh_and_repeat_deploys_fixed_units_and_helpers(self):
        installed = self.fixture_install()
        with patch.object(b.os, 'geteuid', return_value=1000), patch.object(b, 'prepare_token', return_value='new_fixture') as prepare, patch.object(b, 'run', side_effect=self.command) as command:
            b.install(refresh_token=True)
            self.assertEqual(b.read_token(), 'new_fixture')
            self.assertTrue(installed.with_name('bitwarden.py').exists())
            b.install()
            prepare.assert_called_with(False)
        self.assertEqual(sorted(path.name for path in b.SYSTEMD_DIRECTORY.iterdir()), [b.UNIT + '.service', b.UNIT + '.timer'])
        unit = (b.SYSTEMD_DIRECTORY / (b.UNIT + '.service')).read_text()
        self.assertIn('UMask=0077', unit)
        self.assertNotIn('new_fixture', unit)
        self.assertNotIn('Bitwarden', unit)
        self.assertFalse(b.BACKUP_DESTINATION.exists())
        self.assertFalse(any('--run' in call.args[0] for call in command.call_args_list))

    def test_deployment_failures_restore_runtime_token_units_and_active_timer(self):
        for failure in ('runtime', 'unit', 'reload', 'enable'):
            with self.subTest(failure=failure):
                installed = self.fixture_install()
                failed = False
                def command(args, **kwargs):
                    nonlocal failed
                    strings = [str(arg) for arg in args]
                    trigger = ((failure == 'unit' and strings[:2] == ['sudo', 'install']) or
                               (failure == 'reload' and 'daemon-reload' in strings) or
                               (failure == 'enable' and 'enable' in strings))
                    if trigger and not failed:
                        failed = True
                        raise RuntimeError('simulated installation failure')
                    return self.command(args, **kwargs)
                real_atomic = b.atomic_bytes
                def atomic(path, contents, mode=0o644):
                    nonlocal failed
                    if failure == 'runtime' and not failed:
                        failed = True
                        raise OSError('simulated disk full')
                    return real_atomic(path, contents, mode)
                with patch.object(b.os, 'geteuid', return_value=1000), patch.object(b, 'prepare_token', return_value='replacement'), patch.object(b, 'run', side_effect=command) as commands, patch.object(b, 'atomic_bytes', side_effect=atomic):
                    with self.assertRaises((OSError, RuntimeError)):
                        b.install(refresh_token=True)
                self.assertTrue(failed)
                self.assertEqual(installed.read_bytes(), b'old runtime')
                self.assertEqual(installed.with_name('zip_backups.py').read_bytes(), b'old archive engine')
                self.assertFalse(installed.with_name('bitwarden.py').exists())
                self.assertEqual(b.read_token(), TOKEN)
                self.assertEqual((b.SYSTEMD_DIRECTORY / (b.UNIT + '.service')).read_bytes(), b'old service')
                self.assertEqual((b.SYSTEMD_DIRECTORY / (b.UNIT + '.timer')).read_bytes(), b'old timer')
                self.assertTrue(any(call.args[0] == ['sudo', 'systemctl', 'start', b.UNIT + '.timer'] for call in commands.call_args_list))
                self.assertFalse(b.BACKUP_DESTINATION.exists())


if __name__ == '__main__':
    unittest.main()
