# `git private`: private configuration beside public source

Status: ready for implementation in `~/.rc/git`. The requester approved the explicit `git private` approach and asked for this handoff spec on 2026-11-07. Commit the initial spec before implementing it, update it alongside implementation commits, then move it to `specs/done/` with the final implementation.

## Problem and intended result

A public project often needs private deployment configuration at paths inside the project's normal working directory, including files at its root. Those files should have their own private Git history without entering the public repository. Two independent repositories can share one worktree and track disjoint paths; a simple local experiment already verified separate public/private indexes over root and nested files. These are complementary repositories, not Git mirrors.

Keep normal `git`, editors, agents, and shell tooling on the public repository. Add `git private` as an explicit command to manage the second repository. Do not export a persistent `GIT_DIR` selector from `.envrc` or replace/toggle the public `.git`. A private repository is access-controlled storage, not encryption; prefer references to secret managers or encrypted SOPS/age files for actual credentials. Never put private configs in a secret gist: gists are unlisted rather than private and lack ordinary directory support.

## Repository integration

Read `CLAUDE.md` and the existing command-directory structure. The top-level `.git-rc` declares directories and loads their `.git-rc`/`.gitconfig`; executables must be on PATH to make `git private` discoverable. Group the implementation in an appropriate new `private/` directory or an existing directory when that is clearer. Check for collisions before adding any optional short aliases. Keep all command behavior in the CLI rather than duplicating implementations in Bash aliases or a skill.

There is already an unrelated change to `github/github-run-watch`; preserve it. The legacy `run-tests` entry point uses pylint/nosetests plus shell integration tests. Add focused tests appropriate to the implementation, without migrating unrelated test infrastructure. If implemented in Python, follow the user's Click/uv shebang, option-order, and stdout/stderr conventions.

## Storage and identity

- Keep the ordinary public `.git` and its index, refs, object store, and remotes unchanged.
- Default private repository metadata to a location outside the public worktree, such as `${XDG_DATA_HOME:-$HOME/.local/share}/git-private/<project-id>.git`; support an explicit alternative path. Resolve all paths canonically. Initialization must not accidentally reuse a different project's private store.
- Store the private-store locator in public-repository local configuration, not a tracked public file. Document how to reconnect a moved checkout or explicitly attached private store.
- Always invoke Git with explicit `--git-dir` and `--work-tree`. Clear inherited Git selectors that could redirect either side, including `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, and `GIT_ALTERNATE_OBJECT_DIRECTORIES`. Do not clear unrelated user configuration or credentials.
- Keep a private-owned, versioned manifest of the exact managed paths, plus deployment metadata recording the corresponding public commit SHA. Decide the manifest's filename/location before implementation; it must not collide with a public tracked path and must be excluded publicly. Local locator/configuration belongs outside the public commit history.

## CLI scope

The core use case is init → select private files → inspect → commit → explicitly push. Establish a small command surface, using these semantics:

- `git private init`: explicitly create or attach the local private store. Repeating with identical configuration is a no-op; conflicting configuration fails clearly. Support repositories whose public `.git` is a file (linked worktrees), and define whether each public worktree has its own private store; do not silently apply another worktree's private files.
- `git private status`, `diff`, `log`, and `show`: inspect the private side. Output should identify which repository is being inspected. Status should be scoped to the private manifest rather than listing all public source files as candidates.
- `git private add -- <paths>`: explicitly enroll/stage intended private files. Default to exact file paths; either reject directory/glob enrollment or expand it into an explicit reviewed set after verifying ownership. Report paths, never file contents. Recognize `--` and literal filenames rather than letting a path become a Git option or pathspec expression.
- `git private commit`: commit only the validated private index and manifest. Respect user message/attribution conventions; do not auto-push. The helper's existence is not blanket authorization for an agent to commit.
- `git private push`: explicitly publish to a configured private destination only. For GitHub, verify remote repository visibility through `gh repo view` before uploading. Do not create any remote repository as a side effect. For non-GitHub destinations, require an explicit documented trust choice; do not guess that an arbitrary URL is private. Refuse unsupported or public destinations.
- An explicit clone/attach/materialize operation can follow in a separate phase. It must detect collisions before writing private files into a populated public worktree. Do not rely on a raw `git clone` into that nonempty directory.

Do not implement an unrestricted pass-through for arbitrary mutating Git commands. In particular, do not expose `clean`, broad `reset --hard`, arbitrary checkout/restore, or an unsafe force-push convenience mode. There is no need for a new skill initially; CLI help plus a short README section should make this usable from both Claude and Codex.

## Ownership and ignore behavior

The public and private tracked sets must be disjoint. Check both the staged indexes and existing committed ownership where an operation could lose data; a staged deletion must not automatically grant the other repository permission to overwrite a live tracked file. Refuse overlapping paths, file/directory prefix collisions, repository metadata paths, path traversal, and symlinks escaping the intended worktree.

Public ignore configuration should exclude the private manifest and enrolled private paths. Prefer an idempotent managed block in the public common Git directory's `info/exclude` when these rules are local; preserve unrelated entries and account for linked-worktree shared configuration. Where applicable, existing global patterns already ignore paths such as `.envrc`.

Ignore precedence matters: the shared worktree's `.gitignore` applies to both repositories and can override lower-priority `info/exclude` rules. Verify each enrolled private path is actually ignored on the public side. If a tracked public `.gitignore` negates that path, fail with the concrete reason and requested manual correction; do not silently rewrite it or claim exclusion succeeded.

The private side may intentionally track files ignored by the public `.gitignore` or global excludes. Use `git add -f -- <explicit-approved-file-paths>` only after validating manifest membership and ownership; do not use `git add -A`, force-add whole directories, or rewrite the shared root `.gitignore` to simulate a different ignore universe. Ignore patterns do not protect a file already tracked publicly.

Validate the entire private index before committing, including entries someone staged with raw Git outside the wrapper. A private-side pre-commit check may supplement this validation. Chain or integrate with existing user/global hooks instead of overwriting `core.hooksPath`; this machine currently has pnpm-dep-source global hooks. Document that wrappers/ignore patterns are workflow safeguards rather than a security boundary against direct `git add -f` in the public repo.

## Bootstrap and clone behavior

Git has no automatically installed repository-supplied `post-clone` hook. `post-checkout` runs after an ordinary clone, but only hooks installed through a trusted local template or configured hooks path are available at that point. Checked-in hook files are not automatically executable hooks.

Provide an explicit bootstrap/attach command for local excludes and private-store registration. A future opt-in integration with the existing `clone/` helpers can call it, but normal cloning must not fetch credentials or execute arbitrary project-provided setup code. Do not check in a machine-specific local Git config or `info/exclude` file and assume cloning restores it.

## Acceptance tests

Use disposable fixtures under this project's `tmp/`, with synthetic configuration values and isolated Git identities/configuration. No test should read live credential files or create/push a real remote.

1. Initialize public and private repositories sharing a worktree; ordinary `git status` and public HEAD/remotes still refer to the public repository. Repeated init is idempotent; mismatched stores fail.
2. Track a public source file and root/nested private config files in separate histories. Assert the exact tracked filename sets, and prove neither commit contains the other's files. The private manifest and associated public SHA survive restoring the private history into a new fixture.
3. Public/global ignores include `.envrc` and nested deploy configuration. Private `add` can stage exactly those approved ignored files. A root `.gitignore` negation that defeats public exclusion fails explicitly. Enrollment preserves unrelated local exclude entries and does not duplicate managed entries.
4. Reject attempts to enroll public-tracked files, prefix conflicts, symlink escapes, metadata paths, traversal, ambiguous directory expansion, or option/pathspec injection. Validate maliciously pre-staged private index entries before commit.
5. Set conflicting inherited Git selector variables and verify both operations still address the intended private/public repositories without touching the decoy repositories.
6. Inspect the private side without listing public sources as untracked candidates. Materialization refuses to overwrite public-owned or existing untracked files; an explicit benign resume can restore only the intended private paths.
7. Cover linked public worktrees and moves/reattachment, consistent with the documented store-identity policy.
8. Mock GitHub visibility responses: private is accepted for an explicitly requested push; public, unknown, authentication failure, and unsupported destinations fail without uploading. No read, init, add, or commit action implicitly creates/pushes a remote.
9. Bootstrap from a clone fixture without automatically running arbitrary tracked hooks, and preserve existing hook configuration. Run the focused new suite plus relevant existing helpers' tests; record exact commands/results in this spec.

## Delivery

Implement and verify the helper in `~/.rc/git`, document its command examples and limitations, and keep this spec synchronized. Do not use this project as a live credential migration or initialize a private remote for the user as part of implementation. Once complete, move the spec to `specs/done/` with the final corresponding commit.

## References

- [Git repository selectors][git]
- [Ignore sources and precedence][ignores]
- [Hooks, including clone-triggered post-checkout][hooks]
- [Private versus secret gists][gists]
- [Original Codex design notes][design]

[git]: https://git-scm.com/docs/git
[ignores]: https://git-scm.com/docs/gitignore
[hooks]: https://git-scm.com/docs/githooks
[gists]: https://docs.github.com/en/get-started/writing-on-github/editing-and-sharing-content-with-gists/creating-gists
[design]: /Users/ryan/.codex/docs/private-overlays.md
