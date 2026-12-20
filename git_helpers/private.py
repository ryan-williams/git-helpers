"""Two repositories, disjoint tracked paths, one worktree; explicit private writes."""

from contextlib import contextmanager
from dataclasses import dataclass
from fcntl import LOCK_EX, LOCK_UN, flock
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
from os import environ, execvpe, fsync
from pathlib import Path, PurePosixPath
from re import fullmatch
from stat import S_IMODE
from subprocess import PIPE, CompletedProcess, run
from tempfile import NamedTemporaryFile
from typing import Iterator
from urllib.parse import urlsplit
from uuid import uuid4

from click import ClickException, Path as ClickPath, UNPROCESSED, argument, echo, group, option


MANIFEST = '.git-private.json'
SELECTORS = {
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'GIT_NAMESPACE', 'GIT_SHALLOW_FILE', 'GIT_PREFIX',
    'GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS',
    'GIT_ICASE_PATHSPECS',
}


def environment() -> dict[str, str]:
    return {**{k: v for k, v in environ.items() if k not in SELECTORS}, 'GIT_LITERAL_PATHSPECS': '1'}


def execute(
    args: list[str],
    cwd: Path,
    data: bytes | None = None,
    check: bool = True,
    literal_paths: bool = True,
) -> CompletedProcess:
    env = environment()
    if not literal_paths:
        # check-ignore takes filenames, and rejects the literal pathspec mode.
        env.pop('GIT_LITERAL_PATHSPECS')
    result = run(args, cwd=cwd, env=env, input=data, stdout=PIPE, stderr=PIPE)
    if check and result.returncode:
        raise ClickException(result.stderr.decode(errors='replace').strip() or f'{args[0]} failed ({result.returncode})')
    return result


def atomic_write(path: Path, data: bytes) -> None:
    mode = S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            fsync(stream.fileno())
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def locked(path: Path) -> Iterator[None]:
    with path.open('a') as stream:
        flock(stream, LOCK_EX)
        try:
            yield
        finally:
            flock(stream, LOCK_UN)


def conflict(left: str, right: str) -> bool:
    a, b = left.casefold(), right.casefold()
    return a == b or a.startswith(b + '/') or b.startswith(a + '/')


def valid_name(name: str, internal: bool = False) -> None:
    parts = PurePosixPath(name).parts
    if (
        not parts or name != PurePosixPath(name).as_posix() or name.startswith('/')
        or any(p in ('.', '..') or p.casefold() == '.git' for p in parts)
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
        or (conflict(name, MANIFEST) and not (internal and name == MANIFEST))
    ):
        raise ClickException(f'Unsafe or reserved private path: {name!r}')


def parse_manifest(data: bytes) -> dict:
    try:
        manifest = loads(data)
    except (JSONDecodeError, UnicodeDecodeError) as e:
        raise ClickException(f'Invalid {MANIFEST}: {e}') from e
    if (
        not isinstance(manifest, dict) or set(manifest) != {'version', 'paths', 'public_commit'}
        or type(manifest['version']) is not int or manifest['version'] != 1
        or not isinstance(manifest['paths'], list)
        or not all(isinstance(p, str) for p in manifest['paths'])
        or manifest['paths'] != sorted(set(manifest['paths']))
        or not (manifest['public_commit'] is None or (
            isinstance(manifest['public_commit'], str)
            and fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', manifest['public_commit'])
        ))
    ):
        raise ClickException(f'Invalid {MANIFEST} schema')
    paths = manifest['paths']
    for i, name in enumerate(paths):
        valid_name(name)
        for other in paths[:i]:
            if conflict(name, other):
                raise ClickException(f'Conflicting private paths: {name!r}, {other!r}')
    return manifest


@dataclass
class Project:
    root: Path
    gitdir: Path
    common: Path

    @classmethod
    def discover(cls) -> 'Project':
        cwd = Path.cwd().resolve()
        values = execute(['git', 'rev-parse', '--path-format=absolute', '--show-toplevel', '--absolute-git-dir', '--git-common-dir'], cwd).stdout.decode().splitlines()
        if len(values) != 3:
            raise ClickException('Run inside an ordinary public Git worktree')
        return cls(*(Path(p).resolve() for p in values))

    @property
    def identity(self) -> str:
        return sha256(str(self.root).encode()).hexdigest()[:24]

    @property
    def key(self) -> str:
        return f'private.store{self.identity}'

    def git(
        self,
        *args: str,
        data: bytes | None = None,
        check: bool = True,
    ) -> CompletedProcess:
        return execute(['git', f'--git-dir={self.gitdir}', f'--work-tree={self.root}', *args], self.root, data, check, literal_paths=args[0] != 'check-ignore')

    def config(self, key: str) -> str | None:
        result = self.git('config', '--local', '--get', key, check=False)
        if result.returncode == 1:
            return None
        if result.returncode:
            raise ClickException(f'Cannot read public configuration: {key}')
        return result.stdout.decode().strip()

    def resolved(self, key: str) -> str | None:
        """Full-stack value (system/global/includeIf/local/worktree), as a commit made in the public worktree would resolve it; config() is local-only."""
        result = self.git('config', '--get', key, check=False)
        if result.returncode == 1:
            return None
        if result.returncode:
            raise ClickException(f'Cannot resolve public configuration: {key}')
        return result.stdout.decode().strip()

    def public_sha(self) -> str | None:
        result = self.git('rev-parse', '--verify', '--quiet', 'HEAD', check=False)
        if result.returncode == 1:
            return None  # A newly initialized public repository may be unborn.
        if result.returncode:
            raise ClickException('Cannot resolve public HEAD')
        return result.stdout.decode().strip()

    def owned(self) -> set[str]:
        paths = set(self.git('ls-files', '-z').stdout.decode().rstrip('\0').split('\0')) - {''}
        if self.public_sha():
            paths.update(self.git('ls-tree', '-r', '--name-only', '-z', 'HEAD').stdout.decode().rstrip('\0').split('\0'))
        return paths

    def validate_paths(self, paths: list[str]) -> None:
        public = self.owned()
        for name in paths:
            valid_name(name, internal=True)
            for tracked in public:
                if conflict(name, tracked):
                    raise ClickException(f'Private path {name!r} overlaps public-owned path {tracked!r}')
            path = self.root / name
            for ancestor in (path, *path.parents):
                if ancestor == self.root:
                    break
                if ancestor.is_symlink():
                    raise ClickException(f'Symlinks are not supported for private paths: {name!r}')
                if ancestor != path and ancestor.exists() and not ancestor.is_dir():
                    raise ClickException(f'Private path parent is not a directory: {name!r}')
                if ancestor.is_dir() and (ancestor / '.git').exists():
                    raise ClickException(f'Private path enters a nested Git repository: {name!r}')
            if path.resolve().is_relative_to(self.gitdir) or path.resolve().is_relative_to(self.common):
                raise ClickException(f'Private path enters public Git metadata: {name!r}')

    @contextmanager
    def exclusions(self, paths: list[str]) -> Iterator[None]:
        """Keep an idempotent block per worktree; roll it back if validation fails."""
        info = self.common / 'info'
        info.mkdir(exist_ok=True)
        exclude = info / 'exclude'
        begin = f'# BEGIN git private {self.identity}'
        end = f'# END git private {self.identity}'
        with locked(info / 'git-private.lock'):
            before = exclude.read_bytes() if exclude.exists() else b''
            lines = before.decode().splitlines()
            if begin in lines:
                if lines.count(begin) != 1 or lines.count(end) != 1 or lines.index(end) < lines.index(begin):
                    raise ClickException('Malformed git private block in public info/exclude')
                del lines[lines.index(begin):lines.index(end) + 1]
            elif end in lines:
                raise ClickException('Malformed git private block in public info/exclude')
            escaped = ['/' + ''.join('\\' + c if c in '\\!#[]*? ' else c for c in p) for p in sorted(set(paths))]
            content = '\n'.join([*lines, begin, *escaped, end]).rstrip('\n') + '\n'
            atomic_write(exclude, content.encode())
            try:
                for name in paths:
                    query = f'./{name}' if name.startswith(':') else name
                    result = self.git('check-ignore', '-q', '--', query, check=False)
                    if result.returncode == 1:
                        reason = self.git('check-ignore', '-v', '--', query, check=False).stdout.decode().strip()
                        raise ClickException(f'Public exclusion failed for {name!r}: {reason or "not ignored"}; correct the ignore rule manually')
                    if result.returncode:
                        raise ClickException(f'Cannot verify public exclusion for {name!r}')
                yield
            except BaseException:
                atomic_write(exclude, before)
                raise

    def store(self) -> 'Store':
        path = self.config(self.key)
        if not path:
            raise ClickException('No private store for this worktree; run git private init')
        store = Store(self, Path(path).resolve())
        store.verify_binding()
        return store


@dataclass
class Store:
    project: Project
    path: Path

    def git(
        self,
        *args: str,
        data: bytes | None = None,
        check: bool = True,
    ) -> CompletedProcess:
        return execute(['git', f'--git-dir={self.path}', f'--work-tree={self.project.root}', *args], self.project.root, data, check)

    def config(
        self,
        key: str,
        includes: bool = False,
    ) -> str | None:
        """Store-local value; `includes` also follows `include.path`s in the store's config."""
        result = self.git('config', '--local', *(['--includes'] if includes else []), '--get', key, check=False)
        if result.returncode == 1:
            return None
        if result.returncode:
            raise ClickException(f'Cannot read private configuration: {key}')
        return result.stdout.decode().strip()

    def verify_binding(self) -> None:
        if self.config('private.format') != '1' or self.config('private.worktree') != str(self.project.root):
            raise ClickException('Private store is not bound to this worktree; use explicit init --attach or --rebind')
        if self.config('private.publicId') != self.project.config('private.projectId'):
            raise ClickException('Private store belongs to a different public repository')

    def head(self) -> str | None:
        result = self.git('rev-parse', '--verify', '--quiet', 'HEAD', check=False)
        if result.returncode == 1:
            return None  # init stages a manifest before the first private commit.
        if result.returncode:
            raise ClickException('Cannot resolve private HEAD')
        return result.stdout.decode().strip()

    def entries(self, revision: str | None = None) -> dict[str, str]:
        args = ('ls-tree', '-r', '-z', revision) if revision else ('ls-files', '--stage', '-z')
        entries = {}
        for record in self.git(*args).stdout.split(b'\0'):
            if not record:
                continue
            meta, name = record.split(b'\t', 1)
            mode, _, stage = meta.decode().split()
            if not revision and stage != '0':
                raise ClickException('Resolve private index conflicts before continuing')
            if mode not in {'100644', '100755'}:
                raise ClickException(f'Unsupported private entry type: {name.decode()!r}')
            entries[name.decode()] = mode
        return entries

    def manifest(self, revision: str | None = None) -> dict:
        if revision:
            return parse_manifest(self.git('show', f'{revision}:{MANIFEST}').stdout)
        file = self.project.root / MANIFEST
        if file.is_symlink():
            raise ClickException(f'{MANIFEST} must be a regular file')
        if file.exists():
            return parse_manifest(file.read_bytes())
        if self.head():
            return self.manifest('HEAD')
        raise ClickException(f'Missing {MANIFEST}; rerun git private init')

    def validate(self, manifest: dict, complete: bool = True) -> list[str]:
        paths = [MANIFEST, *manifest['paths']]
        index = self.entries()
        committed = self.entries('HEAD') if self.head() else {}
        self.project.validate_paths(sorted(set(paths) | set(index) | set(committed)))
        extras = sorted((set(index) | set(committed)) - set(paths))
        if extras:
            raise ClickException(f'Unenrolled private index/history paths: {extras!r}')
        if complete and set(index) != set(paths):
            raise ClickException('Private index must contain exactly the manifest and enrolled files; use git private add to stage them (deletions are not supported)')
        return paths

    def identify(self) -> None:
        echo(f'Private repository: {self.path}', err=True)

    def write_manifest(self, manifest: dict) -> None:
        atomic_write(self.project.root / MANIFEST, (dumps(manifest, indent=2, sort_keys=True) + '\n').encode())

    def configure_manifest_attributes(self) -> None:
        """Override shared content filters for our metadata, on the private side only."""
        info = self.path / 'info'
        info.mkdir(exist_ok=True)
        attributes = info / 'attributes'
        line = f'/{MANIFEST} -filter -text -ident -working-tree-encoding'
        lines = attributes.read_text().splitlines() if attributes.exists() else []
        atomic_write(attributes, ('\n'.join([*(s for s in lines if s != line), line]) + '\n').encode())

    def stage_manifest(self, manifest: dict, files: list[str]) -> None:
        backups = {
            file: file.read_bytes() if file.exists() else None
            for file in (self.project.root / MANIFEST, self.path / 'index')
        }
        try:
            self.write_manifest(manifest)
            if files:
                self.git('add', '-f', '--', *files)
            # The manifest is our JSON format, independent of project filters.
            oid = self.git('hash-object', '-w', '--stdin', data=(self.project.root / MANIFEST).read_bytes()).stdout.decode().strip()
            self.git('update-index', '--add', '--cacheinfo', f'100644,{oid},{MANIFEST}')
        except BaseException:
            # Keep enrollment retryable if Git rejects a filter or index update.
            for file, data in backups.items():
                if data is None:
                    file.unlink(missing_ok=True)
                else:
                    atomic_write(file, data)
            raise


@group(context_settings={'help_option_names': ['-h', '--help']})
def main() -> None:
    """Manage private files beside public source, without switching the public .git.

    init -> add -- FILE... -> status/diff -> commit -m MESSAGE -> push.
    No command automatically creates a remote or uploads files.
    """


@main.command('init')
@option('-a', '--attach', is_flag=True, help='Explicitly attach an existing private history (no file restoration).')
@option('-r', '--rebind', is_flag=True, help='Reconnect a store after moving its old worktree (old path must be absent).')
@option('-s', '--store', 'store_path', type=ClickPath(path_type=Path), help='External private Git directory (default: XDG data directory).')
def initialize(
    attach: bool,
    rebind: bool,
    store_path: Path | None,
) -> None:
    """Create a store or bootstrap/attach local registration and public exclusions."""
    if attach and rebind:
        raise ClickException('--attach and --rebind are mutually exclusive')
    project = Project.discover()
    public_id = project.config('private.projectId')
    if not public_id:
        public_id = uuid4().hex
        project.git('config', '--local', 'private.projectId', public_id)
    configured = project.config(project.key)
    store_id = sha256(f'{public_id}:{project.root}'.encode()).hexdigest()[:24]
    default = Path(environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'git-private' / f'{store_id}.git'
    path = (store_path or (Path(configured) if configured else default)).expanduser().resolve()
    if path.is_relative_to(project.root) or project.root.is_relative_to(path) or path.is_relative_to(project.common):
        raise ClickException('Private store must be outside the public worktree and Git metadata')
    if configured and Path(configured).resolve() != path:
        raise ClickException('This worktree is already registered to a different private store')
    if not path.exists():
        if attach or rebind:
            raise ClickException('Cannot attach/rebind a nonexistent private store')
        project.validate_paths([MANIFEST])
        if (project.root / MANIFEST).exists() or (project.root / MANIFEST).is_symlink():
            raise ClickException(f'Refusing to overwrite existing {MANIFEST}')
        with project.exclusions([MANIFEST]):
            path.mkdir(parents=True, mode=0o700)
            execute(['git', f'--git-dir={path}', f'--work-tree={project.root}', 'init', '--quiet', '--initial-branch=main'], project.root)
        fresh = True
    else:
        fresh = False
    store = Store(project, path)
    with locked(path / 'git-private.lock'):
        owner = store.config('private.worktree')
        version = store.config('private.format')
        bound_id = store.config('private.publicId')
        if bound_id and bound_id != public_id:
            raise ClickException('Private store belongs to a different public repository; attach an unbound clone of the private history explicitly')
        if owner and owner != str(project.root):
            if not rebind or Path(owner).exists():
                raise ClickException('Store belongs to another worktree; --rebind requires the old path to be absent')
        elif rebind and not owner:
            raise ClickException('An unbound store requires --attach, not --rebind')
        if not fresh and version != '1' and not attach:
            raise ClickException('Existing store requires explicit --attach')
        if version not in (None, '1'):
            raise ClickException('Unsupported private store format')
        store.configure_manifest_attributes()
        if fresh:
            manifest = {'version': 1, 'paths': [], 'public_commit': project.public_sha()}
        else:
            manifest = store.manifest('HEAD') if store.head() else store.manifest()
        paths = store.validate(manifest, complete=False)
        if store.head() and set(store.entries('HEAD')) != set(paths):
            raise ClickException('Existing private HEAD does not match its manifest')
        with project.exclusions(paths):
            if fresh:
                store.stage_manifest(manifest, [])
            elif store.head() and not (path / 'index').exists():
                store.git('read-tree', 'HEAD')
            store.git('config', '--local', 'private.format', '1')
            store.git('config', '--local', 'private.worktree', str(project.root))
            store.git('config', '--local', 'private.publicId', public_id)
            project.git('config', '--local', project.key, str(path))
    store.identify()
    echo('Initialized private store' if fresh else 'Private store registered; files unchanged')


@main.command('add')
@argument('files', nargs=-1, required=True, type=str)
def add_files(files: tuple[str, ...]) -> None:
    """Enroll/stage exact regular files. Use -- before literal filenames.

    Directories, shell globs, symlinks and deletions are not supported.
    """
    project = Project.discover()
    store = project.store()
    with locked(store.path / 'git-private.lock'):
        manifest = store.manifest()
        store.validate(manifest)
        names = []
        for raw in files:
            if '..' in PurePosixPath(raw).parts:
                raise ClickException(f'Path traversal is not supported: {raw!r}')
            file = Path(raw)
            absolute = file if file.is_absolute() else Path.cwd() / file
            try:
                name = absolute.relative_to(project.root).as_posix()
            except ValueError as e:
                raise ClickException(f'Path is outside the public worktree: {raw!r}') from e
            valid_name(name)
            project.validate_paths([name])
            if not absolute.is_file():
                raise ClickException(f'Expected an exact existing regular file: {name!r}')
            names.append(name)
        updated = {**manifest, 'paths': sorted(set(manifest['paths']) | set(names))}
        parse_manifest(dumps(updated).encode())
        with project.exclusions([MANIFEST, *updated['paths']]):
            store.stage_manifest(updated, names)
        for name in sorted(set(names)):
            echo(f'Staged private path: {name}')


@main.command('path')
def store_path() -> None:
    """Print the private store's Git directory (for shell integration, e.g. `gprt`)."""
    store = Project.discover().store()
    echo(str(store.path))


@main.command('exec', context_settings={'ignore_unknown_options': True})
@argument('args', nargs=-1, required=True, type=UNPROCESSED)
def exec_command(args: tuple[str, ...]) -> None:
    """Run an arbitrary Git command or alias against the private store.

    The public root is the working tree, e.g. `git private exec r` lists the
    private remotes verbosely. `push` is refused; `git private push` verifies
    the destination is private first.
    """
    store = Project.discover().store()
    if args[0] == 'push':
        raise ClickException('Use git private push, which verifies the destination is private')
    env = {k: v for k, v in environ.items() if k not in SELECTORS}
    execvpe('git', ['git', f'--git-dir={store.path}', f'--work-tree={store.project.root}', *args], env)


@main.command('status')
def status() -> None:
    """Inspect enrolled paths only; public untracked sources are never candidates."""
    store = Project.discover().store()
    manifest = store.manifest()
    paths = store.validate(manifest)
    store.identify()
    result = store.git('status', '--short', '--untracked-files=no', '--', *paths)
    echo(result.stdout.decode(), nl=False)


@main.command('diff')
@option('-c', '--cached', is_flag=True, help='Show staged changes.')
@option('-s', '--stat', 'stat_only', is_flag=True, help='Show a diffstat instead of file contents.')
def diff(cached: bool, stat_only: bool) -> None:
    """Inspect changes in the private repository."""
    store = Project.discover().store()
    paths = store.validate(store.manifest())
    store.identify()
    args = ['diff', '--no-ext-diff', '--no-textconv']
    if cached:
        args.append('--cached')
    if stat_only:
        args.append('--stat')
    echo(store.git(*args, '--', *paths).stdout.decode(), nl=False)


@main.command('log')
@option('-n', '--limit', default=10, type=int, show_default=True, help='Maximum number of private commits.')
def log(limit: int) -> None:
    """Show private history."""
    if limit < 1:
        raise ClickException('--limit must be positive')
    store = Project.discover().store()
    store.identify()
    echo(store.git('log', '--oneline', f'-{limit}').stdout.decode(), nl=False)


@main.command('show')
@argument('revision', default='HEAD')
def show(revision: str) -> None:
    """Show a private commit and its patch."""
    store = Project.discover().store()
    sha = store.git('rev-parse', '--verify', '--end-of-options', f'{revision}^{{commit}}').stdout.decode().strip()
    store.identify()
    echo(store.git('show', '--no-ext-diff', '--no-textconv', sha, '--').stdout.decode(), nl=False)


@main.command('commit')
@option('-a', '--author', help='Override the commit author (Git name/email format).')
@option('-m', '--message', multiple=True, required=True, help='Commit message; repeat for additional paragraphs/trailers.')
def commit(author: str | None, message: tuple[str, ...]) -> None:
    """Validate the entire index, record the public SHA, and commit staged files."""
    project = Project.discover()
    store = project.store()
    with locked(store.path / 'git-private.lock'):
        manifest = store.manifest()
        paths = store.validate(manifest)
        sha = project.public_sha()
        if not sha:
            raise ClickException('Commit public source before committing its private configuration')
        with project.exclusions(paths):
            store.stage_manifest({**manifest, 'public_commit': sha}, [])
            store.validate(store.manifest())
            # The store lives outside every includeIf path, so its own resolution
            # would fall back to the global identity. Inject the public worktree's,
            # unless the store's local config supplies its own (includes honored).
            args = [
                arg
                for key in ('user.name', 'user.email')
                if store.config(key, includes=True) is None and (value := project.resolved(key)) is not None
                for arg in ('-c', f'{key}={value}')
            ]
            args.append('commit')
            if author:
                args.extend(['--author', author])
            for paragraph in message:
                args.extend(['-m', paragraph])
            store.identify()
            result = store.git(*args)
            echo(result.stderr.decode(), err=True, nl=False)
            echo(result.stdout.decode(), nl=False)


@main.command('materialize')
@option('-r', '--resume', is_flag=True, help='Allow already-present files only when bytes and executable mode match HEAD.')
def materialize(resume: bool) -> None:
    """Restore committed private files only after checking every destination."""
    project = Project.discover()
    store = project.store()
    with locked(store.path / 'git-private.lock'):
        if not store.head():
            raise ClickException('No private commit to materialize')
        manifest = store.manifest('HEAD')
        paths = store.validate(manifest)
        if store.git('diff-index', '--cached', '--quiet', 'HEAD', '--', check=False).returncode:
            raise ClickException('Private index has staged changes; commit them before materializing')
        entries = store.entries('HEAD')
        if set(entries) != set(paths):
            raise ClickException('Private HEAD does not match its manifest')
        missing = []
        for name in paths:
            file = project.root / name
            data = store.git('show', f'HEAD:{name}').stdout
            executable = entries[name] == '100755'
            if file.exists():
                if not resume or not file.is_file() or file.read_bytes() != data or bool(file.stat().st_mode & 0o111) != executable:
                    raise ClickException(f'Refusing to overwrite existing path: {name!r}')
            else:
                missing.append((name, data, executable))
        with project.exclusions(paths):
            for name, data, executable in missing:
                file = project.root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open('xb') as stream:
                    stream.write(data)
                file.chmod(0o700 if executable else 0o600)
                echo(f'Materialized private path: {name}')


def github_repo(url: str) -> str | None:
    match = fullmatch(r'git@github\.com:([\w.-]+/[\w.-]+)', url)
    if match:
        return match[1].removesuffix('.git')
    parsed = urlsplit(url)
    if parsed.scheme == 'https' and parsed.hostname == 'github.com' and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment and parsed.port in (None, 443):
        repo = parsed.path.removeprefix('/').removesuffix('.git')
        return repo if fullmatch(r'[\w.-]+/[\w.-]+', repo) else None
    if parsed.scheme == 'ssh' and parsed.netloc == 'git@github.com':
        repo = parsed.path.removeprefix('/').removesuffix('.git')
        return repo if fullmatch(r'[\w.-]+/[\w.-]+', repo) else None
    return None


def github_private(repo: str, cwd: Path) -> bool | None:
    """Whether GitHub says `repo` is private; None if the answer is about another repository (e.g. after a rename) or is missing."""
    result = execute(['gh', 'repo', 'view', f'https://github.com/{repo}', '--json', 'isPrivate,nameWithOwner'], cwd, check=False)
    if result.returncode:
        raise ClickException('Cannot verify GitHub visibility; check authentication and repository access')
    try:
        answer = loads(result.stdout)
    except (JSONDecodeError, UnicodeDecodeError) as e:
        raise ClickException('Cannot verify GitHub visibility: invalid response') from e
    if not isinstance(answer, dict) or str(answer.get('nameWithOwner')).casefold() != repo.casefold():
        return None
    private = answer.get('isPrivate')
    return private if isinstance(private, bool) else None


def supported_destination(url: str) -> bool:
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    if url.startswith('/'):
        return True
    if fullmatch(r'[\w.-]+@[\w.-]+:[\w./~-]+', url):
        return True
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        # Malformed host/port syntax is an unsupported destination.
        return False
    return parsed.scheme in {'https', 'ssh'} and bool(parsed.hostname) and (port is None or port > 0) and not parsed.password and not parsed.query and not parsed.fragment


@main.command('remote')
@option('-t', '--trust-private', is_flag=True, help='Record an explicit trust choice for this exact non-GitHub push destination.')
@argument('name', required=False)
@argument('url', required=False)
def remote(
    trust_private: bool,
    name: str | None,
    url: str | None,
) -> None:
    """Register a destination (no repository creation or upload), or list remotes with no arguments."""
    store = Project.discover().store()
    if name is None:
        if trust_private:
            raise ClickException('--trust-private requires NAME and URL')
        echo(store.git('remote', '-v').stdout.decode(), nl=False)
        return
    if url is None:
        raise ClickException('Provide NAME and URL to register a remote, or neither to list them')
    if not fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', name) or not supported_destination(url):
        raise ClickException('Unsupported remote name or destination (use HTTPS, SSH, or an absolute local path)')
    with locked(store.path / 'git-private.lock'):
        existing = store.config(f'remote.{name}.url')
        if existing and existing != url:
            raise ClickException('Remote already has a different URL; configure a different name')
        store.git('config', '--local', f'remote.{name}.url', url)
        actual = store.git('remote', 'get-url', '--push', '--all', name).stdout.decode().splitlines()
        if trust_private:
            if len(actual) != 1:
                raise ClickException('Trust requires exactly one push destination')
            store.git('config', '--local', f'private.trust-{name}', actual[0])
    echo(f'Registered private remote: {name}')


@main.command('push')
@argument('name', default='private')
def push(name: str) -> None:
    """Explicitly push HEAD to a verified private destination, without forcing."""
    store = Project.discover().store()
    with locked(store.path / 'git-private.lock'):
        if not fullmatch(r'[A-Za-z][A-Za-z0-9_-]*', name):
            raise ClickException('Unsupported remote name')
        store.validate(store.manifest('HEAD'))
        urls = store.git('remote', 'get-url', '--push', '--all', name).stdout.decode().splitlines()
        if len(urls) != 1 or not supported_destination(urls[0]):
            raise ClickException('Push requires exactly one supported destination')
        url = urls[0]
        repo = github_repo(url)
        if repo:
            if github_private(repo, store.project.root) is not True:
                raise ClickException('Refusing push: GitHub destination is not verified private')
        elif 'github.com' in url.casefold() or store.config(f'private.trust-{name}') != url:
            raise ClickException('Non-GitHub destination requires an exact explicit remote --trust-private choice')
        branch = store.git('symbolic-ref', '--quiet', '--short', 'HEAD').stdout.decode().strip()
        with store.project.exclusions([MANIFEST, *store.manifest('HEAD')['paths']]):
            store.identify()
            # Use the checked remote name: passing its expanded URL back to Git
            # would apply insteadOf/pushInsteadOf a second time.
            result = store.git(
                '-c', 'push.followTags=false', '-c', f'remote.{name}.mirror=false',
                'push', '--no-follow-tags', '--recurse-submodules=no', '--',
                name, f'HEAD:refs/heads/{branch}',
            )
            echo(result.stderr.decode(), err=True, nl=False)
            echo(result.stdout.decode(), nl=False)
