# Changelog

## 0.4.0 (unreleased)

- **Command hook.** agy asks `neon.py hook` before every shell command of a
  writer, and a command the deny list names is refused before it runs
  (`blocked_commands`). The hook sits in the run folder and is passed with
  `--add-dir`; nothing is written into the project. `hook_warning` says when agy
  never asked it, `hook_changed` is a violation, and the checks after the run
  stay as they were (`command_hook: false` switches the hook off).
- `doctor` checks the config, agy and its version, the models, the quota, uv, the
  project and runs left open, without spending quota. `doctor --probe` asks a
  real writer for one `git add` and says whether the hook stopped it.
- Every result records `agy_version`; `agy_note` says when agy changed since the
  last run.
- `check` reads one or more briefs as a run would: Scope, protected and outside
  paths, left-over placeholders, Acceptance commands and their programs, and
  files shared between briefs or with an active run.
- `run` refuses a brief whose Scope shares files with an active run
  (`SCOPE_OVERLAP`, exit 79) unless it runs with `--worktree`, `--plan` or
  `--force`.
- `run --verify` (and `verify_after_run`) runs the Acceptance commands after a
  clean run; a failing one is `VERIFY_FAILED`, exit 80. The commands are read
  before the writer starts.
- `run --writer auto` uses Neon, or agy's Sonnet when Neon is out of quota
  (`writer_note`). `default_writer` and `config --writer` set the default.
- Writers are configurable (`writers`): Opus 5.5, and Helium and Hydrogen as
  experimental ones, are shipped. Project files cannot add a writer.
- `review` asks another model for a read-only second opinion on a task's whole
  diff and returns a verdict and findings (`review_writer`, `review_effort`).
- New guard `records_changed`: a run that rewrites an earlier run's record, or
  forges one in its own conversation, is a violation. Later rounds read their
  Scope, and `verify` its commands, from those records.
- The `*_model_prefix` keys in a project's `.neon/config.json` are ignored now
  (set them in the skill's `config.local.json`), and a project can raise
  `watch_max_files` but not lower it.
- `stats` shows runs, time, quota and acceptance per writer and effort.
- `init` writes `.neon/GEMINI.draft.md` with the project's test and lint commands
  when there is no `GEMINI.md`.
- Notes on agy re-measured on 1.6.1: curl now works in the sandbox for an allowed
  host; deny rules still stop nothing; plan mode is still unusable headless.
- SKILL.md is shorter; the limits of the guards and the known mistakes moved to
  `references/guards.md` and `references/troubleshooting.md`.

## 0.3.0 (unreleased)

- `run --worktree` (and `isolate_runs`): the writer works in its own git
  worktree; `apply` copies the reviewed change into the working tree, `revert`
  discards it. Fix rounds, `verify` and `diff --task` follow the worktree.
  `fallback-start --worktree` does the same for the Claude Code subagent.
- `run --plan`: a read-only planning round; any change is a violation. It runs
  in agy's auto mode, because plan mode denies every shell command in a
  headless run.
- A command agy denied is named in `denied_tools`, read from the event stream.
- agy runs with `--output-format stream-json`: the conversation id is known
  from the first event, every command the writer ran is recorded with its exit
  code (`commands_run`), and a stopped run keeps the text written so far
  (`partial_report`). `agy_output_format: json` restores the old form.
- `run --structured-report`: a JSON report through agy's `--json-schema`,
  rendered to `report.md` and compared with the diff and the commands that ran
  (`report_check`).
- New guard `outside_changed`: the skill's own folder and the `watch_paths`
  folders are compared before and after a run.
- `conversations` lists the project's agy conversations;
  `clean --conversations` deletes those of the removed runs. `clean` also
  removes the worktrees of removed runs.
- MIT license file.
- New guard `forbidden_commands`: agy does not stop a command its deny list
  names, so the dispatcher checks the list against the commands that ran.
- `--lit` works inside agy's sandbox: uv gets a cache in the run folder and
  the run may read the package index, arXiv and OpenAlex (`lit_allow_hosts`).
  Hosts the sandbox proxy refused are listed as `network_refused`. Hosts can
  be opened only from the skill's own config files, as plain host names;
  network rules in a project's `.neon/` files are ignored.
- Hardening against a writer that edits `.neon/`: paths and worktrees read
  from run records may not leave the repository (also not through a symlink
  or junction) or enter `.git`, `apply` copies only files the worktree really
  changed, `verify` runs the Acceptance commands recorded at dispatch and
  refuses changed or unrecorded ones (`BRIEF_CHANGED`, `NO_DISPATCH_RECORD`),
  briefs that appear during a run are listed (`briefs_added`),
  existing briefs and `.neon/session.json` are protected files, project and
  session config can extend the protected lists but not shorten them, and the
  baseline of a run is held in memory.
- `quota_used` is `null` for a window in which more quota was left after the
  run than before it (the window rolled on), where it used to be negative.
- `agy_add_dirs`: folders outside the repository that the writer's commands
  need, such as the project's Python environment, passed to agy with
  `--add-dir`. agy runs each command where only the workspace is visible, so an
  interpreter outside it was "No such file or directory" (exit 127), and the
  writer reported its checks as impossible. The project names its folders in
  `.neon/config.json` (a protected file; the session layer cannot add any),
  they are named in the writer's prompt and watched as one digest per folder
  four levels down, and a missing folder stops the run (exit 78).
- `run --writer carbon`: Gemini 4 Carbon as a writer, at `low`, `medium` or
  `high` (`gemini-4-carbon-<effort>`; `carbon_effort`, default `high`,
  `carbon_model_prefix`, `config --carbon-effort`). agy counts it in Neon's
  Gemini quota, so it is no fallback: its exit 75 (`CARBON_QUOTA`) points to
  agy's Sonnet, and `xhigh` is refused with a pointer to Neon.
- `run --worktree` no longer fails with `git stash create:` (exit 1) in a
  project that tracks `GEMINI.md`: the worktree's index is refreshed after the
  rules file is copied in.
- A worktree made for a run or a `fallback-start` that failed before the writer
  started is removed again.

## 0.2.0

### Guards
- A deleted tracked file is reported as deleted (it used to count as an edit).
- New git-state guards: local refs (branches, tags, stash), the index and the
  repository config are compared before and after a run. Remote-tracking refs
  are reported without counting as a violation.
- Protected files that git ignores (`GEMINI.md`, `.env*`, the project's
  `.neon` settings) are fingerprinted; a change is a violation.
- A brief without `## Scope` bullets is refused; `--no-scope` opts out.
- Scope matching: `*` no longer crosses folders, `**` does; a folder may be
  named without a trailing slash; backticked paths may contain spaces; `none`
  bullets are ignored.
- Files written by an overlapping run are attributed to it and kept out of this
  run's diff; an abandoned fallback snapshot stops claiming files after
  `fallback_active_max_seconds`.
- Literature downloads under `.neon/lit/` are listed as `lit_changes`.
- Added lines that name an AI tool are listed as `ai_trace_hits` (whole words).
- A repository without a commit, or with merge conflicts, is refused up front.

### Running
- The liveness probe no longer interrupts the process it probes on Windows.
- Timeouts and interrupts stop agy together with every process it started.
- agy's own print timeout is reported as TIMEOUT (124) with the conversation id.
- A quota error is read only from agy's own error channels and confirmed with
  `agy usage`; tool output that mentions "exhausted" no longer triggers it.
- `result.json` is always written and the active record always closed, also
  when the run crashes or is interrupted (`INTERRUPTED`).
- All files are read and written as UTF-8 on every platform.
- Long prompts are handed to agy as a file reference.
- Run ids are unique within a second; the concurrency check is serialised.
- `quota_before`, `quota_after`, `quota_used`, `quota_warning` and
  `tree_dirty_at_start` are recorded.

### Writers
- Neon efforts `low` and `medium` in addition to `high` and `xhigh`.
- `run --writer sonnet`: agy's Sonnet as the first fallback, with its own quota
  buckets and the status `SONNET_QUOTA`.
- A resumed conversation keeps its scope, writer and model.
- A higher 5-hour threshold for `--lit` runs.
- `run --sandbox` and `agy_sandbox`.

### Commands
- New: `status`, `mark`, `diff --task`, `verify`, `revert`, `clean`,
  `fallback-start`, `--version`.
- `collect` records the model, effort and duration of a fallback run.
- `--project` is accepted before or after the subcommand.
- `config --scope user|project|session`; user settings go to
  `config.local.json`, so the tracked `config.json` is never modified.
  Invalid values are refused.

### Other
- agy and uv are found in their Windows install folders.
- A larger deny list (more git writes, Windows deletion commands, more
  package managers), described as best-effort.
- Tests (`tests/test_neon.py`) and a CI workflow for Linux and Windows.

## 0.1.0

Initial version.
