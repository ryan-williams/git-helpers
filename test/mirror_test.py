"""Integration tests: real pushes through the installed hook, between disposable local repositories.

The remotes have GitHub URLs. A stand-in for ssh serves `example/<name>` from a local bare repository, and
a stand-in for gh answers the visibility check, so nothing here uses the network.
"""

from os import close, environ, openpty, write
from pathlib import Path
from subprocess import PIPE, CompletedProcess, Popen, run
from sys import executable
from tempfile import TemporaryDirectory
from unittest import TestCase, main

from git_helpers.mirror import HOOK
from git_helpers.private import SELECTORS


ROOT = Path(__file__).resolve().parents[1]
SITE = 'git@github.com:example/site.git'
SITE_DEV = 'git@github.com:example/site-dev.git'
REFUSED = 'Error: Not pushing to example/site, which is public: '

SSH = r'''#!/bin/sh
# `ssh -G -- <host>`: resolve a Host alias, as ~/.ssh/config would
if [ "$1" = -G ]; then
  if [ "$3" = work.github.com ]; then echo 'hostname github.com'; else echo "hostname $3"; fi
  exit
fi
for command; do :; done
repo="$(printf %s "${command#* }" | tr -d "'" | sed 's#^/##; s#\.git$##' | tr A-Z a-z)"
[ -d "$SERVER/$repo.git" ] || { echo "ERROR: Repository not found." >&2; exit 1; }
exec "${command%% *}" "$SERVER/$repo.git"
'''
GH = r'''#!/bin/sh
echo "$*" >> "$SERVER/gh.log"
repo="${3#https://github.com/}"
case "$1 $2" in
  'repo view')
    [ -f "$SERVER/$repo.visibility" ] || exit 1
    cat "$SERVER/$repo.visibility" ;;
  'repo create')
    git init --quiet --bare --initial-branch=main "$SERVER/$repo.git"
    printf '{"isPrivate": true, "nameWithOwner": "%s"}' "$repo" > "$SERVER/$repo.visibility" ;;
esac
'''
# The wrapper's shebang is `uv run --script <wrapper>`
UV = f'#!/bin/sh\nshift 2\nexec {executable} "$@"\n'


class MirrorTest(TestCase):
    def setUp(self) -> None:
        scratch = ROOT / 'tmp'
        scratch.mkdir(exist_ok=True)
        directory = TemporaryDirectory(prefix='mirror-test-', dir=scratch)
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.server = self.base / 'server'
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        for name, text in (('ssh', SSH), ('gh', GH), ('uv', UV)):
            file = self.bin / name
            file.write_text(text)
            file.chmod(0o755)
        self.global_config = self.base / 'global.config'
        self.global_config.write_text('[user]\n name = Test User\n email = test@example.com\n[init]\n defaultBranch = main\n')
        templates = self.base / 'templates'
        templates.mkdir()
        self.env = {
            **{k: v for k, v in environ.items() if k not in SELECTORS and not k.startswith('GIT_')},
            'HOME': str(self.base), 'PATH': f'{self.bin}:{environ["PATH"]}', 'SERVER': str(self.server),
            'XDG_DATA_HOME': str(self.base / 'data'), 'XDG_CONFIG_HOME': str(self.base / 'config'),
            'GIT_CONFIG_GLOBAL': str(self.global_config), 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TEMPLATE_DIR': str(templates),
        }
        self.serve('site', private=False)
        self.serve('site-dev', private=True)
        self.work = self.base / 'work'
        self.git('init', '--quiet', str(self.work), cwd=self.base)
        self.hook = self.work / '.git/hooks/pre-push'
        self.git('remote', 'add', 'd', SITE_DEV)
        self.git('remote', 'add', 'c', SITE)
        self.first = self.commit('First')
        self.git('push', '--quiet', 'd', 'main')
        self.git('push', '--quiet', 'c', 'main')

    def serve(self, name: str, private: bool) -> None:
        self.git('init', '--quiet', '--bare', str(self.server / f'example/{name}.git'), cwd=self.base)
        self.visibility(name, private)

    def visibility(self, name: str, private: bool) -> None:
        (self.server / f'example/{name}.visibility').write_text(f'{{"isPrivate": {str(private).lower()}, "nameWithOwner": "example/{name}"}}')

    def execute(self, *args: str, cwd: Path | None = None, data: str = '', env: dict[str, str] = {}) -> CompletedProcess:
        return run(args, cwd=cwd or self.work, env={**self.env, **env}, input=data, capture_output=True, text=True)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = self.execute('git', *args, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def mirror(self, *args: str, cwd: Path | None = None, env: dict[str, str] = {}) -> CompletedProcess:
        return self.execute(str(ROOT / 'mirror/git-mirror'), *args, cwd=cwd, env=env)

    def commit(self, message: str, file: str | None = None) -> str:
        if file:
            (self.work / file).write_text(f'{message}\n')
            self.git('add', '-f', '--', file)
        self.git('commit', '--quiet', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def init(self) -> None:
        self.assert_result(self.mirror('init', 'd', 'c'), self.initialized())

    def initialized(self) -> str:
        return f'example/site-dev (d, private) publishes main to example/site (c, public)\nGuard installed: {self.hook}\n'

    def land(self, message: str, file: str | None = None) -> str:
        """A commit on the private main."""
        sha = self.commit(message, file)
        self.git('push', '--quiet', 'd', 'main')
        return sha

    def public(self) -> dict[str, str]:
        lines = self.git('for-each-ref', '--format=%(refname) %(objectname)', cwd=self.server / 'example/site.git').splitlines()
        return dict(line.split(' ') for line in lines)

    def assert_result(self, result: CompletedProcess, stdout: str, stderr: str = '', code: int = 0) -> None:
        self.assertEqual((result.stdout, result.stderr, result.returncode), (stdout, stderr, code))

    def assert_refused(self, reason: str, *push: str, options: tuple[str, ...] = ()) -> None:
        """Pushing fails with exactly this reason, forced or not, by remote name and by URL, and changes nothing."""
        before = self.public()
        for destination in ('c', SITE, 'ssh://git@github.com/Example/Site', 'git@work.github.com:example/site.git'):
            for flags in ((), ('-f',)):
                with self.subTest(destination=destination, flags=flags):
                    result = self.execute('git', *options, 'push', *flags, destination, *push)
                    error = [line for line in result.stderr.splitlines() if not line.startswith('error: failed to push some refs')]
                    self.assertEqual((error, result.returncode), ([f'{REFUSED}{reason}'], 1))
                    self.assertEqual(self.public(), before)

    # Publishing

    def test_publish_fast_forwards_the_public_main_to_the_same_commits(self) -> None:
        self.init()
        second, third = self.land('Second'), self.land('Third')
        listing = f'2 commits to publish to example/site:\n  {third[:7]} Third <test@example.com>\n  {second[:7]} Second <test@example.com>\n'
        self.assert_result(self.mirror('publish', '-n'), listing)
        self.assertEqual(self.public(), {'refs/heads/main': self.first})
        self.assert_result(self.mirror('publish'), listing, 'Error: Publishing needs confirmation, and this is not a terminal; -y publishes without asking\n', 1)
        self.assertEqual(self.public(), {'refs/heads/main': self.first})
        self.assert_result(self.mirror('publish', '-y'), f"{listing}Published: example/site's main is at {third[:7]}\n")
        self.assertEqual(self.public(), {'refs/heads/main': third})
        self.assert_result(self.mirror('publish', '-y'), f"Nothing to publish: example/site's main is already at {third[:7]}\n")

    def test_publish_asks_on_a_terminal(self) -> None:
        self.init()
        second = self.land('Second')
        listing = f'1 commit to publish to example/site:\n  {second[:7]} Second <test@example.com>\nMake these public? [y/N]: '
        for answer, output, code, published in (
            ('n', 'Aborted!\n', 1, self.first),
            ('y', f"Published: example/site's main is at {second[:7]}\n", 0, second),
        ):
            with self.subTest(answer=answer):
                ours, theirs = openpty()
                process = Popen([str(ROOT / 'mirror/git-mirror'), 'publish'], cwd=self.work, env=self.env, stdin=theirs, stdout=PIPE, stderr=PIPE, text=True)
                close(theirs)
                write(ours, f'{answer}\n'.encode())
                stdout, stderr = process.communicate()
                close(ours)
                self.assertEqual((stdout + stderr, process.returncode), (listing + output, code))
                self.assertEqual(self.public(), {'refs/heads/main': published})

    def test_publish_uses_the_private_remotes_current_main(self) -> None:
        self.init()
        other = self.base / 'other'
        self.git('clone', '--quiet', SITE_DEV, str(other), cwd=self.base)
        self.git('commit', '--quiet', '--allow-empty', '-m', 'Elsewhere', cwd=other)
        self.git('push', '--quiet', 'origin', 'main', cwd=other)
        sha = self.git('rev-parse', 'HEAD', cwd=other)
        self.commit('Local only')
        self.assert_result(
            self.mirror('publish', '-y'),
            f"1 commit to publish to example/site:\n  {sha[:7]} Elsewhere <test@example.com>\nPublished: example/site's main is at {sha[:7]}\n",
        )
        self.assertEqual(self.public(), {'refs/heads/main': sha})

    def test_publish_refuses_diverged_histories(self) -> None:
        self.init()
        ours = self.land('Ours')
        self.git('checkout', '--quiet', '--detach', self.first)
        theirs = self.commit('Theirs')
        self.git('push', '--quiet', '--no-verify', 'c', 'HEAD:main')
        self.git('checkout', '--quiet', 'main')
        self.assert_result(self.mirror('publish', '-y'), '', f"{REFUSED}{ours[:7]} isn't a fast-forward of its main ({theirs[:7]})\n", 1)
        self.assertEqual(self.public(), {'refs/heads/main': theirs})
        self.assert_result(self.mirror('status'), (
            f'private: example/site-dev (d) main at {ours[:7]}\npublic: example/site (c) main at {theirs[:7]}\n'
            f'1 commit to publish:\n  {ours[:7]} Ours <test@example.com>\n'
            f"1 commit on c's main but not d's (diverged):\n  {theirs[:7]} Theirs <test@example.com>\nGuard: active\n"
        ))

    def test_first_publish_to_an_empty_public_repository(self) -> None:
        self.git('update-ref', '-d', 'refs/heads/main', cwd=self.server / 'example/site.git')
        self.init()
        self.assert_result(
            self.mirror('publish', '-y'),
            f"1 commit to publish to example/site:\n  {self.first[:7]} First <test@example.com>\nPublished: example/site's main is at {self.first[:7]}\n",
        )
        self.assertEqual(self.public(), {'refs/heads/main': self.first})

    def test_a_branch_at_an_unpublished_main_does_not_block_publishing(self) -> None:
        self.init()
        second = self.land('Second')
        self.git('push', '--quiet', 'd', 'main:new-idea')
        self.git('branch', 'new-idea')
        self.git('push', '--quiet', 'c', 'main')
        self.assertEqual(self.public(), {'refs/heads/main': second})

    # The guard

    def test_guard_refuses_other_branches(self) -> None:
        self.init()
        self.git('branch', 'idea')
        self.assert_refused("refs/heads/idea isn't main", 'idea')
        self.assert_refused("refs/notes/x isn't main", 'main:refs/notes/x')

    def test_guard_refuses_deletion(self) -> None:
        self.init()
        self.assert_refused('that would delete refs/heads/main', ':main')

    def test_guard_refuses_commits_not_on_the_private_main(self) -> None:
        self.init()
        sha = self.commit('Unlanded')
        reason = f"{sha[:7]} isn't on d's main; push it there first"
        self.assert_refused(reason, 'main')
        # Neither a private branch nor a tracking ref that claims otherwise counts
        self.git('push', '--quiet', 'd', 'main:idea')
        self.git('update-ref', 'refs/remotes/d/main', sha)
        self.assert_refused(reason, 'main')

    def test_guard_refuses_a_rewind(self) -> None:
        self.init()
        second = self.land('Second')
        self.git('push', '--quiet', 'c', 'main')
        before = self.public()
        result = self.execute('git', 'push', '-f', 'c', f'{self.first}:main')
        self.assertEqual(result.stderr.splitlines()[0], f"{REFUSED}{self.first[:7]} isn't a fast-forward of its main ({second[:7]})")
        self.assertEqual((self.public(), result.returncode), (before, 1))

    def test_guard_refuses_merge_commits(self) -> None:
        self.init()
        self.git('checkout', '--quiet', '-b', 'idea')
        self.commit('Idea')
        self.git('checkout', '--quiet', 'main')
        self.git('merge', '--quiet', '--no-ff', '-m', 'Merge idea', 'idea')
        self.land('After')
        merge = self.git('rev-parse', 'HEAD~1')
        self.assert_refused(f"merge commits carry a branch's own history: {merge[:7]}", 'main')

    def test_guard_refuses_files_kept_in_git_private(self) -> None:
        self.init()
        (self.work / 'plan.md').write_text('private\n')
        for args in (('init',), ('add', '--', 'plan.md')):
            self.assertEqual(self.execute(str(ROOT / 'private/git-private'), *args).returncode, 0)
        # Enrolled, not yet committed; then committed and gone again, which still publishes it
        added = self.land('Leak', 'plan.md')
        self.assert_refused(f'files kept in git private: plan.md in {added[:7]}', 'main')
        self.git('rm', '--quiet', '--cached', 'plan.md')
        self.git('commit', '--quiet', '-m', 'Unleak')
        self.git('push', '--quiet', 'd', 'main')
        removed = self.git('rev-parse', 'HEAD')
        self.assert_refused(f'files kept in git private: plan.md in {removed[:7]}, plan.md in {added[:7]}', 'main')
        store = Path(self.git('config', '--get-regexp', r'^private\.store').split(' ', 1)[1])
        key = self.git('config', '--name-only', '--get-regexp', r'^private\.store')
        store.rename(f'{store}.moved')
        result = self.execute('git', 'push', 'c', 'main')
        self.assertEqual(result.stderr.splitlines()[0], (
            f"Error: Can't read the git private store {store}, so can't tell which files are private "
            f'(if it is gone for good: git config --local --unset {key})'
        ))
        self.assertEqual(self.public(), {'refs/heads/main': self.first})

    def test_tags_need_permission_and_an_already_public_commit(self) -> None:
        self.init()
        allow = ('-c', 'mirror.tags=true')
        self.git('tag', '-a', '-m', 'Version 1', 'v1')
        self.assert_refused('refs/tags/v1 is a tag; to allow it, use git -c mirror.tags=true push', 'v1')
        self.land('Second')
        self.git('tag', 'v2')
        self.assert_refused("refs/tags/v2 isn't on a commit that is already public", 'v2', options=allow)
        self.git(*allow, 'push', '--quiet', 'c', 'v1')
        self.assertEqual(self.public(), {'refs/heads/main': self.first, 'refs/tags/v1': self.git('rev-parse', 'v1')})
        self.git('tag', '-f', 'v1', self.first)
        result = self.execute('git', *allow, 'push', '-f', 'c', 'v1')
        self.assertEqual(result.stderr.splitlines()[0], f'{REFUSED}refs/tags/v1 already exists there, and a published tag must not move')
        self.assert_refused('that would delete refs/tags/v1', ':v1', options=allow)

    def test_guard_fails_closed_when_the_private_main_cannot_be_read(self) -> None:
        self.init()
        second = self.land('Second')
        self.git('update-ref', '-d', 'refs/heads/main', cwd=self.server / 'example/site-dev.git')
        self.assert_refused('d has no main', 'main')
        self.assert_result(self.mirror('publish', '-y'), '', f'{REFUSED}d has no main\n', 1)
        (self.server / 'example/site-dev.git').rename(self.server / 'gone.git')
        unreadable = "Error: Can't read d (example/site-dev): ERROR: Repository not found."
        self.assertEqual(self.execute('git', 'push', 'c', 'main').stderr.splitlines()[0], unreadable)
        self.assertEqual(self.mirror('publish', '-y').stderr.splitlines()[0], unreadable)
        self.git('config', '--unset', 'mirror.public')
        result = self.execute('git', 'push', 'c', 'main')
        self.assertEqual(result.stderr.splitlines()[0], 'Error: No mirror is configured here; run git mirror init PRIVATE PUBLIC')
        self.assertEqual(self.public(), {'refs/heads/main': self.first})
        self.assertEqual(self.git('rev-parse', 'main'), second)

    def test_other_remotes_are_left_alone(self) -> None:
        self.init()
        self.serve('node', private=True)
        self.git('remote', 'add', 'e', 'git@github.com:example/node.git')
        sha = self.commit('Unlanded')
        self.git('push', '--quiet', 'e', 'main:anything')
        self.assertEqual(self.git('rev-parse', 'anything', cwd=self.server / 'example/node.git'), sha)

    def test_https_and_other_spellings_reach_the_same_repository(self) -> None:
        self.init()
        sha = self.commit('Unlanded')
        update = f'refs/heads/main {sha} refs/heads/main {self.first}\n'
        for url in ('https://github.com/example/site', 'https://token@GitHub.com/Example/site.git/', 'ssh://git@ssh.github.com:443/example/site.git', 'git://github.com//example/site.git'):
            with self.subTest(url=url):
                result = self.execute(str(self.hook), url, url, data=update)
                self.assert_result(result, '', f"{REFUSED}{sha[:7]} isn't on d's main; push it there first\n", 1)
        for url in ('https://github.com/example/site-dev', 'https://gitlab.com/example/site.git', 'https://github.com/other/site.git'):
            with self.subTest(url=url):
                self.assert_result(self.execute(str(self.hook), url, url, data=update), '')

    def test_guard_follows_the_repository_not_the_working_directory(self) -> None:
        self.init()
        sha = self.commit('Unlanded')
        elsewhere = self.base / 'elsewhere'
        self.git('init', '--quiet', str(elsewhere), cwd=self.base)
        result = self.execute('git', f'--git-dir={self.work}/.git', 'push', 'c', 'main', cwd=elsewhere)
        self.assertEqual(result.stderr.splitlines()[0], f"{REFUSED}{sha[:7]} isn't on d's main; push it there first")
        self.assertEqual(self.public(), {'refs/heads/main': self.first})

    # Setup

    def test_init_is_idempotent_and_makes_main_track_the_private_remote(self) -> None:
        self.git('config', 'branch.main.remote', 'c')
        self.git('config', 'branch.main.merge', 'refs/heads/main')
        self.git('config', 'remote.pushDefault', 'c')
        self.init()
        config = (self.work / '.git/config').read_bytes()
        self.assertEqual(self.hook.read_text(), HOOK)
        self.assertEqual(
            self.git('config', '--local', '--get-regexp', r'^(mirror|branch)\.').splitlines(),
            ['branch.main.remote d', 'branch.main.merge refs/heads/main', 'branch.main.pushremote d', 'mirror.private d', 'mirror.public c', 'mirror.branch main'],
        )
        self.init()
        self.assertEqual(((self.work / '.git/config').read_bytes(), self.hook.read_text()), (config, HOOK))
        self.commit('Second')
        self.git('push', '--quiet')
        self.assertEqual(self.public(), {'refs/heads/main': self.first})

    def test_init_refuses_without_changing_anything(self) -> None:
        def foreign() -> None:
            self.hook.parent.mkdir(exist_ok=True)
            self.hook.write_text('#!/bin/sh\nexit 0\n')

        cases = [
            ('foreign hook', foreign, ('d', 'c'), f"{self.hook} exists and isn't from git mirror; move it away first"),
            ('local core.hooksPath', lambda: self.git('config', 'core.hooksPath', '.husky/_'), ('d', 'c'), "This repository sets core.hooksPath (.husky/_), so Git wouldn't run a guard in its own hooks directory"),
            ('swapped', lambda: None, ('c', 'd'), 'example/site-dev is not verified public'),
            ('private is public', lambda: self.visibility('site-dev', private=False), ('d', 'c'), 'example/site-dev is not verified private'),
            ('missing remote', lambda: None, ('x', 'c'), 'No remote named x; -c creates example/site-dev on GitHub'),
            ('same repository', lambda: self.git('remote', 'add', 'c2', 'https://github.com/example/site'), ('c2', 'c'), 'c2 and c are the same repository'),
            ('not GitHub', lambda: self.git('remote', 'set-url', 'd', '/srv/site-dev'), ('d', 'c'), "Can't verify who can see /srv/site-dev: it isn't a GitHub repository"),
            ('two destinations', lambda: self.git('remote', 'set-url', '--push', 'c', 'git@github.com:example/other.git'), ('d', 'c'), 'Remote c must be one repository, for both fetch and push'),
        ]
        config = (self.work / '.git/config').read_bytes()
        for name, arrange, remotes, message in cases:
            with self.subTest(name):
                arrange()
                before = (self.work / '.git/config').read_bytes(), self.hook.read_text() if self.hook.exists() else None
                self.assert_result(self.mirror('init', *remotes), '', f'Error: {message}\n', 1)
                self.assertEqual(((self.work / '.git/config').read_bytes(), self.hook.read_text() if self.hook.exists() else None), before)
                (self.work / '.git/config').write_bytes(config)
                self.hook.unlink(missing_ok=True)
                self.visibility('site-dev', private=True)

    def test_init_refuses_a_conflicting_mirror(self) -> None:
        self.init()
        self.assert_result(self.mirror('init', 'c', 'd'), '', (
            'Error: A different mirror is configured here (private=d, public=c, branch=main); '
            'to replace it, first run git config --local --remove-section mirror\n'
        ), 1)

    def test_global_hooks_must_run_the_repositorys_own(self) -> None:
        hooks = self.base / 'hooks'
        hooks.mkdir()
        shared = hooks / 'pre-push'
        self.git('config', '--global', 'core.hooksPath', str(hooks))
        shared.write_text('#!/bin/sh\nexit 0\n')
        shared.chmod(0o755)
        problem = f"installed, but Git doesn't run it: core.hooksPath is {hooks}, whose pre-push doesn't call the repository's own hooks"
        self.assert_result(self.mirror('init', 'd', 'c'), '', f'Error: Guard {problem}\n', 1)
        self.assertEqual(self.mirror('status').stdout.splitlines()[-1], f'Guard: {problem}')
        shared.write_text('#!/bin/sh\nhook="$(git rev-parse --git-common-dir)/hooks/pre-push"\n[ ! -x "$hook" ] || exec "$hook" "$@"\n')
        self.init()
        self.git('branch', 'idea')
        self.assert_refused("refs/heads/idea isn't main", 'idea')

    def test_linked_worktrees_share_the_mirror(self) -> None:
        linked = self.work / 'wt/idea'
        self.git('worktree', 'add', '--quiet', '-b', 'idea', str(linked))
        self.assert_result(self.mirror('init', 'd', 'c', cwd=linked), self.initialized())
        for cwd in (self.work, linked):
            with self.subTest(cwd=cwd):
                result = self.execute('git', 'push', 'c', 'idea', cwd=cwd)
                self.assertEqual(result.stderr.splitlines()[0], f"{REFUSED}refs/heads/idea isn't main")
        self.assert_result(self.mirror('publish', '-y', cwd=linked), f"Nothing to publish: example/site's main is already at {self.first[:7]}\n")

    def test_commands_ignore_a_shell_toggled_into_git_private(self) -> None:
        self.init()
        env = {'GIT_DIR': str(self.base / 'nonexistent.git'), 'GIT_WORK_TREE': str(self.work)}
        self.assert_result(self.mirror('publish', '-n', env=env), f"Nothing to publish: example/site's main is already at {self.first[:7]}\n")

    def test_create_makes_the_private_repository_from_the_public_one(self) -> None:
        self.serve('blog', private=False)
        blog = self.base / 'blog'
        self.git('clone', '--quiet', '--origin', 'c', SITE, str(blog), cwd=self.base)
        self.git('remote', 'set-url', 'c', 'git@github.com:example/blog.git', cwd=blog)
        self.git('push', '--quiet', 'c', 'main', cwd=blog)
        (self.server / 'gh.log').unlink(missing_ok=True)
        self.assert_result(self.mirror('init', 'd', 'c', cwd=blog), '', 'Error: No remote named d; -c creates example/blog-dev on GitHub\n', 1)
        self.assertEqual((self.server / 'gh.log').exists(), False)
        self.assert_result(self.mirror('init', '-c', 'd', 'c', cwd=blog), (
            f'Created example/blog-dev\nexample/blog-dev (d, private) publishes main to example/blog (c, public)\nGuard installed: {blog}/.git/hooks/pre-push\n'
        ))
        self.assertEqual((self.server / 'gh.log').read_text().splitlines(), [
            'repo view https://github.com/example/blog --json isPrivate,nameWithOwner',
            'repo create example/blog-dev --private',
            'repo view https://github.com/example/blog-dev --json isPrivate,nameWithOwner',
        ])
        self.assertEqual(self.git('remote', 'get-url', 'd', cwd=blog), 'git@github.com:example/blog-dev.git')
        self.assertEqual(self.git('rev-parse', 'main', cwd=self.server / 'example/blog-dev.git'), self.first)

    def test_status_lists_other_public_refs(self) -> None:
        self.git('push', '--quiet', 'c', 'main:old-a', 'main:old-b')
        self.git('tag', '-a', '-m', 'Version 1', 'v1')
        self.git('push', '--quiet', 'c', 'v1')
        self.init()
        self.assert_result(self.mirror('status'), (
            f'private: example/site-dev (d) main at {self.first[:7]}\npublic: example/site (c) main at {self.first[:7]}\nNothing to publish\n'
            'Other public branches: old-a, old-b\nOther public tags: v1\nGuard: active\n'
        ))
        second = self.land('Second')
        self.hook.unlink()
        self.assert_result(self.mirror('status'), (
            f'private: example/site-dev (d) main at {second[:7]}\npublic: example/site (c) main at {self.first[:7]}\n'
            f'1 commit to publish:\n  {second[:7]} Second <test@example.com>\n'
            'Other public branches: old-a, old-b\nOther public tags: v1\nGuard: not installed; run git mirror init\n'
        ))


if __name__ == '__main__':
    main()
