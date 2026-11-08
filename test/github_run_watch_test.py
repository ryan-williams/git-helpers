"""Repository selection for `ghws`, with real Git config and a local gh stub."""

from json import loads
from os import environ
from pathlib import Path
from re import sub
from subprocess import run
from sys import executable
from tempfile import TemporaryDirectory
from unittest import TestCase, main


ROOT = Path(__file__).resolve().parents[1]


class GithubRunWatchTest(TestCase):
    def setUp(self) -> None:
        scratch = ROOT / 'tmp'
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(prefix='ghws-test-', dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.calls = self.root / 'calls.jsonl'
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        templates = self.root / 'templates'
        templates.mkdir()
        self.env = {
            **{k: v for k, v in environ.items() if not k.startswith('GIT_') and k != 'GH_REPO'},
            'HOME': str(self.root), 'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TEMPLATE_DIR': str(templates),
            'PATH': f'{bin_dir}:{environ["PATH"]}', 'WATCH_CALLS': str(self.calls),
        }
        gh = bin_dir / 'gh'
        gh.write_text(f'#!{executable}\n' + '''from json import dumps
from os import environ
from sys import argv
with open(environ['WATCH_CALLS'], 'a') as stream:
    stream.write(dumps(argv[1:]) + '\\n')
if argv[1:3] == ['run', 'list']:
    print('999')
elif argv[1:3] == ['run', 'view']:
    print('CI\\tcompleted\\tsuccess')
else:
    raise SystemExit('Unexpected gh command')
''')
        gh.chmod(0o755)
        self.git('init', '--quiet', '--initial-branch=work')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.com', 'commit', '--allow-empty', '--quiet', '-m', 'Fixture')
        self.sha = self.git('rev-parse', 'HEAD').strip()
        self.git('remote', 'add', 'h', 'git@github.com:upstream/project.git')
        self.git('remote', 'add', 'f', 'https://github.com/fork/project.git')
        self.git('config', 'branch.work.remote', 'h')

    def git(self, *args: str) -> str:
        result = run(['git', *args], cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_watches(
        self,
        expected_repo: str | None,
        args: tuple[str, ...] = (),
        numeric: bool = False,
    ) -> None:
        result = run(
            ['bash', str(ROOT / 'github/github-run-watch'), *args, '999' if numeric else 'HEAD'],
            cwd=self.root, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sub(r'\(\d+s\)', '(<duration>)', result.stdout), 'CI #999: completed → success (<duration>)\n')
        self.assertEqual(result.stderr, '')
        repo_args = ['-R', expected_repo] if expected_repo else []
        expected = [] if numeric else [[
            'run', 'list', *repo_args, '-L', '30', '--json', 'databaseId,headSha',
            '-q', f'.[] | select(.headSha == "{self.sha}") | .databaseId',
        ]]
        expected.append([
            'run', 'view', *repo_args, '999', '--json', 'status,conclusion,workflowName',
            '-q', '[.workflowName, .status, .conclusion // ""] | join("\\t")',
        ])
        self.assertEqual([loads(line) for line in self.calls.read_text().splitlines()], expected)

    def test_tracking_remote_fallback(self) -> None:
        self.assert_watches('upstream/project')

    def test_push_default_overrides_tracking_remote(self) -> None:
        self.git('config', 'remote.pushDefault', 'f')
        self.assert_watches('fork/project')

    def test_branch_push_remote_overrides_push_default(self) -> None:
        self.git('config', 'remote.pushDefault', 'h')
        self.git('config', 'branch.work.pushRemote', 'f')
        self.assert_watches('fork/project')

    def test_separate_push_url_is_used(self) -> None:
        self.git('remote', 'set-url', '--push', 'h', 'git@github.com:fork/project.git')
        self.assert_watches('fork/project')

    def test_direct_url_upstream(self) -> None:
        self.git('config', 'branch.work.remote', 'git@github.com:contributor/project.git')
        self.assert_watches('contributor/project')

    def test_direct_url_push_remote(self) -> None:
        self.git('config', 'branch.work.pushRemote', 'https://github.com/contributor/project.git')
        self.assert_watches('contributor/project')

    def test_explicit_repo_overrides_push_remote(self) -> None:
        self.git('config', 'branch.work.pushRemote', 'f')
        self.assert_watches('explicit/project', ('-R', 'explicit/project'))

    def test_environment_repo_overrides_push_remote(self) -> None:
        self.env['GH_REPO'] = 'explicit/project'
        self.git('config', 'branch.work.pushRemote', 'f')
        self.assert_watches(None)

    def test_gh_default_overrides_push_remote(self) -> None:
        self.git('config', 'remote.h.gh-resolved', 'base')
        self.git('config', 'branch.work.pushRemote', 'f')
        self.assert_watches(None)

    def test_non_github_remote_keeps_gh_resolution(self) -> None:
        self.git('remote', 'set-url', 'h', 'git@gitlab.com:upstream/project.git')
        self.assert_watches(None)

    def test_github_lookalike_host_is_not_github(self) -> None:
        self.git('remote', 'set-url', 'h', 'git@notgithub.com:upstream/project.git')
        self.assert_watches(None)

    def test_ssh_url_and_numeric_run_id(self) -> None:
        self.git('remote', 'set-url', 'h', 'ssh://git@github.com/upstream/project.git')
        self.assert_watches('upstream/project', numeric=True)


if __name__ == '__main__':
    main()
