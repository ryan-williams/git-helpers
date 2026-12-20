"""Integration tests use only disposable repositories and synthetic config files."""

from json import dumps, loads
from os import chdir, environ, getcwd
from pathlib import Path
from shutil import copyfile, move, rmtree
from subprocess import CompletedProcess, run
from sys import executable
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

from click import ClickException
from click.testing import CliRunner

from git_helpers.private import MANIFEST, SELECTORS, Project, execute, main as cli


ROOT = Path(__file__).resolve().parents[1]


class PrivateTest(TestCase):
    def setUp(self) -> None:
        scratch = ROOT / 'tmp'
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(prefix='private-test-', dir=scratch)
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.home = self.base / 'home'
        self.home.mkdir()
        self.project = self.base / 'public'
        self.project.mkdir()
        self.store = self.base / 'private.git'
        global_config = self.base / 'global.config'
        global_config.write_text('[user]\n name = Test User\n email = test@example.com\n[init]\n defaultBranch = main\n')
        empty_templates = self.base / 'templates'
        empty_templates.mkdir()
        env = {
            **{k: v for k, v in environ.items() if k not in SELECTORS and not k.startswith('GIT_CONFIG_')},
            'HOME': str(self.home), 'GIT_CONFIG_GLOBAL': str(global_config),
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TEMPLATE_DIR': str(empty_templates),
            'XDG_DATA_HOME': str(self.base / 'data'), 'XDG_CONFIG_HOME': str(self.base / 'config'),
            'GIT_AUTHOR_NAME': 'Test User', 'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test User', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        self.environment = patch.dict(environ, env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(chdir, getcwd())
        chdir(self.project)
        self.git('init', '--quiet')
        self.write('src.txt', 'public source\n')
        self.git('add', '--', 'src.txt')
        self.git('commit', '--quiet', '-m', 'Public source')
        self.public_sha = self.git('rev-parse', 'HEAD').strip()
        self.git('remote', 'add', 'u', 'https://example.invalid/public/repo.git')

    def git(
        self,
        *args: str,
        private: bool = False,
        data: bytes | None = None,
    ) -> str:
        selectors = [f'--git-dir={self.store}', f'--work-tree={self.project}'] if private else ['-C', str(self.project)]
        result = run(['git', *selectors, *args], input=data, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout.decode()

    def write(self, name: str, content: str) -> None:
        file = self.project / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    def invoke(self, *args: str, success: bool = True):
        result = CliRunner().invoke(cli, list(args))
        if success:
            self.assertEqual(result.exit_code, 0, result.output)
        else:
            self.assertEqual(result.exit_code, 1, result.output)
        return result

    def initialize(self) -> None:
        self.invoke('init', '-s', str(self.store))

    def enroll(self) -> None:
        self.initialize()
        self.write('.envrc', 'export CONFIG_REF=synthetic\n')
        self.write('deploy/config.json', '{"environment": "fixture"}\n')
        self.invoke('add', '--', '.envrc', 'deploy/config.json')

    def commit_private(self) -> None:
        self.enroll()
        self.invoke('commit', '-m', 'Fixture configuration')

    def manifest(self) -> dict:
        return loads((self.project / MANIFEST).read_text())

    def tracked(self, private: bool = False) -> list[str]:
        return self.git('ls-files', '-z', private=private).rstrip('\0').split('\0')

    def drop_identity_environment(self) -> None:
        """Let config, not the fixture's GIT_AUTHOR_*/GIT_COMMITTER_* variables, decide identities."""
        for key in ('GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'):
            self.addCleanup(environ.__setitem__, key, environ.pop(key))

    def identities(self) -> list[str]:
        return self.git('log', '-1', '--format=%an <%ae>%n%cn <%ce>', private=True).splitlines()

    def shell(self, script: str) -> list[str]:
        """Run `script` in bash with `private/.git-rc` sourced, from the public root."""
        bin = self.base / 'bin'
        bin.mkdir(exist_ok=True)
        uv = bin / 'uv'  # The `git-private` wrapper's shebang is `uv run --script <wrapper>`
        uv.write_text(f'#!/bin/sh\nshift 2\nexec {executable} "$@"\n')
        uv.chmod(0o755)
        prelude = f'''
source {ROOT / 'private/.git-rc'}
ident() {{ for v in GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT; do git var $v | sed 's/ [0-9]* [-+][0-9]*$//'; done; }}
variables() {{ env | grep '^GIT_\\(AUTHOR\\|COMMITTER\\)_' | sort; }}
stored() {{ git --git-dir={self.store} config --local --get-regexp '^user\\.' || echo 'no stored identity'; }}
'''
        result = run(
            ['bash', '-c', prelude + script],
            cwd=self.project,
            env={**environ, 'PATH': f'{bin}:{ROOT / "private"}:{environ["PATH"]}'},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def assert_error(self, result, message: str) -> None:
        self.assertEqual(result.stdout, '')
        self.assertEqual(result.stderr, f'Error: {message}\n')

    def test_init_is_idempotent_and_preserves_public_identity(self) -> None:
        public_index = (self.project / '.git/index').read_bytes()
        self.initialize()
        self.assertEqual((self.project / '.git/index').read_bytes(), public_index)
        config = (self.project / '.git/config').read_bytes()
        exclude = (self.project / '.git/info/exclude').read_bytes()
        index = (self.store / 'index').read_bytes()
        self.assertEqual(self.invoke('init').stdout, 'Private store registered; files unchanged\n')
        self.assertEqual((self.project / '.git/config').read_bytes(), config)
        self.assertEqual((self.project / '.git/info/exclude').read_bytes(), exclude)
        self.assertEqual((self.store / 'index').read_bytes(), index)
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.public_sha)
        self.assertEqual(self.git('remote', '-v').splitlines(), [
            'u\thttps://example.invalid/public/repo.git (fetch)',
            'u\thttps://example.invalid/public/repo.git (push)',
        ])
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.tracked(), ['src.txt'])
        self.assertEqual(self.tracked(private=True), [MANIFEST])
        self.assertEqual(self.invoke('init', '-s', str(self.base / 'other.git'), success=False).stderr, 'Error: This worktree is already registered to a different private store\n')

    def test_histories_have_exact_disjoint_files_and_public_sha(self) -> None:
        self.commit_private()
        self.assertEqual(self.tracked(), ['src.txt'])
        self.assertEqual(self.tracked(private=True), ['.envrc', MANIFEST, 'deploy/config.json'])
        self.assertEqual(self.git('ls-tree', '-r', '--name-only', 'HEAD').splitlines(), ['src.txt'])
        self.assertEqual(self.git('ls-tree', '-r', '--name-only', 'HEAD', private=True).splitlines(), ['.envrc', MANIFEST, 'deploy/config.json'])
        self.assertEqual(self.manifest(), {
            'paths': ['.envrc', 'deploy/config.json'], 'public_commit': self.public_sha, 'version': 1,
        })
        self.assertEqual(loads(self.git('show', f'HEAD:{MANIFEST}', private=True)), self.manifest())
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.invoke('status').stdout, '')

    def test_manifest_is_stored_without_project_content_filters(self) -> None:
        self.write('.gitattributes', '/.git-private.json filter=breakjson\n')
        self.git('config', '--local', 'filter.breakjson.clean', 'printf invalid-json')
        self.git('add', '--', '.gitattributes')
        self.git('commit', '--quiet', '-m', 'Project content filter')
        self.commit_private()
        self.assertEqual(loads(self.git('show', f'HEAD:{MANIFEST}', private=True)), self.manifest())
        self.assertEqual(self.invoke('status').stdout, '')
        attributes = self.store / 'info/attributes'
        attributes.write_text('/unrelated -diff\n' + attributes.read_text())
        before = attributes.read_text()
        self.invoke('init')
        self.assertEqual(attributes.read_text(), before)

    def test_negated_manifest_ignore_does_not_leave_an_orphaned_store(self) -> None:
        self.write('.gitignore', f'!{MANIFEST}\n')
        self.assert_error(self.invoke('init', '-s', str(self.store), success=False), f'Public exclusion failed for {MANIFEST!r}: .gitignore:1:!{MANIFEST}\t{MANIFEST}; correct the ignore rule manually')
        self.assertEqual(self.store.exists(), False)
        self.write('.gitignore', '')
        self.initialize()
        self.assertEqual(self.tracked(private=True), [MANIFEST])

    def test_commit_does_not_stage_unselected_working_changes(self) -> None:
        self.commit_private()
        self.write('.envrc', 'export CONFIG_REF=unstaged\n')
        self.write('deploy/config.json', '{"environment": "staged"}\n')
        self.invoke('add', '--', 'deploy/config.json')
        self.invoke('commit', '-m', 'Only deployment config')
        self.assertEqual(self.git('show', 'HEAD:.envrc', private=True), 'export CONFIG_REF=synthetic\n')
        self.assertEqual(self.git('show', 'HEAD:deploy/config.json', private=True), '{"environment": "staged"}\n')
        self.assertEqual(self.invoke('status').stdout, ' M .envrc\n')

    def test_ignore_patterns_force_add_only_enrolled_files(self) -> None:
        excludes = self.base / 'global-ignore'
        excludes.write_text('.envrc\ndeploy/\n')
        self.git('config', '--global', 'core.excludesFile', str(excludes))
        self.write('.gitignore', '*.json\n')
        self.git('add', '--', '.gitignore')
        self.git('commit', '--quiet', '-m', 'Ignore JSON')
        self.enroll()
        self.write('deploy/unapproved.json', '{"unapproved": true}\n')
        self.assertEqual(self.tracked(private=True), ['.envrc', MANIFEST, 'deploy/config.json'])
        self.assertEqual(self.invoke('status').stdout.splitlines(), ['A  .envrc', 'A  .git-private.json', 'A  deploy/config.json'])
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_negating_gitignore_fails_and_restores_exclude_block(self) -> None:
        self.write('.gitignore', '!.envrc\n')
        self.git('add', '--', '.gitignore')
        self.git('commit', '--quiet', '-m', 'Negate ignore')
        self.initialize()
        before = (self.project / '.git/info/exclude').read_bytes()
        self.write('.envrc', 'export CONFIG_REF=fixture\n')
        result = self.invoke('add', '--', '.envrc', success=False)
        self.assert_error(result, "Public exclusion failed for '.envrc': .gitignore:1:!.envrc\t.envrc; correct the ignore rule manually")
        self.assertEqual((self.project / '.git/info/exclude').read_bytes(), before)
        self.assertEqual(self.manifest()['paths'], [])
        self.assertEqual(self.tracked(private=True), [MANIFEST])

    def test_failed_staging_rolls_back_manifest_index_and_exclusions(self) -> None:
        self.initialize()
        files = [self.project / MANIFEST, self.store / 'index', self.project / '.git/info/exclude']
        before = [file.read_bytes() for file in files]
        self.write('deploy/config', 'synthetic\n')

        def reject_add(
            args: list[str],
            cwd: Path,
            data: bytes | None = None,
            check: bool = True,
            literal_paths: bool = True,
        ) -> CompletedProcess:
            if args[:4] == ['git', f'--git-dir={self.store}', f'--work-tree={self.project}', 'add']:
                raise ClickException('Synthetic staging failure')
            return execute(args, cwd, data, check, literal_paths)

        with patch('git_helpers.private.execute', side_effect=reject_add):
            self.assert_error(self.invoke('add', '--', 'deploy/config', success=False), 'Synthetic staging failure')
        self.assertEqual([file.read_bytes() for file in files], before)
        self.assertEqual(self.invoke('add', '--', 'deploy/config').stdout, 'Staged private path: deploy/config\n')
        self.assertEqual(self.tracked(private=True), [MANIFEST, 'deploy/config'])

    def test_exclude_block_is_exact_and_preserves_unrelated_entries(self) -> None:
        exclude = self.project / '.git/info/exclude'
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text('# custom entries\n/local-notes\n')
        self.initialize()
        self.write('odd/[test]*?.json', '{}\n')
        self.write('odd/t.json', '{}\n')
        self.invoke('add', '--', 'odd/[test]*?.json')
        content = exclude.read_text()
        identity = Project.discover().identity
        self.assertEqual(content, f'# custom entries\n/local-notes\n# BEGIN git private {identity}\n/.git-private.json\n/odd/\\[test\\]\\*\\?.json\n# END git private {identity}\n')
        self.invoke('add', '--', 'odd/[test]*?.json')
        self.assertEqual(exclude.read_text(), content)
        self.assertEqual(self.git('check-ignore', '--', 'odd/[test]*?.json'), 'odd/[test]*?.json\n')
        self.assertEqual(self.git('status', '--porcelain'), '?? odd/\n')

    def test_public_owned_and_staged_deleted_files_cannot_be_enrolled(self) -> None:
        self.initialize()
        for staged_delete in (False, True):
            with self.subTest(staged_delete=staged_delete):
                if staged_delete:
                    self.git('rm', '--cached', '--', 'src.txt')
                result = self.invoke('add', '--', 'src.txt', success=False)
                self.assert_error(result, "Private path 'src.txt' overlaps public-owned path 'src.txt'")
        self.assertEqual(self.tracked(private=True), [MANIFEST])

    def test_reject_metadata_traversal_directories_and_symlinks(self) -> None:
        self.initialize()
        self.write('deploy/config', 'fixture\n')
        (self.base / 'outside').write_text('outside\n')
        (self.project / 'escape').symlink_to(self.base / 'outside')
        (self.project / 'linked').symlink_to(self.project / 'deploy', target_is_directory=True)
        cases = {
            '.git/config': "Unsafe or reserved private path: '.git/config'",
            MANIFEST: "Unsafe or reserved private path: '.git-private.json'",
            '../outside': "Path traversal is not supported: '../outside'",
            'deploy/../src.txt': "Path traversal is not supported: 'deploy/../src.txt'",
            'deploy': "Expected an exact existing regular file: 'deploy'",
            'deploy/*': "Expected an exact existing regular file: 'deploy/*'",
            'escape': "Symlinks are not supported for private paths: 'escape'",
            'linked/config': "Symlinks are not supported for private paths: 'linked/config'",
        }
        for name, message in cases.items():
            with self.subTest(path=name):
                self.assert_error(self.invoke('add', '--', name, success=False), message)
        self.assertEqual(self.tracked(private=True), [MANIFEST])

    def test_dash_and_pathspec_syntax_are_literal_filenames(self) -> None:
        self.initialize()
        for name in ('-config', ':(glob)*', 'unapproved'):
            self.write(name, 'synthetic\n')
        self.assertEqual(self.invoke('add', '--', '-config', ':(glob)*').stdout, 'Staged private path: -config\nStaged private path: :(glob)*\n')
        self.assertEqual(self.tracked(private=True), ['-config', MANIFEST, ':(glob)*'])

    def test_private_commit_rejects_unenrolled_raw_index_entries(self) -> None:
        self.enroll()
        self.write('unapproved', 'synthetic\n')
        self.git('add', '-f', '--', 'unapproved', private=True)
        self.assert_error(self.invoke('commit', '-m', 'Unsafe', success=False), "Unenrolled private index/history paths: ['unapproved']")
        self.assertEqual(self.git('rev-list', '--all', private=True), '')

    def test_private_commit_rejects_raw_public_file_and_prefix_collision(self) -> None:
        self.initialize()
        blob = self.git('hash-object', '-w', '--stdin', private=True, data=b'fixture\n').strip()
        self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},src.txt/secret', private=True)
        self.assert_error(self.invoke('commit', '-m', 'Unsafe', success=False), "Private path 'src.txt/secret' overlaps public-owned path 'src.txt'")

    def test_committed_private_ownership_survives_a_raw_staged_deletion(self) -> None:
        self.commit_private()
        self.write('rogue', 'synthetic\n')
        self.git('add', '-f', '--', 'rogue', private=True)
        self.git('commit', '--quiet', '-m', 'Raw commit outside wrapper', private=True)
        self.git('rm', '--cached', '--', 'rogue', private=True)
        self.assert_error(self.invoke('commit', '-m', 'Unsafe', success=False), "Unenrolled private index/history paths: ['rogue']")

    def test_malicious_index_symlink_is_refused(self) -> None:
        self.enroll()
        blob = self.git('hash-object', '-w', '--stdin', private=True, data=b'../outside').strip()
        self.git('update-index', '--cacheinfo', f'120000,{blob},.envrc', private=True)
        self.assert_error(self.invoke('commit', '-m', 'Unsafe', success=False), "Unsupported private entry type: '.envrc'")

    def test_public_index_conflict_blocks_private_commit(self) -> None:
        self.commit_private()
        self.git('add', '-f', '--', '.envrc')
        self.assert_error(self.invoke('commit', '-m', 'Unsafe', success=False), "Private path '.envrc' overlaps public-owned path '.envrc'")

    def test_inherited_selectors_do_not_touch_decoy_repository(self) -> None:
        decoy = self.base / 'decoy'
        decoy.mkdir()
        self.assertEqual(run(['git', 'init', '--quiet', str(decoy)], capture_output=True).returncode, 0)
        decoy_git = decoy / '.git'
        before = {str(p.relative_to(decoy_git)): p.read_bytes() for p in decoy_git.rglob('*') if p.is_file()}
        with patch.dict(environ, {
            'GIT_DIR': str(decoy_git), 'GIT_WORK_TREE': str(decoy),
            'GIT_INDEX_FILE': str(decoy_git / 'index'), 'GIT_COMMON_DIR': str(decoy_git),
            'GIT_OBJECT_DIRECTORY': str(decoy_git / 'objects'),
            'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(decoy_git / 'objects'),
            'GIT_NAMESPACE': 'wrong', 'GIT_SHALLOW_FILE': str(decoy_git / 'shallow'),
            'GIT_GLOB_PATHSPECS': '1',
        }):
            self.enroll()
            self.invoke('commit', '-m', 'Correct target')
            self.assertEqual(self.invoke('status').stdout, '')
            external = run([executable, str(ROOT / 'private/git-private'), 'status'], capture_output=True)
            self.assertEqual(external.returncode, 0, external.stderr.decode())
            self.assertEqual(external.stdout, b'')
            self.assertEqual(external.stderr.decode(), f'Private repository: {self.store}\n')
        after = {str(p.relative_to(decoy_git)): p.read_bytes() for p in decoy_git.rglob('*') if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(self.tracked(private=True), ['.envrc', MANIFEST, 'deploy/config.json'])

    def test_inspection_identifies_private_store_and_omits_public_candidates(self) -> None:
        self.commit_private()
        self.write('new-public.py', 'print("public")\n')
        self.write('.envrc', 'export CONFIG_REF=changed\n')
        status = self.invoke('status')
        self.assertEqual(status.stdout, ' M .envrc\n')
        self.assertEqual(status.stderr, f'Private repository: {self.store}\n')
        self.assertEqual(self.invoke('diff').stdout.splitlines(), [
            'diff --git a/.envrc b/.envrc',
            'index 7606df9..634b13a 100644',
            '--- a/.envrc', '+++ b/.envrc', '@@ -1 +1 @@',
            '-export CONFIG_REF=synthetic', '+export CONFIG_REF=changed',
        ])
        sha = self.git('rev-parse', '--short', 'HEAD', private=True).strip()
        self.assertEqual(self.invoke('log', '-n', '1').stdout, f'{sha} Fixture configuration\n')
        self.assertEqual(self.invoke('show').stdout, self.git('show', '--no-ext-diff', '--no-textconv', 'HEAD', '--', private=True))

    def clone_pair(self) -> None:
        self.commit_private()
        public_clone = self.base / 'clone'
        private_clone = self.base / 'private-clone.git'
        for args in (
            ['git', 'clone', '--quiet', str(self.project), str(public_clone)],
            ['git', 'clone', '--quiet', '--bare', str(self.store), str(private_clone)],
        ):
            result = run(args, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.project = public_clone
        self.store = private_clone
        chdir(public_clone)
        self.invoke('init', '-a', '-s', str(private_clone))

    def test_attach_and_materialize_restores_manifest_and_private_history(self) -> None:
        self.clone_pair()
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), ['.git', 'src.txt'])
        self.assertEqual(self.invoke('materialize').stdout.splitlines(), [
            'Materialized private path: .git-private.json',
            'Materialized private path: .envrc',
            'Materialized private path: deploy/config.json',
        ])
        self.assertEqual(self.manifest(), {'paths': ['.envrc', 'deploy/config.json'], 'public_commit': self.public_sha, 'version': 1})
        self.assertEqual((self.project / '.envrc').read_text(), 'export CONFIG_REF=synthetic\n')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.invoke('status').stdout, '')

    def test_materialize_checks_all_collisions_before_writing_and_can_resume(self) -> None:
        self.clone_pair()
        self.write('deploy/config.json', 'existing untracked\n')
        self.assert_error(self.invoke('materialize', success=False), "Refusing to overwrite existing path: 'deploy/config.json'")
        self.assertEqual((self.project / MANIFEST).exists(), False)
        self.assertEqual((self.project / '.envrc').exists(), False)
        self.assertEqual((self.project / 'deploy/config.json').read_text(), 'existing untracked\n')
        self.write('deploy/config.json', '{"environment": "fixture"}\n')
        self.assertEqual(self.invoke('materialize', '-r').stdout.splitlines(), [
            'Materialized private path: .git-private.json', 'Materialized private path: .envrc',
        ])
        self.assertEqual(self.invoke('materialize', '-r').stdout, '')

    def test_materialize_refuses_public_ownership_and_parent_symlinks(self) -> None:
        self.clone_pair()
        self.write('.envrc', 'public collision\n')
        self.git('add', '-f', '--', '.envrc')
        self.assert_error(self.invoke('materialize', success=False), "Private path '.envrc' overlaps public-owned path '.envrc'")
        self.git('rm', '--cached', '--', '.envrc')
        (self.project / '.envrc').unlink()
        outside = self.base / 'outside'
        outside.mkdir()
        (self.project / 'deploy').symlink_to(outside, target_is_directory=True)
        self.assert_error(self.invoke('materialize', success=False), "Symlinks are not supported for private paths: 'deploy/config.json'")
        self.assertEqual(list(outside.iterdir()), [])

    def test_linked_worktrees_have_separate_stores_with_shared_excludes(self) -> None:
        self.enroll()
        initial_store = self.store
        linked = self.base / 'linked'
        self.git('worktree', 'add', '--quiet', '-b', 'linked', str(linked))
        chdir(linked)
        self.assert_error(self.invoke('init', '-a', '-s', str(initial_store), success=False), 'Store belongs to another worktree; --rebind requires the old path to be absent')
        self.assertEqual((linked / MANIFEST).exists(), False)
        self.invoke('init')
        linked_store = Project.discover().store().path
        self.assertNotEqual(linked_store, initial_store)
        self.assertEqual((linked / '.git').is_file(), True)
        self.assertEqual(self.invoke('status').stdout, 'A  .git-private.json\n')
        self.assertEqual(self.invoke('init', '-s', str(initial_store), success=False).stderr, 'Error: This worktree is already registered to a different private store\n')
        exclude = (self.project / '.git/info/exclude').read_text().splitlines()
        identities = []
        for path in (self.project, linked):
            chdir(path)
            identities.append(Project.discover().identity)
        self.assertEqual([line for line in exclude if line.startswith('# BEGIN')], [f'# BEGIN git private {i}' for i in identities])

    def test_moved_worktree_needs_explicit_rebind(self) -> None:
        self.commit_private()
        old = self.project
        moved = self.base / 'moved'
        chdir(self.base)
        move(str(old), str(moved))
        self.project = moved
        chdir(moved)
        self.assert_error(self.invoke('status', success=False), 'No private store for this worktree; run git private init')
        self.assert_error(self.invoke('init', '-s', str(self.store), success=False), 'Store belongs to another worktree; --rebind requires the old path to be absent')
        self.invoke('init', '-r', '-s', str(self.store))
        self.assertEqual(self.invoke('status').stdout, '')
        self.assertEqual(self.git('config', '--local', 'private.worktree', private=True).strip(), str(moved))

    def test_store_and_manifest_collisions_fail_without_overwriting(self) -> None:
        self.write(MANIFEST, 'preexisting\n')
        self.assert_error(self.invoke('init', '-s', str(self.store), success=False), f'Refusing to overwrite existing {MANIFEST}')
        self.assertEqual((self.project / MANIFEST).read_text(), 'preexisting\n')
        self.assert_error(self.invoke('init', '-s', str(self.project / 'store.git'), success=False), 'Private store must be outside the public worktree and Git metadata')

    def test_new_public_repository_at_same_path_cannot_reuse_old_store(self) -> None:
        self.invoke('init')
        old_store = Project.discover().store().path
        old_binding = run(['git', f'--git-dir={old_store}', 'config', '--local', '--get', 'private.publicId'], capture_output=True).stdout
        rmtree(self.project / '.git')
        (self.project / MANIFEST).unlink()
        self.git('init', '--quiet')
        self.git('add', '--', 'src.txt')
        self.git('commit', '--quiet', '-m', 'Different public repository')
        self.assert_error(self.invoke('init', '-s', str(old_store), success=False), 'Private store belongs to a different public repository; attach an unbound clone of the private history explicitly')
        self.invoke('init')
        new_store = Project.discover().store().path
        self.assertNotEqual(new_store, old_store)
        self.assertEqual(run(['git', f'--git-dir={old_store}', 'config', '--local', '--get', 'private.publicId'], capture_output=True).stdout, old_binding)

    def test_empty_xdg_data_home_uses_home_fallback(self) -> None:
        with patch.dict(environ, {'XDG_DATA_HOME': ''}):
            self.invoke('init')
        self.assertEqual(Project.discover().store().path.parent, self.home / '.local/share/git-private')

    def test_bootstrap_preserves_global_hooks_and_does_not_execute_tracked_hooks(self) -> None:
        hooks = self.base / 'hooks'
        hooks.mkdir()
        self.git('config', '--global', 'core.hooksPath', str(hooks))
        self.write('hooks/post-checkout', '#!/bin/sh\ntouch TRACKED_HOOK_EXECUTED\n')
        (self.project / 'hooks/post-checkout').chmod(0o755)
        self.git('add', '--', 'hooks/post-checkout')
        self.git('commit', '--quiet', '-m', 'Tracked hook file')
        self.clone_pair()
        self.assertEqual(self.git('config', '--get', 'core.hooksPath', private=True).strip(), str(hooks))
        self.assertEqual(self.git('config', '--get', 'core.hooksPath').strip(), str(hooks))
        self.assertEqual((self.project / 'TRACKED_HOOK_EXECUTED').exists(), False)
        self.invoke('materialize')
        (hooks / 'pre-commit').write_text('#!/bin/sh\nprintf hook-ran > "$GIT_DIR/hook-ran"\n')
        (hooks / 'pre-commit').chmod(0o755)
        self.write('.envrc', 'export CONFIG_REF=new\n')
        self.invoke('add', '--', '.envrc')
        self.invoke('commit', '-m', 'Hooks retained')
        self.assertEqual((self.store / 'hook-ran').read_text(), 'hook-ran')

    def intercepted_push(self, response: object, returncode: int = 0):
        calls = []

        def intercepted(
            args: list[str],
            cwd: Path,
            data: bytes | None = None,
            check: bool = True,
            literal_paths: bool = True,
        ) -> CompletedProcess:
            if args[0] == 'gh':
                calls.append(args)
                stdout = dumps(response).encode() if response is not None else b'not json'
                return CompletedProcess(args, returncode, stdout, b'visibility error')
            if 'push' in args:
                calls.append(args)
                return CompletedProcess(args, 0, b'', b'fixture push\n')
            return execute(args, cwd, data, check, literal_paths)

        return calls, patch('git_helpers.private.execute', side_effect=intercepted)

    def test_push_verifies_private_github_and_uploads_explicit_head_only(self) -> None:
        self.commit_private()
        self.invoke('remote', 'private', 'git@github.com:example/config.git')
        calls, intercept = self.intercepted_push({'isPrivate': True, 'nameWithOwner': 'example/config'})
        with intercept:
            self.invoke('push')
        self.assertEqual(calls, [
            ['gh', 'repo', 'view', 'https://github.com/example/config', '--json', 'isPrivate,nameWithOwner'],
            ['git', f'--git-dir={self.store}', f'--work-tree={self.project}', '-c', 'push.followTags=false', '-c', 'remote.private.mirror=false', 'push', '--no-follow-tags', '--recurse-submodules=no', '--', 'private', 'HEAD:refs/heads/main'],
        ])

    def test_push_refuses_public_unknown_mismatched_or_unauthenticated_github(self) -> None:
        self.commit_private()
        self.invoke('remote', '-t', 'private', 'https://github.com/example/config.git')
        cases = [
            ({'isPrivate': False, 'nameWithOwner': 'example/config'}, 0, 'Refusing push: GitHub destination is not verified private'),
            ({'isPrivate': None, 'nameWithOwner': 'example/config'}, 0, 'Refusing push: GitHub destination is not verified private'),
            ({'isPrivate': True, 'nameWithOwner': 'other/config'}, 0, 'Refusing push: GitHub destination is not verified private'),
            (None, 0, 'Cannot verify GitHub visibility: invalid response'),
            ({}, 1, 'Cannot verify GitHub visibility; check authentication and repository access'),
        ]
        for response, code, message in cases:
            with self.subTest(response=response, code=code):
                calls, intercept = self.intercepted_push(response, code)
                with intercept:
                    self.assert_error(self.invoke('push', success=False), message)
                self.assertEqual(calls, [['gh', 'repo', 'view', 'https://github.com/example/config', '--json', 'isPrivate,nameWithOwner']])

    def test_non_github_push_requires_exact_explicit_trust(self) -> None:
        self.commit_private()
        url = 'ssh://backup.example.invalid/config.git'
        self.invoke('remote', 'private', url)
        calls, intercept = self.intercepted_push({})
        with intercept:
            self.assert_error(self.invoke('push', success=False), 'Non-GitHub destination requires an exact explicit remote --trust-private choice')
            self.assertEqual(calls, [])
            self.invoke('remote', '-t', 'private', url)
            self.invoke('push')
        self.assertEqual(calls, [[
            'git', f'--git-dir={self.store}', f'--work-tree={self.project}', '-c', 'push.followTags=false', '-c', 'remote.private.mirror=false', 'push', '--no-follow-tags', '--recurse-submodules=no', '--', 'private', 'HEAD:refs/heads/main',
        ]])
        self.git('config', '--local', 'remote.private.pushurl', 'ssh://elsewhere.example.invalid/config.git', private=True)
        calls, intercept = self.intercepted_push({})
        with intercept:
            self.assert_error(self.invoke('push', success=False), 'Non-GitHub destination requires an exact explicit remote --trust-private choice')
        self.assertEqual(calls, [])

    def test_push_checks_effective_pushurl_and_refuses_multiple_destinations(self) -> None:
        self.commit_private()
        self.invoke('remote', 'private', 'git@github.com:example/config.git')
        self.git('config', '--local', 'remote.private.pushurl', 'https://github.com/example/public.git', private=True)
        calls, intercept = self.intercepted_push({'isPrivate': False, 'nameWithOwner': 'example/public'})
        with intercept:
            self.assert_error(self.invoke('push', success=False), 'Refusing push: GitHub destination is not verified private')
        self.assertEqual(calls, [['gh', 'repo', 'view', 'https://github.com/example/public', '--json', 'isPrivate,nameWithOwner']])
        self.git('config', '--local', '--add', 'remote.private.pushurl', 'https://github.com/example/config.git', private=True)
        self.assert_error(self.invoke('push', success=False), 'Push requires exactly one supported destination')

    def test_push_applies_url_rewrites_once_and_overrides_mirror_settings(self) -> None:
        self.commit_private()
        self.invoke('remote', 'private', 'ssh://alias.example/config.git')
        self.git('config', '--local', 'url.https://github.com/example/config.git.insteadOf', 'ssh://alias.example/config.git', private=True)
        self.git('config', '--local', 'url.https://github.com/example/public.git.insteadOf', 'https://github.com/example/config.git', private=True)
        self.git('config', '--local', 'remote.private.mirror', 'true', private=True)
        calls, intercept = self.intercepted_push({'isPrivate': True, 'nameWithOwner': 'example/config'})
        with intercept:
            self.invoke('push')
        self.assertEqual(calls, [
            ['gh', 'repo', 'view', 'https://github.com/example/config', '--json', 'isPrivate,nameWithOwner'],
            ['git', f'--git-dir={self.store}', f'--work-tree={self.project}', '-c', 'push.followTags=false', '-c', 'remote.private.mirror=false', 'push', '--no-follow-tags', '--recurse-submodules=no', '--', 'private', 'HEAD:refs/heads/main'],
        ])

    def test_unsupported_destinations_and_implicit_uploads_are_rejected(self) -> None:
        calls, intercept = self.intercepted_push({})
        with intercept:
            self.commit_private()
            self.invoke('status')
            self.invoke('diff')
            self.invoke('log')
            self.invoke('show')
            self.assert_error(self.invoke('remote', '-t', 'private', 'ext::arbitrary-command', success=False), 'Unsupported remote name or destination (use HTTPS, SSH, or an absolute local path)')
            self.assert_error(self.invoke('remote', '-t', 'private', 'https://github.com:invalid/example/config', success=False), 'Unsupported remote name or destination (use HTTPS, SSH, or an absolute local path)')
        self.assertEqual(calls, [])

    def test_existing_command_discovery_shell_suite(self) -> None:
        legacy = self.base / 'legacy'
        (legacy / 'test').mkdir(parents=True)
        cleanup = legacy / 'test/clean-test-files'
        copyfile(ROOT / 'test/clean-test-files', cleanup)
        cleanup.chmod(0o755)
        scratch = self.base / 'shell-scratch'
        scratch.mkdir()
        self.git('config', '--global', 'alias.root', 'rev-parse --show-toplevel')
        self.assertEqual(run(['git', 'init', '--quiet', str(legacy)], capture_output=True).returncode, 0)
        result = run(
            ['bash', str(ROOT / 'test/help/command-exists-test')],
            cwd=legacy,
            env={**environ, 'GIT_HELPERS_HOME': str(ROOT), 'TMPDIR': str(scratch), 'PATH': f'{ROOT / "help"}:{ROOT / "private"}:{environ["PATH"]}'},
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())
        discovery = run([str(ROOT / 'help/git-command-exists'), 'private'], env={**environ, 'PATH': f'{ROOT / "private"}:{environ["PATH"]}'}, capture_output=True)
        self.assertEqual((discovery.returncode, discovery.stdout, discovery.stderr), (0, b'', b''))

    def test_path_prints_the_store_git_directory(self) -> None:
        self.initialize()
        self.assertEqual(self.invoke('path').stdout, f'{self.store}\n')

    def test_remote_without_arguments_lists_remotes(self) -> None:
        self.initialize()
        self.assertEqual(self.invoke('remote').stdout, '')
        destination = self.base / 'destination.git'
        self.assertEqual(run(['git', 'init', '--quiet', '--bare', str(destination)], capture_output=True).returncode, 0)
        self.invoke('remote', 'backup', str(destination))
        self.assertEqual(self.invoke('remote').stdout.splitlines(), [
            f'backup\t{destination} (fetch)',
            f'backup\t{destination} (push)',
        ])
        self.assert_error(self.invoke('remote', '-t', success=False), '--trust-private requires NAME and URL')
        self.assert_error(self.invoke('remote', 'backup', success=False), 'Provide NAME and URL to register a remote, or neither to list them')

    def test_exec_runs_git_against_the_store_ignoring_inherited_selectors(self) -> None:
        self.commit_private()
        result = run(
            [executable, '-c', f'import sys; sys.path.insert(0, {str(ROOT)!r}); from git_helpers.private import main; main()', 'exec', 'ls-files'],
            cwd=self.project,
            env={**environ, 'GIT_DIR': str(self.base / 'nonexistent.git')},
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(result.stdout.decode().splitlines(), ['.envrc', MANIFEST, 'deploy/config.json'])

    def test_exec_refuses_push(self) -> None:
        self.commit_private()
        self.assert_error(self.invoke('exec', 'push', 'backup', success=False), 'Use git private push, which verifies the destination is private')

    def test_commit_uses_the_public_worktrees_resolved_identity(self) -> None:
        self.drop_identity_environment()
        # The public worktree resolves an identity (e.g. via includeIf or its
        # worktree config) that differs from the global default, which is all
        # the store's own resolution would see.
        self.git('config', 'user.name', 'Org User')
        self.git('config', 'user.email', 'org@example.invalid')
        self.commit_private()
        self.assertEqual(self.identities(), ['Org User <org@example.invalid>'] * 2)
        # A store-local identity wins over the injected public one, per key.
        self.git('config', 'user.email', 'store@example.invalid', private=True)
        self.write('.envrc', 'export CONFIG_REF=updated\n')
        self.invoke('add', '--', '.envrc')
        self.invoke('commit', '-m', 'Updated fixture')
        self.assertEqual(self.identities(), ['Org User <store@example.invalid>'] * 2)

    def test_commit_uses_an_identity_the_stores_config_includes(self) -> None:
        self.drop_identity_environment()
        self.git('config', 'user.name', 'Org User')
        self.git('config', 'user.email', 'org@example.invalid')
        self.enroll()
        included = self.base / 'identity.config'
        included.write_text('[user]\n email = included@example.invalid\n')
        self.git('config', 'include.path', str(included), private=True)
        self.invoke('commit', '-m', 'Fixture configuration')
        self.assertEqual(self.identities(), ['Org User <included@example.invalid>'] * 2)

    def test_toggle_keeps_the_stores_own_identity(self) -> None:
        self.drop_identity_environment()
        self.git('config', 'user.name', 'Org User')
        self.git('config', 'user.email', 'org@example.invalid')
        self.initialize()
        included = self.base / 'identity.config'
        included.write_text('[user]\n name = Included User\n')
        self.git('config', 'include.path', str(included), private=True)
        self.git('config', 'user.email', 'store@example.invalid', private=True)
        self.assertEqual(self.shell('gprt 2>/dev/null; ident; variables; gprt 2>/dev/null; stored'), [
            'Included User <store@example.invalid>',
            'Included User <store@example.invalid>',
            'user.email store@example.invalid',
        ])

    def test_toggle_supplies_the_public_identity_to_the_toggled_shell_only(self) -> None:
        self.drop_identity_environment()
        self.git('config', 'user.name', 'Org User')
        self.git('config', 'user.email', 'org@example.invalid')
        self.initialize()
        self.assertEqual(self.shell('''
gprt 2>/dev/null; ident; variables; stored
gprt 2>/dev/null; variables
git config user.email moved@example.invalid
gprt 2>/dev/null; ident
cd ..; __gprt_auto_off 2>/dev/null; variables; stored
'''), [
            'Org User <org@example.invalid>',
            'Org User <org@example.invalid>',
            'GIT_AUTHOR_EMAIL=org@example.invalid',
            'GIT_AUTHOR_NAME=Org User',
            'GIT_COMMITTER_EMAIL=org@example.invalid',
            'GIT_COMMITTER_NAME=Org User',
            'no stored identity',
            'Org User <moved@example.invalid>',
            'Org User <moved@example.invalid>',
            'no stored identity',
        ])

    def test_toggle_leaves_identity_variables_it_did_not_set(self) -> None:
        self.drop_identity_environment()
        self.git('config', 'user.name', 'Org User')
        self.git('config', 'user.email', 'org@example.invalid')
        self.initialize()
        self.assertEqual(self.shell('''
export GIT_AUTHOR_EMAIL=env@example.invalid
gprt 2>/dev/null; ident
gprt 2>/dev/null; variables
'''), [
            'Org User <env@example.invalid>',
            'Org User <org@example.invalid>',
            'GIT_AUTHOR_EMAIL=env@example.invalid',
        ])


if __name__ == '__main__':
    main()
