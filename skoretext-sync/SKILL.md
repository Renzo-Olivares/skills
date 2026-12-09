---
name: skoretext-sync
description: "Syncs the SkoreText / SkUnicode_apple work between Skia and Flutter: finds the active Skia Gerrit CL chain, rebuilds the Skia fork's `skoretext` branch on upstream main, rebases the Flutter `skoretext` branch and the branches built on it onto upstream master, regenerates their Skia DEPS pins, runs checks and pushes. Use when asked to sync, update, rebase or check the skoretext branches, when a Skia roll has put their pull requests into conflict, or from a scheduled daily run."
---

# SkoreText branch sync

Keeps one Skia fork branch and several Flutter fork branches current with a chain of Skia Gerrit CLs and with both upstreams. `scripts/skoretext_sync.py` does every step that needs no judgement. You handle conflicts and failed checks, then tell the script to continue.

## What the branches look like

| Repo | Branch | Shape after a sync |
|---|---|---|
| Skia fork | `main` | Fast-forwarded to upstream `main`. |
| Skia fork | `skoretext` | Upstream `main` plus the open CLs of the chain, cherry-picked in order. |
| Flutter fork | foundation branch (optional) | Upstream `master` plus feature commits that need nothing from the CL chain. No pin: it builds against the Skia that upstream Flutter uses. |
| Flutter fork | `skoretext` | The foundation branch when one is configured, otherwise upstream `master`; plus the feature commits that need the chain; plus one generated pin commit that points the Skia dependency entry in `DEPS` at the Gerrit ref of the chain's tip CL. |
| Flutter fork | each derived branch | The foundation branch or `skoretext`, whichever it is listed under, plus that branch's own commits. |
| Flutter fork | `skoretext-custom` | `skoretext` plus one generated commit that points `DEPS` at the Skia fork and the new Skia `skoretext` commit. |

Rules the script follows:

- The chain is found from a remembered tip CL, never from CL titles. A new open CL stacked on the tip becomes the new tip. `DO NOT SUBMIT` CLs on top are left out.
- Skia `skoretext` first tries the latest patchset of every CL, including new CLs they now sit on. If that hits a conflict you may not resolve, it falls back to the patchsets the tip CL was built on.
- Pin commits are dropped and regenerated, never rebased. They edit only the Skia dependency entry in `DEPS` and leave the `skia_revision` variable at its upstream value. The upstream Skia roller rewrites that variable several times a day, so a pin written there would put the branches into conflict after every roll.
- Pushes use `--force-with-lease`. The old tip of every pushed branch is saved under `refs/skoretext-sync/backup/<run>/<branch>` first.
- Branches are pushed from the bottom up, each as it passes: the foundation branch, the branches built on it, Flutter `skoretext`, then the branches built on that. A branch whose lower branch is blocked waits with it. Skia `skoretext` and `skoretext-custom` are pushed together.
- All work happens in two sync worktrees under the sync home. Normal checkouts are not switched or stashed. A clean checkout that sits on a rewritten branch is moved to the new tip.

## Setup (once per machine)

The sync home is `$SKORETEXT_SYNC_HOME`, or `~/skoretext-sync` when unset. It holds `config.json`, `state.json`, `sync-log.jsonl`, check logs and the two worktrees.

```
python3 <skill_dir>/scripts/skoretext_sync.py init \
    --skia-repo <path to Skia checkout> \
    --flutter-repo <path to Flutter checkout> \
    --tip-change <Gerrit change number at the top of the chain>
```

Both checkouts need an `origin` remote (the fork) and an `upstream` remote. Branch names, remote names, the Gerrit host and the age limit for `check` can be changed in `config.json`; the defaults are at the top of the script.

### Settings the user decides

These are in `config.json`. Changing any of them is the user's decision; never change them yourself.

- **`engine_deps`** (default `"sync"`): the engine formatting check and `gn_test.py` need the engine's dependencies. With `"sync"`, each run starts by running `gclient sync` in the Flutter sync worktree at the upstream commit. The first time this downloads tens of gigabytes; later runs fetch only what changed, and the step is skipped when upstream `DEPS` is unchanged. It needs `gclient` on the `PATH` (or its path in the `gclient` setting). With `"none"`, the worktree stays a plain checkout and those two checks are skipped.
- **`push_hooks`** (default `"run"`): the Flutter repository's pre-push hook repeats the engine formatting check. With `"run"`, the hook runs when pushing from a sync worktree. With `"skip"`, it is not run for those pushes.
- **`sync_skia_fork`** (default `true`): with `false`, the Skia fork and `skoretext-custom` are left alone and only Flutter `skoretext` and the derived branches are synced.
- **`flutter.foundation_branch`** (default: none) and **`flutter.foundation_derived_branches`**: name a foundation branch and the branches built on it. Use this when part of the feature work is already usable with upstream Skia and should be tested without the chain's pin. With a foundation branch set, `flutter.derived_branches` lists only the branches built on `skoretext`.

A skipped check is covered only by CI on the pushed branches, and is listed under `checks_skipped` in the result.

Local operations in a sync worktree (checkout, cherry-pick, commit, rebase) always run with repository hooks off. Those hooks only print reminders.

## Commands

Run the script as `python3 <skill_dir>/scripts/skoretext_sync.py <command>`. Treat it as a tested black box: run it, and read its source only when it reports an error you cannot explain.

| Command | Use |
|---|---|
| `check` | Read-only. Reports whether a sync is needed and why. Fetches the upstream remotes; changes no branch. |
| `run` | Starts a sync. Discards any unfinished earlier run. `--no-push` rebuilds and checks but pushes and moves nothing. `--edit` and `--take` are for changing the branches themselves; see below. |
| `continue` | Resumes after you resolved what the script was waiting for. `--push` pushes a run started with `--no-push`. |
| `cannot-resolve --reason "..."` | The waiting step is not yours to resolve (see the judgement rules). |
| `status` | Shows an unfinished run and what it waits for. |
| `abort` | Drops an unfinished run. Pushed branches stay as they are. |
| `cleanup` | Deletes the two sync worktrees, including the engine dependencies, and the check logs. Keeps the config, state, sync log and backup refs. The next run recreates the worktrees and downloads the dependencies again. Run it only when the user asks for it. |
| `undo --run <id>` | Restores the branches that run pushed. Run ids are in `sync-log.jsonl`. |

Every command prints one JSON object on stdout. Progress goes to stderr.

| Exit code | Meaning | What you do |
|---|---|---|
| 0 | Done | Write the report. |
| 3 | Needs you, the agent | Resolve the step named in the output, then `continue` or `cannot-resolve`. |
| 4 | Finished what it could; some branches wait for the user | Write the report and say what each waiting branch needs. |
| 2 | Error | Report the error text. Do not retry in a loop. |

## Procedure

1. Run `run`.
2. While the exit code is 3, handle the step in the output (`unit`, `kind`, `worktree`, `detail`), then run `continue` or `cannot-resolve`. Repeat until the exit code is 0, 2 or 4.
3. Write the report from the final JSON.

### When `kind` is `conflict`

A cherry-pick stopped in `worktree`. `detail.files` lists the conflicted files and `detail.subject` names the commit being applied.

1. Read each conflicted region and both sides' intent. `git -C <worktree> diff` shows the conflict; `git -C <worktree> log -1 -p CHERRY_PICK_HEAD -- <file>` shows what the commit meant to change.
2. Decide with [references/judgement.md](references/judgement.md) whether the conflict is mechanical.
3. If it is mechanical, edit the files, `git -C <worktree> add <file>` for each, and run `continue`. Do not run `git cherry-pick --continue` yourself.
4. If it is not, run `cannot-resolve --reason "<one sentence>"`. For Skia's first attempt this starts the fallback; otherwise the branch is marked as waiting for the user and the run moves on.

### When `kind` is `checks`

The branch was rebuilt but a check failed. `detail.failures` lists each failed check with its command, working directory, log file and the end of its output.

1. Read the log. Decide with [references/judgement.md](references/judgement.md) whether the fix is yours to make.
2. If it is, fix the files in `worktree` and commit each fix with `git -C <worktree> commit --fixup=<commit that owns the code>`. The script folds fixups into their commits and re-runs the checks on `continue`. A fixup can only name one of the commits the waiting branch itself adds (`git -C <worktree> log --oneline <detail.base>..HEAD` lists them). If the code belongs to a commit of the branch underneath, the fix is not yours to make here.
3. If it is not, run `cannot-resolve --reason "<one sentence>"`.

The checks are:

- `prepare`: builds the Flutter tool and resolves packages.
- `dart-format` and `dart-analyze`: `dart format` and `dart analyze --fatal-infos` on the Dart files the branch changes.
- `tests-<package>`: the test files the branch changes, plus the files listed under `extra_tests` in the config when the branch changes Dart code in their package. By default that is `args_test.dart` of the Flutter tool, which checks the help text of every command-line option.
- `gn-test`: `engine/src/flutter/tools/gn_test.py`, when the branch changes the `gn` script.
- `engine-format`: `et format --dry-run`, when the branch changes files under `engine/`. To fix a failure, run `engine/src/flutter/bin/et format` in the worktree and commit the result as fixups.
- The Skia name check: every Skia source list, define and file named by Flutter's Skia build files must exist in the Skia revision the branch builds against. For `skoretext` that is the pinned Gerrit ref; for the foundation branch it is the Skia revision upstream Flutter uses.

A failure of `prepare` is an environment problem, and a failure of the Skia name check is not fixable by you; in both cases the branch waits for the user.

### When `kind` is `edit`

This happens only in a run started with `run --edit`, which the user asks for when a branch that carries feature commits needs a change (for example a fix for a CI failure). `run --edit` stops at `skoretext`; `run --edit <foundation branch>` stops at the foundation branch. The script has rebuilt that branch in `worktree` and stopped before its checks.

1. Make the change the user asked for, and nothing else.
2. Commit a change to code that an existing commit of this branch owns with `git -C <worktree> commit --fixup=<that commit>`. Commit genuinely new work as a normal commit.
3. Run `continue`. The script folds the fixups into their commits, runs the checks, and rebuilds every branch built on this one so they pick up the change.

Never start a run with `--edit` on your own, and never in an unattended run.

### Moving commits between branches (`run --take`)

`run --take <branch>=<commit>` rebuilds a branch from the commits of `<commit>` instead of from the branch's own tip. The user asks for it after re-cutting commits by hand, for example to move part of the work from `skoretext` down into a foundation branch. It may be given once per branch. The branch's old tip is still backed up and the push still uses `--force-with-lease`. A branch that does not exist yet is created; `undo` does not delete a branch a run created.

Never start a run with `--take` on your own, and never in an unattended run.

## Running unattended

In a scheduled run nobody can answer questions. Do not ask any. Wherever these instructions say a step is not yours to resolve, use `cannot-resolve` and let the run continue with the other branches. Never weaken a check, skip a hook or push by hand to get a run to finish.

In an interactive run you may instead show the user the conflict or failure and ask how to resolve it, then apply their answer and `continue`.

## Report

Write the report from the final JSON. Lead with the outcome in one sentence, then:

- **Branches**: one line each with its status (`pushed`, `unchanged`, `blocked`), the branch it is built on (`built_on`) and old and new commit. For a blocked branch, give the `note` and what the user has to decide. Say so when a branch was rebuilt from other commits (`taken_from`).
- **Chain**: the tip CL and patchset, whether Skia used the latest patchsets or the fallback (and why), and anything in `newer_patchsets` and `notes`.
- **Conflicts fixed**: every entry in `conflicts_fixed`, with the files and one sentence on how you resolved each.
- **Checks**: the checks that ran, and every entry in `checks_skipped` with the reason.
- **Staleness**: `stale.behind_flutter_pin` is how many Skia commits the Gerrit ref's base is behind the Skia revision that Flutter's upstream `master` pins. Say this number; a large one means CI on `skoretext` and the branches built on it compiles current engine code against an old Skia. The foundation branch and the branches built on it are not affected.
- **Undo**: the run id, and that `undo --run <id>` restores the pushed branches.
- **Warnings**: everything in `warnings`.

## Engine build (only when the user asks)

The script does not build the engine. When the user asks for a build of `skoretext-custom`, do it in their normal Flutter checkout after a sync has pushed, because the build fetches the Skia commit from the fork:

1. Confirm the normal checkout has no uncommitted changes, and note its current branch.
2. Check out `skoretext-custom`, run `gclient sync`, and build the engine targets the user names with their usual build directories.
3. Report the result, then return the checkout to the branch it was on. Tell the user that the engine dependencies now match `skoretext-custom` until the next `gclient sync`.

## Do not

- Upload anything to Gerrit.
- Edit a pin commit by hand, or rebase one.
- Push, reset or check out branches in the user's normal checkouts yourself.
- Add CLs to the chain because their titles look related.
