# `git mirror`: work in a private repo, publish its `main` to a public one

Status: built 2026-12-20 (`git_helpers/mirror.py`, `mirror/git-mirror`, `test/mirror_test.py`; README "Private work, public `main`"). Not done here: the global `CLAUDE.md` section (see Docs), which is the user's to approve.

## As built

Where it goes beyond the design below, or settles something it left open:

- `init` takes `-b`/`--branch` for a branch other than `main`. Both remotes must be GitHub repositories, since nothing else can confirm who sees them.
- `init` also sets `branch.main.pushRemote` when `remote.pushDefault` (or an existing `pushRemote`) would send a bare `git push` somewhere other than the private remote.
- `init` and `status` find out whether the guard runs by having Git run its `pre-push` hook (`git hook run`, Git 2.36+) with nothing to push. That covers a global `core.hooksPath` that doesn't chain, as well as one set by the repository.
- Tags need `mirror.tags=true`, from any config scope, so `git -c mirror.tags=true push` allows one push. An existing public tag can't be moved.
- Destinations are compared by host and path, with SSH host aliases resolved by `ssh -G`. A repository's old name on GitHub, which redirects, isn't recognized.
- The overlay check reads every store registered in the repository's config, committed and staged. If one can't be read, it refuses.
- `status` and `publish` show author addresses, which also become public.

## Two patterns

There are two public/private splits. `git private` covers the first; this spec is the second.

| | Overlay (`git private`) | Mirror (`git mirror`) |
|---|---|---|
| What's private | Files: configs, plans | The process: branches, proposals, discussion |
| Private repo holds | Only those files, with their own history | The whole project |
| What goes public | None of it | `main`, as the same commits; the site deploys from it |
| Private repo's name | `<name>-private` (older ones: `-config`) | `<name>-dev` |

They're independent, and one checkout can have both: an overlay belongs to the checkout, not to either GitHub repo. It keeps its own repo even next to a mirror. Everything on a mirror's `main` becomes public, and keeping overlay commits on a branch of `<name>-dev` would put them in the checkout's own object store, one mistyped push from the public repo.

Rules for a mirror:

- Work happens in `<name>-dev`. Its `main` is clean: branches are squashed on the way in.
- Publishing is a fast-forward push of those same commits to the public repo's `main`. Nothing is squashed or amended between the two, so they never diverge. A public push can't be undone; fixes are new commits.
- The public repo has one branch, `main`, and deploys production from it. The private repo only builds previews. Workflows are in both repos (same commits), so each job needs `if: github.repository == '<org>/<name>'` (or `-dev`).

## Why a tool

With plain remotes, nothing stops a stray `git push <public> <branch>`. GitHub's free plan has no rulesets on private repos, so squash-only can't be enforced there either.

## Commands

Suggested surface, following `git private` (Click, `uv run` shebang, logic in `git_helpers/mirror.py`):

- `git mirror init [-c] <private-remote> <public-remote>`: record the pair in the checkout's local config (say `mirror.private`, `mirror.public`, `mirror.branch`), set local `main` to track the private remote, and install the guard. Works on an existing pair; repeating it is a no-op; a conflicting config fails. Check with `gh repo view` that one is private and the other public. `-c`/`--create`: create the missing private `<name>-dev` from the public repo; without it, never create a repo.
- `git mirror status`: what's on the private `main` but not public, whether the two have diverged, and any extra branches or tags on the public repo.
- `git mirror publish [-n] [-y]`: fetch both, run the checks, list the commits about to go public, confirm, then push that exact SHA to the public `main`. It's public and may deploy, so it asks unless `-y`; without a TTY and without `-y`, it refuses.
- `git mirror check`: the checks on their own, reading pre-push's stdin format. The hook calls this, so the rules live in one place.

## Guard

For a push whose destination is the public repo, refuse unless all of these hold:

1. The ref is `refs/heads/main`. No other branches; no deletion. Tags: only with an explicit flag or config, and only on commits already public.
2. The new commit is on the private remote's `main` as it is now (ask the remote, not a stale tracking ref). Fail closed if it can't be read.
3. It's a fast-forward of the public `main`, forced or not.
4. No merge commits in the range: they carry a branch's own history along.
5. No commit in the range touches a path enrolled in `git private`.

Match the destination by the repo it resolves to, not by remote name: a push by URL, or over `https` instead of `ssh`, must be caught too. Leave pushes to other remotes alone (EC2 nodes etc.).

Known limit: fast-forwarding an unsquashed branch into the private `main` looks like ordinary commits. Listing the commits in `publish` is what catches that.

**Installing the hook:** `core.hooksPath` is global here (`~/.config/pnpm-dep-source/hooks`), and its `pre-push` chains to `$(git rev-parse --git-common-dir)/hooks/pre-push`, so installing into the repo's own `hooks/` works. Don't set a local `core.hooksPath`; that would turn off the `pds` check. If a `pre-push` already exists and isn't ours, stop and say so. If the repo sets its own `core.hooksPath` (husky etc.), the guard wouldn't run: detect it and say so.

## Tests

Local bare repos under `tmp/` as the two remotes; no network and no real repos. The GitHub visibility check needs a stub. Assert exact messages and resulting refs.

- `publish`: normal; nothing to do; diverged; `-n`; no TTY without `-y`.
- Each guard rule refuses, with plain `git push` and with `-f`, by remote name and by URL: another branch, a tag, deletion, a commit not on the private `main`, a rewind, a merge commit, an overlay file.
- A new branch sitting at an unpublished `main` must not block publishing. (Easy to get wrong when checking for unsquashed branches.)
- Private remote empty or unreachable: refuse.
- `init`: idempotent; a foreign `pre-push` hook; a local `core.hooksPath`; a linked worktree.

## Docs

1. README: a section next to "Private configuration beside public source", with the table above.
2. The global `~/.claude/CLAUDE.md`, under "Git Usage Conventions". Suggested text:

```markdown
### Public/private repo pairs
Two independent patterns; a checkout can use both.
- **Overlay** (`git private`, in `~/.rc/git`): private *files* (configs, plans) beside a public checkout, with their own history in a private `<name>-private` repo.
- **Mirror** (`git mirror`, in `~/.rc/git`): private *process*. Work, branches and proposals live in private `<name>-dev` (remote `d`), whose `main` only gets clean, squashed commits. `git mirror publish` fast-forwards those same commits to the public `<name>`, which has only `main` and deploys production. Never squash or amend between the two, and never push another branch to the public repo.
- Default for new sites: a public repo with public deploys, plus a `-dev` mirror once there's work to keep private.
```
