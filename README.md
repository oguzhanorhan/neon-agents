# neon-agents

A Claude Code skill in which **Claude plans and reviews, and Gemini 4 Neon writes
the code**. Neon runs through the Antigravity CLI (`agy`). When Neon's quota runs
out, the same task moves to **Sonnet 5.5**: first agy's own Sonnet, then a
Claude Code subagent. Opus can give a second opinion on a finished change.

It was built for scientific code (computational physics), where a second model
that writes and a first model that checks is worth the extra step. Neon can also
search arXiv and OpenAlex and read papers through agy's science plugins. The
workflow itself is not tied to physics: the brief's Physics section can hold any
domain's specification.

## How it works

```
 you ──► Claude (orchestrator) ──brief──► Neon (writer, via agy)
              ▲                               │
              └──── diff + report + guards ◄──┘
        if Neon's quota is out ──► agy Sonnet ──► Sonnet 5.5 subagent (same brief)
```

1. Claude writes a **brief** for each task: goal, physics, allowed files,
   acceptance tests and report format.
2. `scripts/neon.py` checks the brief, sends it to the writer, then records the
   changed files, the report and the result of every guard.
3. Claude reads the diff, re-runs the acceptance commands itself and checks
   every cited source. If something is wrong, Claude sends a fix round into the
   same conversation.
4. Only Claude commits. Writers never run git write commands.

## Requirements

| | Needed for |
|---|---|
| [Claude Code](https://claude.com/claude-code) | everything |
| [Antigravity CLI](https://antigravity.google/docs/cli/install) (`agy`), signed in | every writer except the Claude Code subagent |
| Python 3.10+ and git | `scripts/neon.py` (standard library only) |
| [uv](https://docs.astral.sh/uv/) | only for literature mode (`--lit`) |
| `OPENALEX_API_KEY` in `~/.env` | optional; more reliable paper downloads |

## Install

```bash
git clone https://github.com/oguzhanorhan/neon-agents.git ~/.claude/skills/neon-agents
```

Restart Claude Code. The skill appears as `neon-agents`. Any other skills
folder works too: the script finds its own files, and `SKILL.md` refers to the
skill's base directory, not to a fixed path.

On Windows, run the commands below with `python` instead of `python3` (there
`python3` can be the Microsoft Store stub). The script reads and writes UTF-8
whatever the system code page is.

## Set up a project

From the project's root:

```bash
python3 ~/.claude/skills/neon-agents/scripts/neon.py init
```

This creates `.neon/` for briefs and run records, and adds `GEMINI.md`, `.neon/`
and `.licenses/` to `.git/info/exclude`. That file is local to your clone, so
none of them is ever committed. The repository needs at least one commit: the
guards compare against it.

Then write a `GEMINI.md` in the project root, starting from the draft `init`
left in `.neon/GEMINI.draft.md`: the template with the test and lint commands it
found in `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod` or the
`Makefile`. `neon.py doctor` says whether anything is still missing. `GEMINI.md` is the rulebook for all writers: test commands,
conventions, files that must not be touched, and the contracts that the tests
pin. agy loads it automatically. The Claude Code fallback is told to read it.

**Your code leaves your machine.** A writer can read every file in the
repository, and what it reads goes to the model provider behind it (Google for
Neon, agy's Claude provider for agy Sonnet). Do not use the skill on a
repository that holds credentials, personal data or results you may not share,
or keep those outside the repository.

## Use

In Claude Code, describe the work and ask for Neon. For example:

> Use neon agents: add a Read–Shockley grain-boundary energy function with tests.

Claude writes the brief, dispatches it, reviews the result and reports back.

**Effort.** Neon and the Claude Code subagent default to `xhigh`; Carbon and
agy's Sonnet to `high`, their maximum. Neon takes `low`, `medium`, `high` or
`xhigh`.

**Carbon.** Gemini 4 Carbon writes when asked (`run --writer carbon`), with the
same guards and result format, at `low`, `medium` or `high`. It uses Neon's
Gemini quota, so it is an alternative writer, not a fallback.

**Other writers.** `--writer opus`, `helium` and `hydrogen` come from `writers`
in the config; the last two are experimental. `--writer auto` starts with Neon
and moves to agy's Sonnet when Neon is out of quota. To add an agy model, put it
in `config.local.json` in the skill folder:

```json
{"writers": {"mymodel": {"model_prefix": "name-in-agy-models-", "efforts": ["low", "high"],
                         "effort": "high", "quota": "gemini"}}}
```

The model name is the prefix plus the effort; `quota` is `gemini` or `claude`,
the group agy counts the model in. `doctor` checks that agy offers it.

**Second opinion.** `neon.py review --run <id>` lets another model (Opus by
default) read the brief and the task's whole diff. It may not change a file, and
it returns a verdict and findings with file and line. Claude checks each finding
before acting on it. In a trial, Opus at `low` found a planted bug (a list sorted
in place) in 13 seconds, for 7.5 % of the 5-hour quota agy's Sonnet also uses, so
it is meant for changes where a missed bug is costly.

| Say | Effect |
|---|---|
| `effort=high` | both writers use `high` for this session |
| `neon=medium`, `carbon=low` or `sonnet=high` | only that writer changes |
| "for this project" | Claude runs `neon.py config --scope project --neon-effort high` |
| "make it permanent" | Claude runs `neon.py config --neon-effort high --sonnet-effort high` |

**Literature mode.** For new physics, Claude first sends a research brief with
`--lit`. Neon searches arXiv and OpenAlex, downloads the papers to
`.neon/lit/papers/`, and reports equations with their sources. Claude checks
those sources against the PDFs before any code is written. See
`references/science.md`.

## Safety

Three layers. A **deny list** names deletions, git write commands and package
installs (`agy-settings.json`; add project rules in `.neon/agy-settings.json`).
agy does not enforce it for the commands it runs in its sandbox (measured on
1.5.30 and 1.6.1), so the dispatcher does. First, a **command hook**: agy asks
`neon.py` before every shell command, and a command on the list is refused before
it runs (`blocked_commands`). Second, the list is checked again after the run
against the commands agy's event stream recorded, because agy ignores a hook that
fails; a match is a violation (`forbidden_commands`). The third layer is what you
rely on: **guards that compare the repository before and after every run**,
whoever the writer was.

- **Files.** Changed outside the brief's `## Scope`; deleted, tracked or
  untracked; and changes to protected files that git ignores (`GEMINI.md`,
  `.env*`, `.neon/agy-settings.json`, `.neon/config.json`; extend the list
  with `protected_paths`).
- **git state.** A moved `HEAD`, a branch switch, any created, moved or deleted
  branch, tag or stash, a changed index (something was staged) and a changed
  repository config. A moved remote-tracking ref is reported without counting
  as a violation, because a fetch does that.
- **Scope is required.** A brief without `## Scope` bullets is refused (exit
  code 78), because nothing could be checked. Files written by another run that
  overlapped in time are listed under `attributed_to_other_runs` and kept out
  of this run's diff. A brief whose Scope shares files with a run that is still
  active is refused (exit code 79) unless it runs in its own worktree.
- **Quota check before every dispatch.** Below 5 % of the 5-hour quota (15 % for
  a literature run) or 2 % of the weekly quota, the run stops with exit code 75
  and the task moves to the next writer. A quota-looking error during a run
  counts only when `agy usage` confirms it. If the quota cannot be read, the
  run starts and says so in `quota_warning`.
- **Timeouts and interrupts stop everything.** When agy reaches its time limit
  the run ends with exit code 124 and keeps its `conversation_id`, so it can be
  resumed. If agy hangs, or the script is interrupted, it stops agy together
  with every process agy started.
- **A result is always written.** `result.json` exists and the run is marked
  finished even when the script fails or is interrupted part-way.
- **Silent failures are caught.** agy can exit 0 with an empty reply when a tool
  was denied; the script reports this as exit code 76.
- **Undo.** `revert --run <id>` puts the files a run changed back to their
  state before it, byte for byte, and leaves files you edited since alone.
- **Watched folders outside the repository.** The skill's own folder (the
  dispatcher, its deny list, its settings) is compared before and after every
  run; `watch_paths` adds other folders. A change is a violation.
- **Isolation on request.** `run --worktree` gives the writer its own git
  worktree. Nothing reaches your working tree until you `apply` the reviewed
  change, and parallel tasks can no longer mix their diffs.
- **Claims are checked.** agy's event stream records every command the writer
  ran, with its exit code (`commands_run`). With `--structured-report` the
  report is JSON, and the files and commands it claims are compared with the
  diff and with that list (`report_check`).

**What this is not.** The guards catch a writer's mistakes and broken rules.
They are not a security boundary against a writer that sets out to deceive:
it runs with your rights and can reach everything under `.neon/`. The
dispatcher limits what that buys (the baseline of a run is held in memory,
the Acceptance commands `verify` and `--verify` run are recorded before the writer starts,
paths read from run records may not leave the repository, and files inside
the project cannot switch a guard off), but for code or prompts you do not
trust, run with `--sandbox` or inside a container.

What the guards cannot see: writes outside the repository that are not in a
watched folder, git-ignored files that are not on the protected list, and your
own edits made while a run was active (they look like the writer's).
`run --sandbox` passes agy's sandbox flag for the first. The full list is in
`references/guards.md`.

**Updates of agy.** agy updates itself, and its behaviour has changed between
versions. Every result records `agy_version`, the first run after an update says
so in `agy_note`, and `neon.py doctor --probe` tests the command hook with a
small real dispatch.

## Commands

Claude runs these for you. They are listed here for reference and debugging.

```bash
N="python3 ~/.claude/skills/neon-agents/scripts/neon.py"
$N init                                    # prepare the current project
$N doctor [--probe]                        # what is missing or outdated; --probe tests the command hook
$N quota [--writer sonnet] [--lit]         # exit 75 = do not use that writer
$N check --task .neon/tasks/T.md           # read the brief as a run would, without quota
$N run --task .neon/tasks/T.md [--effort high] [--lit] [--writer auto|carbon|sonnet|...] [--sandbox]
$N run --task .neon/tasks/T.md --verify    # run the Acceptance commands after a clean run
$N run --resume <conversation_id> --message-file fix.md   # scope, model, worktree: that conversation's last run
$N run --task .neon/tasks/T.md --plan      # read-only planning round, no edits
$N run --task .neon/tasks/T.md --worktree  # isolated: the change stays in .neon/worktrees/<run_id>
$N apply --run <run_id> [--force]          # copy an isolated change into the working tree
$N run --task .neon/tasks/T.md --structured-report   # JSON report, checked against the diff
$N status                                  # recent runs, review decisions, active runs
$N conversations                           # the project's agy conversations and their runs
$N verify --run <run_id>                   # run the brief's Acceptance commands
$N diff --task .neon/tasks/T.md            # one diff across all rounds of a task
$N review --run <run_id> [--writer opus] [--effort low]   # second opinion, read-only
$N mark --run <run_id> --state accepted    # or rejected
$N stats [--days 30]                       # cost and acceptance per writer and effort
$N revert --run <run_id> [paths] [--force]
$N fallback-start --task .neon/tasks/T.md  # snapshot + prompt for the Sonnet subagent
$N collect --run <run_id> --report-file reply.md   # after that subagent
$N clean [--keep-days 14] [--dry-run] [--conversations]   # old runs, worktrees, optionally agy conversations
$N config [--scope user|project|session] [--writer ..] [--neon-effort ..] [--weekly-min ..]
$N --version
```

`--project <dir>` works before or after the subcommand. `snapshot` and
`fallback-prompt` still exist; `fallback-start` does both.

Each run leaves `.neon/runs/<run_id>/` with `result.json`, `report.md`,
`changes.diff`, `prompt.md`, the agy logs and `agy_events.jsonl`, agy's event
stream. Because of that stream a run that is stopped half-way still has its
conversation id and the text it had written so far.

| Exit | Meaning |
|---|---|
| 0 | done; ready for review |
| 1 | error or interrupted; see `error` and `note` in `result.json` |
| 75 | that writer's quota is exhausted; use the next fallback |
| 76 | empty reply; a command was denied in headless mode |
| 77 | guard violation (scope, deletion, protected file, git state) |
| 78 | missing `GEMINI.md`, `agy` or `uv`; a repository without a commit; an invalid config value; a brief without `## Scope`; or a failed `check` or `doctor` |
| 79 | too many agy runs active (default limit 2), or an active run holds files of this Scope |
| 80 | the run is clean, but an Acceptance command failed (`--verify`) |
| 124 | timeout; resume the `conversation_id` or split the task |

## Configuration

Settings are layered, later wins: built-in defaults, `config.json` (shipped),
`config.local.json` in the skill folder (this machine; written by
`neon.py config`, ignored by git, so `git pull` never conflicts), the project's
`.neon/config.json` (`config --scope project`), and `.neon/session.json`
(`config --scope session`, expires after `session_override_hours`). Invalid
values are refused with exit code 78. A layer can add to `protected_paths` and
`watch_paths` but not shorten them, can switch `agy_sandbox` on but not off,
and the session layer only carries the default writer, efforts, thresholds, the
timeout and the concurrency limit. Network access, models and the command hook
are never set from inside the project: `lit_allow_hosts`, `writers`, the
`*_model_prefix` keys and `command_hook` there are ignored, and so are `read_url` and `execute_url`
rules in `.neon/agy-settings.json`. Folders for the writer's commands
(`agy_add_dirs`) come from the project's `.neon/config.json` or the skill's
files, never from the session layer.

| Key | Default | Meaning |
|---|---|---|
| `neon_effort` | `xhigh` | `low`, `medium`, `high` or `xhigh` |
| `carbon_effort` | `high` | effort of Carbon (`low`, `medium`, `high`) |
| `sonnet_effort` | `xhigh` | effort of the Claude Code Sonnet subagent |
| `agy_sonnet_effort` | `high` | effort of agy's Sonnet (`low`, `medium`, `high`) |
| `neon_model_prefix` / `carbon_model_prefix` / `agy_sonnet_model_prefix` | `gemini-4-neon-` / `gemini-4-carbon-` / `claude-sonnet-5-5-` | model name = prefix + effort; change these when agy renames a model |
| `default_writer` | `neon` | used when `run` names no `--writer`; `auto` is allowed |
| `writers` | `opus`, `helium`, `hydrogen` | further agy models by name: `model_prefix`, `efforts`, `effort`, `quota`; only in the skill's own config files |
| `review_writer` / `review_effort` | `opus` / `low` | who gives the second opinion |
| `command_hook` | `true` | refuse the writer's forbidden commands before they run; only in the skill's own config files |
| `verify_after_run` | `false` | `--verify` on every run |
| `neon_5h_min_remaining` | `0.05` | below this 5-hour fraction, fall back |
| `neon_5h_min_remaining_lit` | `0.15` | the same threshold for `--lit` runs |
| `neon_weekly_min_remaining` | `0.02` | below this weekly fraction, fall back |
| `timeout_seconds` | `3600` | per agy run |
| `max_concurrent_neon` | `2` | parallel agy runs |
| `fallback_active_max_seconds` | `14400` | a fallback snapshot that was never collected stops counting as an active run after this long |
| `session_override_hours` | `12` | lifetime of `config --scope session` settings |
| `max_inline_prompt_chars` | `20000` | longer prompts are handed to agy as a file reference |
| `agy_sandbox` | `false` | pass `--sandbox` to agy on every run |
| `protected_paths` | `GEMINI.md`, `.env`, `.env.*`, and under `.neon/`: `agy-settings.json`, `config.json`, `session.json`, `report-schema.json`, `tasks/**/*` | git-ignored files no writer may change |
| `ai_trace_check` | `true` | list added lines that name an AI tool as `ai_trace_hits` |
| `keep_runs_days` | `14` | default age for `clean` |
| `agy_output_format` | `stream-json` | `json` switches back to a single reply without the event stream |
| `structured_report` | `false` | ask for a JSON report on every run |
| `isolate_runs` | `false` | run every new task in its own worktree |
| `watch_paths` | `[]` | folders outside the repository to compare before and after a run |
| `watch_max_files` | `5000` | cap per watched folder; a project can raise it, not lower it |
| `agy_add_dirs` | `[]` | absolute paths of folders outside the repository the writer's commands need (the project's Python environment, for one); passed with `--add-dir` and watched by folder digest; set it in the project's `.neon/config.json`, where the project's own paths belong |
| `lit_own_uv_cache` | `true` | a `--lit` run gives uv a cache in its run folder and removes it afterwards (agy's sandbox cannot write to uv's own cache); `false` leaves uv alone |
| `lit_allow_hosts` | `pypi.org`, `files.pythonhosted.org`, `arxiv.org`, `export.arxiv.org`, `api.openalex.org` | hosts a `--lit` run may read through agy's sandbox proxy; plain host names, set only in the skill's `config.json` or `config.local.json` |

A project can replace the report schema with `.neon/report-schema.json`.

## Tests

```bash
python -m unittest discover -s tests -v
```

Standard library only. The tests never start agy: a fake writer edits a
throwaway git repository. They run on Linux and Windows in CI
(`.github/workflows/tests.yml`).

## Good to know

- In agy the effort is part of the model name (`gemini-4-neon-xhigh`).
  Combining a model name with `--effort` is an error.
- agy's Sonnet stops at `high`, so an `xhigh` fallback runs as a Claude Code
  subagent and uses your Claude plan's quota.
- Neon shares one agy quota with the other Gemini models, Carbon included;
  agy's Claude models (Sonnet and Opus) have a separate one. That is why agy's Sonnet, not
  Carbon, is the first fallback.
- A literature run costs much more than a code task: about 9 % of Neon's 5-hour
  quota for two research questions, against 2 to 3 % for a small code task.
  Every result records `quota_used`, and `stats` sums it up per writer and
  effort, together with how often you accepted the work (`mark`).
- All writers share one working tree, so parallel briefs need separate `Scope`s,
  and you should not edit or commit while a run is active. `--worktree` lifts
  both limits. An isolated run starts from the last commit: uncommitted work is
  not in it.
- `clean --conversations` deletes conversations from agy's own store. Only the
  ones whose runs are being removed and that no kept run uses.
- Whether a project hides or discloses which tool wrote a change is the
  project's decision: the rule lives in its `GEMINI.md` (see the template), and
  `ai_trace_hits` only reports.

## Files

```
SKILL.md                    instructions Claude follows
scripts/neon.py             dispatcher: quota, guards, runs, fallback, revert
tests/                      tests for the dispatcher
agy-settings.json           commands denied to the writers
config.json                 shipped defaults
config.local.json           your machine's settings (created on demand, not tracked)
references/brief-template.md
references/science.md       literature workflow and source checking
references/guards.md        what protects a run, and what it cannot see
references/troubleshooting.md
templates/GEMINI.md         starting point for a project's writer rules
CHANGELOG.md
```

## License

MIT, see `LICENSE`.
