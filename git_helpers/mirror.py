"""Work in a private repository; publish its `main` to a public one, as the same commits."""

import sys
from dataclasses import dataclass
from pathlib import Path
from re import fullmatch, match, sub
from shlex import quote
from subprocess import PIPE, run
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from click import ClickException, argument, confirm, echo, group, option

from git_helpers.private import MANIFEST, Project, Store, atomic_write, environment, execute, github_private, parse_manifest


GITHUB = {'github.com', 'ssh.github.com', 'www.github.com'}
SCRIPT = Path(__file__).resolve().parents[1] / 'mirror/git-mirror'
HOOK_MARK = '# Installed by `git mirror init`'
HOOK = f'''#!/bin/sh
{HOOK_MARK}: checks pushes to the public repository.
# `git mirror` sets GIT_MIRROR_PROBE to find out whether Git really runs this hook.
[ -z "$GIT_MIRROR_PROBE" ] || : > "$GIT_MIRROR_PROBE"
exec {quote(str(SCRIPT))} check "$@"
'''


def locate(url: str, root: Path) -> tuple[str, str]:
    """The (host, path) a Git URL reaches, however it's spelled; the host is empty for local repositories."""
    scp = None if '://' in url else match(r'(?:[^@/:]+@)?([^/:]+):(.*)', url)
    if scp:
        ssh, host, path = True, scp[1], scp[2]
    else:
        parsed = urlsplit(url)
        if parsed.scheme in ('', 'file'):
            local = root / Path(unquote(parsed.path) if parsed.scheme else url).expanduser()
            # Git's own lookup order for a local repository
            candidates = [local / '.git', local, Path(f'{local}.git/.git'), Path(f'{local}.git')]
            return '', str(next((p for p in candidates if p.is_dir()), local).resolve())
        ssh, host, path = 'ssh' in parsed.scheme, parsed.hostname or '', unquote(parsed.path)
    host = host.lower()
    if ssh and host not in GITHUB:
        # `Host` aliases in ~/.ssh/config can also lead to GitHub
        config = run(['ssh', '-G', '--', host], stdout=PIPE, stderr=PIPE).stdout.decode(errors='replace')
        host = next((line.split(' ', 1)[1].lower() for line in config.splitlines() if line.startswith('hostname ')), host)
    return 'github.com' if host in GITHUB else host, sub('/+', '/', path).strip('/').removesuffix('.git')


@dataclass
class Remote:
    name: str
    url: str
    host: str
    path: str

    @classmethod
    def find(cls, project: Project, name: str) -> 'Remote | None':
        urls = []
        for flags in (['--all'], ['--push', '--all']):
            result = project.git('remote', 'get-url', *flags, '--', name, check=False)
            if result.returncode:
                return None
            urls.extend(result.stdout.decode().splitlines())
        remotes = [cls(name, url, *locate(url, project.root)) for url in urls]
        if len({r.key for r in remotes}) != 1:
            raise ClickException(f'Remote {name} must be one repository, for both fetch and push')
        return remotes[0]

    @property
    def key(self) -> tuple[str, str]:
        return self.host, self.path.casefold()

    @property
    def label(self) -> str:
        return self.path if self.host == 'github.com' else self.url


@dataclass
class Mirror:
    project: Project
    private: Remote
    public: Remote
    branch: str

    @classmethod
    def load(cls, project: Project) -> 'Mirror':
        private, public, branch = (project.config(f'mirror.{key}') for key in ('private', 'public', 'branch'))
        if not (private and public and branch):
            raise ClickException('No mirror is configured here; run git mirror init PRIVATE PUBLIC')
        return cls(project, *(cls.remote(project, name) for name in (private, public)), branch)

    @staticmethod
    def remote(project: Project, name: str) -> Remote:
        remote = Remote.find(project, name)
        if not remote:
            raise ClickException(f'No remote named {name}')
        return remote

    @property
    def ref(self) -> str:
        return f'refs/heads/{self.branch}'

    def has(self, sha: str) -> bool:
        return not self.project.git('cat-file', '-e', f'{sha}^{{commit}}', check=False).returncode

    def refs(self, remote: Remote) -> dict[str, str]:
        """Every ref on the remote as it is now, not as last fetched."""
        result = self.project.git('ls-remote', '--', remote.name, check=False)
        if result.returncode:
            raise ClickException(f"Can't read {remote.name} ({remote.label}): {result.stderr.decode(errors='replace').strip()}")
        return {ref: sha for sha, ref in (line.split('\t') for line in result.stdout.decode().splitlines())}

    def obtain(self, remote: Remote, sha: str) -> None:
        """Fetch the remote's branch if we don't have its tip yet."""
        if not self.has(sha):
            self.project.git('fetch', '--quiet', '--no-tags', '--', remote.name, self.ref)
        if not self.has(sha):
            raise ClickException(f"Can't fetch {sha[:7]}, the tip of {remote.name}'s {self.branch}")

    def tip(self, remote: Remote) -> str | None:
        sha = self.refs(remote).get(self.ref)
        if sha:
            self.obtain(remote, sha)
        return sha

    def on(self, commit: str, tip: str) -> bool:
        result = self.project.git('merge-base', '--is-ancestor', commit, tip, check=False)
        if result.returncode > 1:
            raise ClickException(f"Can't compare {commit[:7]} and {tip[:7]}: {result.stderr.decode(errors='replace').strip()}")
        return not result.returncode

    def commits(self, new: str, old: str | None) -> list[str]:
        """The commits `new` has and `old` doesn't, with what each would make public: its message and author address."""
        return self.project.git('log', '--no-show-signature', '--format=%h %s <%ae>', new, *([f'^{old}'] if old else []), '--').stdout.decode().splitlines()

    def overlay(self) -> set[str]:
        """Paths enrolled in `git private` by any worktree of this repository, committed or only staged."""
        result = self.project.git('config', '--local', '-z', '--get-regexp', r'^private\.store', check=False)
        if result.returncode > 1:
            raise ClickException("Can't read this repository's git private stores")
        paths = set()
        for entry in result.stdout.decode().split('\0')[:-1]:
            key, path = entry.split('\n', 1)
            shown = [Store(self.project, Path(path)).git('show', f'{revision}:{MANIFEST}', check=False) for revision in ('HEAD', '')]
            manifests = [parse_manifest(s.stdout) for s in shown if not s.returncode]
            if not manifests:
                raise ClickException(
                    f"Can't read the git private store {path}, so can't tell which files are private "
                    f'(if it is gone for good: git config --local --unset {key})'
                )
            paths.update([MANIFEST], *(m['paths'] for m in manifests))
        return paths

    def refuse(self, reason: str) -> ClickException:
        return ClickException(f'Not pushing to {self.public.label}, which is public: {reason}')

    def vet(self, new: str, old: str | None) -> None:
        """Raise unless the public branch may move from `old` (None: it doesn't exist yet) to `new`."""
        private = self.tip(self.private)
        if not private:
            raise self.refuse(f'{self.private.name} has no {self.branch}')
        if not self.on(new, private):
            raise self.refuse(f"{new[:7]} isn't on {self.private.name}'s {self.branch}; push it there first")
        if old:
            self.obtain(self.public, old)
            if not self.on(old, new):
                raise self.refuse(f"{new[:7]} isn't a fast-forward of its {self.branch} ({old[:7]})")
        span = [new, *([f'^{old}'] if old else [])]
        merges = self.project.git('rev-list', '--merges', '--abbrev-commit', *span, '--').stdout.decode().split()
        if merges:
            raise self.refuse(f"merge commits carry a branch's own history: {', '.join(merges)}")
        leaks = []
        for path in sorted(self.overlay()):
            # `icase` because enrollment treats paths that differ only by case as the same file
            found = execute(
                ['git', f'--git-dir={self.project.gitdir}', 'rev-list', '--full-history', '--abbrev-commit', *span, '--', f':(top,literal,icase){path}'],
                self.project.root,
                literal_paths=False,
            ).stdout.decode().split()
            leaks.extend(f'{path} in {sha}' for sha in found)
        if leaks:
            raise self.refuse(f"files kept in git private: {', '.join(leaks)}")

    def vet_tag(self, ref: str, new: str, old: str | None) -> None:
        # Read from every scope, so that `git -c mirror.tags=true push` allows one push
        allowed = self.project.git('config', '--type=bool', '--get', 'mirror.tags', check=False).stdout.strip() == b'true'
        if not allowed:
            raise self.refuse(f'{ref} is a tag; to allow it, use git -c mirror.tags=true push')
        if old:
            raise self.refuse(f'{ref} already exists there, and a published tag must not move')
        public = self.tip(self.public)
        if not self.has(new) or not public or not self.on(f'{new}^{{commit}}', public):
            raise self.refuse(f"{ref} isn't on a commit that is already public")

    def hook_problem(self) -> str | None:
        """Why Git wouldn't run the guard on a push, found by asking Git to run its pre-push hook (with nothing to push)."""
        hook = self.project.common / 'hooks/pre-push'
        if not hook.is_file() or HOOK_MARK not in hook.read_text(errors='replace'):
            return 'not installed; run git mirror init'
        with TemporaryDirectory() as directory:
            probe = Path(directory) / 'ran'
            result = run(
                ['git', 'hook', 'run', 'pre-push', '--', self.private.name, self.private.url],
                cwd=self.project.root, env={**environment(), 'GIT_MIRROR_PROBE': str(probe)}, stdout=PIPE, stderr=PIPE,
            )
            if probe.exists():
                return None
        if result.returncode:
            return f"another pre-push hook failed before the guard could run: {result.stderr.decode(errors='replace').strip()}"
        path = self.project.git('rev-parse', '--git-path', 'hooks').stdout.decode().strip()
        return f"installed, but Git doesn't run it: core.hooksPath is {path}, whose pre-push doesn't call the repository's own hooks"


def scoped_hooks_path(project: Project) -> str | None:
    """A `core.hooksPath` set by the repository itself (husky etc.), as opposed to a global one."""
    result = project.git('config', '--show-scope', '--get', 'core.hooksPath', check=False)
    if result.returncode:
        return None
    scope, path = result.stdout.decode().rstrip('\n').split('\t', 1)
    return path if scope in ('local', 'worktree') else None


def pushing_project() -> Project:
    """The repository being pushed from. Git names it in the hook's environment; the working directory alone can be in another one."""
    result = run(['git', 'rev-parse', '--path-format=absolute', '--absolute-git-dir', '--git-common-dir'], stdout=PIPE, stderr=PIPE)
    if result.returncode:
        raise ClickException(result.stderr.decode(errors='replace').strip())
    return Project(Path.cwd().resolve(), *(Path(p).resolve() for p in result.stdout.decode().splitlines()))


def count(n: int) -> str:
    return f'{n} commit' if n == 1 else f'{n} commits'


@group(context_settings={'help_option_names': ['-h', '--help']})
def main() -> None:
    """Work in a private repository; publish its main branch to a public one.

    The private `<name>-dev` has the branches and discussion. Its main takes clean,
    squashed commits, and `publish` fast-forwards the public repository to them.
    """


@main.command('init')
@option('-b', '--branch', default='main', show_default=True, help='Branch to publish (the same name in both repositories).')
@option('-c', '--create', is_flag=True, help="Create the private repository on GitHub as `<public>-dev` if there is no such remote, and start its branch from the public one's.")
@argument('private_name', metavar='PRIVATE')
@argument('public_name', metavar='PUBLIC')
def initialize(
    branch: str,
    create: bool,
    private_name: str,
    public_name: str,
) -> None:
    """Pair two remotes, track the private one, and guard pushes to the public one."""
    project = Project.discover()
    wanted = {'private': private_name, 'public': public_name, 'branch': branch}
    configured = {key: project.config(f'mirror.{key}') for key in wanted}
    if any(configured.values()) and configured != wanted:
        current = ', '.join(f'{key}={value}' for key, value in configured.items())
        raise ClickException(f'A different mirror is configured here ({current}); to replace it, first run git config --local --remove-section mirror')
    project.git('check-ref-format', f'refs/heads/{branch}')
    hooks_path = scoped_hooks_path(project)
    if hooks_path:
        raise ClickException(f"This repository sets core.hooksPath ({hooks_path}), so Git wouldn't run a guard in its own hooks directory")
    hook = project.common / 'hooks/pre-push'
    if hook.is_symlink() or (hook.exists() and HOOK_MARK not in hook.read_text(errors='replace')):
        raise ClickException(f"{hook} exists and isn't from git mirror; move it away first")

    public = Mirror.remote(project, public_name)
    private = Remote.find(project, private_name)
    if not private and not create:
        raise ClickException(f'No remote named {private_name}; -c creates {public.label}-dev on GitHub')
    for remote in filter(None, (private, public)):
        if remote.host != 'github.com' or not fullmatch(r'[\w.-]+/[\w.-]+', remote.path):
            raise ClickException(f"Can't verify who can see {remote.url}: it isn't a GitHub repository")
    if github_private(public.path, project.root) is not False:
        raise ClickException(f'{public.label} is not verified public')
    if not private:
        execute(['gh', 'repo', 'create', f'{public.path}-dev', '--private'], project.root)
        echo(f'Created {public.path}-dev')
        project.git('remote', 'add', '--', private_name, sub(r'(\.git)?/*$', r'-dev\1', public.url, count=1))
        private = Mirror.remote(project, private_name)
    if private.key == public.key:
        raise ClickException(f'{private_name} and {public_name} are the same repository')
    if github_private(private.path, project.root) is not True:
        raise ClickException(f'{private.label} is not verified private')

    mirror = Mirror(project, private, public, branch)
    if not mirror.tip(private):
        start = mirror.tip(public)
        if not create or not start:
            raise ClickException(f"{private_name} has no {branch}" + (f', and neither does {public_name}' if create else f"; -c starts it from {public_name}'s"))
        project.git('push', '--quiet', '--no-follow-tags', '--', private_name, f'{start}:{mirror.ref}')
    project.git('fetch', '--quiet', '--', private_name)

    for key, value in wanted.items():
        project.git('config', '--local', f'mirror.{key}', value)
    project.git('config', '--local', f'branch.{branch}.remote', private_name)
    project.git('config', '--local', f'branch.{branch}.merge', mirror.ref)
    for key in (f'branch.{branch}.pushRemote', 'remote.pushDefault'):
        destination = project.git('config', '--get', key, check=False).stdout.decode().strip()
        if destination:
            # Otherwise a bare `git push` would still go somewhere else
            if destination != private_name:
                project.git('config', '--local', f'branch.{branch}.pushRemote', private_name)
            break
    if not hook.exists() or hook.read_text() != HOOK:
        hook.parent.mkdir(exist_ok=True)
        atomic_write(hook, HOOK.encode())
    hook.chmod(0o755)
    problem = mirror.hook_problem()
    if problem:
        raise ClickException(f'Guard {problem}')
    echo(f'{private.label} ({private_name}, private) publishes {branch} to {public.label} ({public_name}, public)')
    echo(f'Guard installed: {hook}')


@main.command('status')
def status() -> None:
    """Show what's waiting to be published, and anything else on the public repository."""
    mirror = Mirror.load(Project.discover())
    branch, private, public = mirror.branch, mirror.private, mirror.public
    new = mirror.tip(private)
    refs = mirror.refs(public)
    old = refs.get(mirror.ref)
    if old:
        mirror.obtain(public, old)
    for kind, remote, sha in (('private', private, new), ('public', public, old)):
        echo(f"{kind}: {remote.label} ({remote.name}) {f'{branch} at {sha[:7]}' if sha else f'has no {branch}'}")
    ahead = mirror.commits(new, old) if new else []
    behind = mirror.commits(old, new) if old and new else []
    if ahead:
        echo(f'{count(len(ahead))} to publish:')
        for line in ahead:
            echo(f'  {line}')
    if behind:
        echo(f"{count(len(behind))} on {public.name}'s {branch} but not {private.name}'s" + (' (diverged):' if ahead else ':'))
        for line in behind:
            echo(f'  {line}')
    if not ahead and not behind:
        echo('Nothing to publish')
    for kind, prefix in (('branches', 'refs/heads/'), ('tags', 'refs/tags/')):
        names = [ref.removeprefix(prefix) for ref in sorted(refs) if ref.startswith(prefix) and ref != mirror.ref and not ref.endswith('^{}')]
        if names:
            echo(f"Other public {kind}: {', '.join(names)}")
    echo(f"Guard: {mirror.hook_problem() or 'active'}")


@main.command('publish')
@option('-n', '--dry-run', is_flag=True, help='Run the checks and list the commits, without pushing.')
@option('-y', '--yes', is_flag=True, help="Don't ask for confirmation.")
def publish(dry_run: bool, yes: bool) -> None:
    """Fast-forward the public branch to the private one, after listing the commits."""
    mirror = Mirror.load(Project.discover())
    public, branch = mirror.public, mirror.branch
    new = mirror.tip(mirror.private)
    if not new:
        raise mirror.refuse(f'{mirror.private.name} has no {branch}')
    old = mirror.refs(public).get(mirror.ref)
    if old == new:
        echo(f"Nothing to publish: {public.label}'s {branch} is already at {new[:7]}")
        return
    mirror.vet(new, old)
    lines = mirror.commits(new, old)
    echo(f'{count(len(lines))} to publish to {public.label}:')
    for line in lines:
        echo(f'  {line}')
    if dry_run:
        return
    if not yes:
        if not sys.stdin.isatty():
            raise ClickException('Publishing needs confirmation, and this is not a terminal; -y publishes without asking')
        confirm('Make these public?', abort=True)
    project = mirror.project
    result = project.git(
        '-c', 'push.followTags=false', '-c', f'remote.{public.name}.mirror=false',
        'push', '--quiet', '--no-follow-tags', '--recurse-submodules=no', '--', public.name, f'{new}:{mirror.ref}',
    )
    echo(result.stderr.decode(errors='replace'), err=True, nl=False)
    echo(f"Published: {public.label}'s {branch} is at {new[:7]}")


@main.command('check')
@argument('name')
@argument('url')
def check(name: str, url: str) -> None:
    """Check a push, given pre-push's arguments and stdin (the installed hook runs this)."""
    updates = sys.stdin.read().splitlines()
    mirror = Mirror.load(pushing_project())
    # Compare repositories, not names: a push can also give the URL, or spell it differently
    if Remote(name, url, *locate(url, mirror.project.root)).key != mirror.public.key:
        return
    for update in updates:
        _, new, ref, old = update.rsplit(' ', 3)
        before = None if fullmatch('0+', old) else old
        if fullmatch('0+', new):
            raise mirror.refuse(f'that would delete {ref}')
        if ref == mirror.ref:
            mirror.vet(new, before)
        elif ref.startswith('refs/tags/'):
            mirror.vet_tag(ref, new, before)
        else:
            raise mirror.refuse(f"{ref} isn't {mirror.branch}")
