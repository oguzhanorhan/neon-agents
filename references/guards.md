# What protects a run, and what it cannot see

Statements about agy were measured on agy 1.6.1 (Windows, `--mode auto`). agy
updates itself: every result records `agy_version`, `agy_note` says when it
changed, and `doctor --probe` tests the command hook again.

## The three layers

1. **The command hook** (`command_hook`, on by default). agy asks
   `neon.py hook` before every shell command, and the hook refuses what the
   deny list names. The writer is told why, and the result lists it under
   `blocked_commands`. The hook lives in the run folder and reaches agy through
   `--add-dir`, so nothing is written into the project. Measured: `git add` and
   `Remove-Item` were both stopped before they ran.
2. **The deny list, checked after the run** (`forbidden_commands`). agy's own
   deny rules do not stop a command: with the rules loaded, `Remove-Item` ran.
   agy's sandbox is no substitute: it refused `git add` (no write to
   `.git/index.lock`), but on agy 1.5.30 a second try staged the file. The
   dispatcher compares the commands in agy's event stream with the rules it
   built before the run.
3. **The state guards.** Files, git state and watched folders are compared
   before and after the run. They catch the effect, however it came about, and
   they are the layer to rely on.

The hook is a brake, not a wall. agy lets a command through when a hook fails,
and both the hook and the check after the run read command names, not a shell:
a program behind a path, inside `$(...)` or a script block, or handed to another
shell (`cmd /c`, `powershell -Command`, `bash -c`) is recognised; an alias the
list does not name, a script or an encoded command is not. `hook_warning` means
that the writer ran commands and the hook was never asked. `hook_changed` means
that the hook's files were edited during the run. If the rules (`deny.json`) no
longer match the digest in the hook's command line, the hook refuses every
command. Its definition, `hooks.json`, is within the writer's reach as well; an
edit there is reported only after the run.

## What the guards cannot see

- **Writes outside the repository**, except in watched folders. The skill's own
  folder is always compared; `watch_paths` in `.neon/config.json` adds others
  (by size and time, up to `watch_max_files` files each), and every
  `agy_add_dirs` folder is compared by one digest per folder four levels down
  (bytecode caches skipped). Use `--sandbox` when this matters.
- **An isolated run's writes to the main working tree**: its guards look at the
  worktree.
- **git-ignored files other than the protected ones** (build outputs, caches,
  data folders). Add paths that matter to `protected_paths`.
- **A refused download that leaves no trace.** `network_refused` lists what the
  sandbox proxy logged: curl and Python clients get a 403 and the host is
  listed. `Invoke-WebRequest` fails earlier, with a certificate error, and
  nothing is listed.
- **Your own edits during a run** look like the writer's. A brief you add is
  fine (`briefs_added`); one you edit is flagged under `protected_changed`.
- **Two scopes that meet only in a file nobody has written yet.** `check` and
  `run` compare the files that exist and the paths a Scope names outright, not
  two globs with each other.
- **The Claude Code subagent's commands.** Neither the hook nor
  `forbidden_commands` covers that writer; the state guards do.
- **What `--verify` runs.** The Acceptance commands are the ones recorded before
  the writer started, but the code they execute is the writer's, before anyone
  has read it.
- **A writer that sets out to deceive.** Everything under `.neon/` is within its
  reach. The dispatcher keeps the baseline of a `run` in memory, records the
  Acceptance commands first, flags an earlier record that a run rewrote
  (`records_changed`), refuses record paths that leave the repository and lets no
  project file switch a guard or the hook off. But a process the writer leaves
  behind can write after the comparison, a fallback run's baseline
  (`fallback-start` ... `collect`) is on disk, and a forged "active run" record
  could claim someone else's files. For code you do not trust at all, use
  `--sandbox` or a container.

## Refused hosts

In a `--lit` run, `network_refused` names papers or packages the writer could
not fetch. Add a host to `lit_allow_hosts` in the skill's `config.local.json` if
the user agrees, and run again; files inside the project cannot open a host.
`paper-finder` tries several sources per paper, so a host can be listed although
the paper arrived from another one: check `lit_changes` first. See
`science.md`.
