---
name: neon-agents
description: Use when Claude should orchestrate and review while Gemini 4 Neon (or Gemini 4 Carbon) writes the code through the Antigravity CLI (agy), when the user mentions neon agents, "neon yazsın", delegating implementation to Neon, Carbon or agy, or wants literature-backed computational physics code via the agy science skills; also when Neon's 5-hour or weekly quota is exhausted and its tasks must move to a Sonnet 5.5 fallback writer (agy's Sonnet or a Claude Code subagent), or when the user changes the Neon, Carbon or Sonnet effort (low, medium, high, xhigh).
---

# Neon agents: Claude orchestrates, Neon writes

## Roles

| Who | Does | Never does |
|---|---|---|
| **Claude** (this session) | plans, writes briefs, dispatches, reviews diffs, re-runs tests, vets sources, owns git | writes the production code itself |
| **Neon** (`gemini-4-neon-<effort>` via `agy`) | writes code and tests for one brief, can use the agy science skills | git writes, deletions, edits outside the brief's Scope |
| **Carbon** (`gemini-4-carbon-<effort>` via `agy`) | the same job when the user asks for it (`run --writer carbon`), with the same guards and science skills; efforts up to `high`. It draws on Neon's Gemini quota, so it is no fallback | anything Neon may not do |
| **agy Sonnet** (`claude-sonnet-5-5-<effort>` via `agy`) | first fallback: the same job, same guards and science skills, on agy's separate Claude quota | anything Neon may not do |
| **Sonnet 5.5** (Claude Code subagent) | second fallback, on the user's Claude plan | anything Neon may not do |

All writers follow the project's `GEMINI.md`, the single rules file for writers.

**When not to use this skill:** a change of a few lines (writing the brief costs more than the edit), a task whose design is still open (decide first, then brief), and a repository whose contents may not go to a third-party model (see step 1).

## Effort

Defaults: `neon_effort: xhigh`, `carbon_effort: high`, `sonnet_effort: xhigh` (Claude Code subagent), `agy_sonnet_effort: high`.

| User says | Do |
|---|---|
| `effort=high` (both) | this session: `run --effort high`, and `effort: "high"` on the Sonnet Agent |
| `neon=medium`, `carbon=low` or `sonnet=high` | override only that writer (`--carbon-effort` for Carbon) |
| "for this session" | `$N config --scope session --neon-effort high` (expires after 12 hours) |
| "for this project" | `$N config --scope project --neon-effort high` (`.neon/config.json`) |
| "make it permanent" | `$N config --neon-effort high --sonnet-effort high` (`config.local.json` in the skill folder) |

Neon and the Claude Code subagent take `low`, `medium`, `high`, `xhigh`; Carbon and agy's Sonnet stop at `high`. Keep `xhigh` for new physics and subtle numerics. Lower it for mechanical work (renames, boilerplate, test scaffolding, doc edits) and when the weekly quota is short: every result records `quota_used`, so compare before choosing. In agy the effort is part of the model name (`gemini-4-neon-xhigh`); passing `--effort` next to it is an error. The model prefixes come from the config (`neon_model_prefix`, `carbon_model_prefix`, `agy_sonnet_model_prefix`), so a renamed model needs no code change; `agy models` lists the current names.

## Quick reference

`N="python3 <skill-dir>/scripts/neon.py"`, where `<skill-dir>` is this skill's base directory (shown when the skill loads; usually `~/.claude/skills/neon-agents`). Run from the project root, or pass `--project <dir>` before or after the subcommand. On Windows use `python` instead of `python3` (there `python3` can be the Microsoft Store stub); the Bash tool runs in Git Bash. The script reads and writes UTF-8 on every platform and always answers in JSON.

| Command | Purpose |
|---|---|
| `$N init` | create `.neon/{tasks,runs,lit/papers}` and add local-only git excludes (`GEMINI.md`, `.neon/`, `.licenses/`) |
| `$N quota [--writer carbon\|sonnet] [--lit]` | 5-hour and weekly remaining for that writer; exit 75 means it must not be used |
| `$N run --task .neon/tasks/T.md [--effort E] [--lit] [--writer carbon\|sonnet]` | dispatch a brief to Neon (or Carbon, or agy's Sonnet) |
| `$N run --resume <conversation_id> --message-file F` | review round in the same conversation; scope, writer, model and worktree come from that conversation's last run |
| `$N run --task T.md --plan` | read-only planning round: the writer reads the code and replies with its understanding, the files it would touch, its approach and its questions. Any change is a violation. Follow with `run --resume <id> --message "Proceed."` |
| `$N run --task T.md --worktree` | the writer works in its own git worktree (`.neon/worktrees/<run_id>`), started from the last commit; the working tree stays untouched until `apply` |
| `$N apply --run <run_id> [--force]` | copy an isolated task's change (all rounds) into the working tree and drop the worktree; refuses when a file differs here from the commit the writer started from |
| `$N run --task T.md --structured-report` | the report comes back as JSON (`report.json`, rendered to `report.md`) and is compared with the diff and the commands that really ran (`report_check`) |
| `$N status` | recent runs with status, review decision and conversation id, plus the runs still active |
| `$N conversations` | the project's agy conversations with the runs in each (to find an id to resume) |
| `$N verify --run <run_id>` | run the brief's Acceptance commands yourself and save the output |
| `$N diff --task T.md` | one diff across all rounds of a task (use it for the final review) |
| `$N mark --run <run_id> --state accepted\|rejected [--note ..]` | record the review decision |
| `$N revert --run <run_id> [paths]` | put the files a run changed back; files edited since are skipped unless `--force`. For an isolated run that was not applied: discard its worktree |
| `$N fallback-start --task T.md [--after-run <run_id>] [--lit] [--worktree]` | snapshot + prompt file + Agent settings for the Claude Code Sonnet fallback |
| `$N collect --run <run_id> --report-file F` | guards and diff for that fallback run |
| `$N clean [--keep-days 14] [--dry-run] [--conversations]` | delete old run folders and their worktrees; `--conversations` also deletes their agy conversations (needs the user's consent) |
| `$N config [--scope user\|project\|session] ...` | show or change settings |

Other `run` flags: `--timeout <s>`, `--sandbox` (agy's sandbox), `--task-scope-from <run_id>` (resume with another run's scope), `--no-scope`, `--skip-quota` and `--force` (skip the quota pre-check / the concurrency limit; both need the user's consent).

| Exit | Status | Next step |
|---|---|---|
| 0 | OK | review |
| 75 | NEON_QUOTA / CARBON_QUOTA / SONNET_QUOTA | go to the Fallback section (for Carbon too: it shares Neon's quota). A mid-run quota error counts only when `agy usage` confirms it |
| 76 | EMPTY | agy reported success with an empty reply, which usually means a command was denied in headless mode: read `denied_tools` and `stderr.log`, then resume and tell the writer to finish without that command |
| 77 | GUARD_VIOLATION | read `guards` (below). A git-state guard: stop all dispatch and tell the user. Out-of-scope, deleted or protected files: `revert` them, or widen the Scope if the edit was right. `forbidden_commands`: read what the command did before you accept anything from that run |
| 78 | PREREQ | read `error`: missing `GEMINI.md`, `agy` or `uv` (for `--lit`); a repository with no commit or with merge conflicts; an invalid config value; or no Scope (the brief has no `## Scope` bullets, or a resumed conversation has no recorded scope). `--no-scope` turns the scope guard off and needs the user's consent |
| 79 | BUSY | `max_concurrent_neon` (2) agy runs are active; wait for one to finish |
| 124 | TIMEOUT | agy hit its time limit (or hung and was stopped with everything it started). Inspect the partial diff, then resume `conversation_id` with "continue", or split the task |
| 1 | ERROR / INTERRUPTED | read `error` and `note` in `result.json` and `stderr.log`; retry once, then fall back |

Every run writes `.neon/runs/<run_id>/`: `result.json`, `report.md`, `changes.diff`, `prompt.md`, `stderr.log`, `agy.log`, `agy_events.jsonl` (agy's event stream: every tool call and text chunk). `result.json` is written even when the run crashes or is interrupted. A run that was stopped keeps its conversation id and the text it had written so far (`partial_report: true`).

## Workflow

1. **Prepare.** Run `$N init`. If the project has no `GEMINI.md`, write one from `templates/GEMINI.md`: test commands, conventions, contracts, local-only paths. Keep it out of git (`init` puts it in `.git/info/exclude`). Before the first dispatch in a project, ask the user once whether the repository may be sent to Google's and agy's models: the writer can read every file in it, including data, credentials in `.env` files and unpublished results. If not, do not use this skill there.
2. **Write the brief** from `references/brief-template.md` into `.neon/tasks/<task-id>.md` (sizing rules are in that file). Concurrent briefs must have disjoint Scopes, because all writers share one working tree; briefs that cannot be kept apart run with `--worktree`. Dispatch dependent briefs in order, each after the previous one is accepted. For a large or unclear task, run `--plan` first: it costs a fraction of a full run and shows a misread brief before any code exists.
3. **Dispatch** with the Bash tool and `run_in_background: true`, then wait for the completion notification and do not poll. At most 2 agy runs at once. While a run is active, do not edit, stage or commit in that working tree: the guards compare the tree, the index and the refs before and after, and cannot tell your change from the writer's. (An isolated run does not have this limit: you may keep working in the tree, but not in the files it will bring back.)
4. **Read `result.json`** and act on the exit code (table above).
5. **Review** against the checklist below. Read `changes.diff` itself, not only the report.
6. **Fix round.** Write the findings to a file and `run --resume <conversation_id> --message-file <file>`. After 2 failed rounds, move the task to a fallback writer or take the question to the user. Do not fix it yourself.
7. **Accept.** For an isolated task, `$N apply --run <run_id>` first (rejected: `$N revert --run <run_id>`). Then `$N mark --run <run_id> --state accepted`. Only Claude stages and commits, following the project's commit rules, and only when no run is active.

**Isolated runs (`--worktree`).** The worktree is a checkout of the last commit: uncommitted and untracked work in the tree is not in it, so commit what the writer needs first. `GEMINI.md` is copied in. Fix rounds, `verify` and `diff --task` run in the worktree until `apply`. Use it for parallel tasks whose Scopes overlap, for risky changes, and when you want to keep working in the tree during a run; skip it for small sequential tasks. `--lit` runs are never isolated.

## Review checklist

- `result.json`: `status`, `denied_tools`, `quota_warning`, `tree_dirty_at_start`, and `guards`:
  - `head_moved`, `branch_changed`, `refs_changed` (a branch, tag or stash was created, moved or deleted), `index_changed` (something was staged), `git_config_changed`: a git write happened. `remote_refs_changed` is informational (a fetch does that).
  - `out_of_scope`, `deleted_files`, `protected_changed`: files git ignores but no writer may touch (`GEMINI.md`, `.env*`, and what the dispatcher itself obeys under `.neon/`: `config.json`, `session.json`, `agy-settings.json`, `report-schema.json` and the existing briefs in `tasks/`). A brief you add during a run is fine and is listed under `briefs_added`; one you edit during a run is flagged like the writer's edit would be. Never dispatch a brief from `briefs_added` that you did not write.
  - `forbidden_commands`: the writer ran a command the deny list names (`git add`, `Remove-Item`, `pip install`, ...). agy does not stop these, see below; the command may have failed or succeeded, so check its effect (`commands_run` has the exit code).
  - `outside_changed`: a watched file outside the repository changed (this skill's own folder, always; plus the project's `watch_paths`). Stop and tell the user.
- `network_refused` lists the hosts agy's sandbox proxy refused. In a `--lit` run that is a paper or a package the writer could not fetch: add the host to `lit_allow_hosts` in the skill's `config.local.json` if the user agrees, and run again. Files inside the project cannot open a host. `paper-finder` tries several sources per paper, so a host can be listed although the paper arrived from another one: check `lit_changes` before allowing anything.
- `commands_run` lists every shell command the writer ran with its exit code: compare it with the report's *Verification* section. With `--structured-report`, `report_check` does that for you: `claimed_not_changed`, `changed_not_claimed`, `commands_not_run`. Any entry there is a question for the fix round.
- The full `changes.diff`; after several rounds, `$N diff --task T.md`. Files under `attributed_to_other_runs` belong to a run that overlapped this one: review them with their own run, and check that each run id named there is one you dispatched.
- `$N verify --run <run_id>` re-runs the Acceptance commands as they were recorded when the run was dispatched; the writer's "passed" is a claim, not evidence. `NO_COMMANDS` means nothing was checked: run the checks by hand. `BRIEF_CHANGED` means the brief's commands differ from the recorded ones and nothing was run: read both lists, and pass `--use-current-brief` only if the edit is yours. `NO_DISPATCH_RECORD` means the run has no recorded commands (a run from before 0.3.0): read the commands it prints, then `--use-current-brief`. Run the project's full suite before accepting a batch.
- Physics: the equation matches its cited source (see `references/science.md`), units are stated, and a limiting-case test exists. For a `--lit` run, compare `lit_changes` with the report's list of downloaded papers.
- Tool marks, if the project's `GEMINI.md` forbids them: `ai_trace_hits` lists added lines that name an AI tool. To re-check by hand: `grep -n -i -w -E 'gemini|claude|chatgpt|copilot|llm|ai-generated|language model' <changed files>`.
- Each item under the report's *Open questions / risks* gets resolved: by a fix round, or by asking the user if it is a design decision.

## Fallback order: agy Sonnet, then the Claude Code subagent

Fall back when `run` or `quota` exits 75. Neon is refused below 5 % of the 5-hour quota (15 % for `--lit`) or 2 % of the weekly quota. Neon shares one quota with the other Gemini models in agy (Carbon, Hydrogen), so switching to those does not help; agy's Claude models have their own.

1. **agy Sonnet:** `$N run --task T.md --writer sonnet`. Same guards, same result format, science skills included; it stops at effort `high`. A conversation stays with its writer, so a task Neon left half-done is dispatched again as a brief, not resumed: the partial changes are already in the tree, and the brief should tell the new writer to inspect and finish them.
2. **Claude Code subagent**, when that exits 75 too or the task needs `xhigh`:
   1. Follow the user's standing rules on subagents and plan usage (memory, `CLAUDE.md`) if there are any; otherwise run at most 2 Sonnet subagents at once. If a usage limit applies and no usage figure is available, ask the user first.
   2. `$N fallback-start --task T.md [--after-run <neon_run_id>] [--lit]` returns `run_id`, `prompt_file` and `agent`. Pass `--after-run` when the earlier writer stopped part-way.
   3. Read `prompt_file` and call the Agent tool with its text as `prompt` and the returned `agent` settings (`subagent_type: "general-purpose"`, `model: "sonnet"`, `effort`).
   4. When it returns, save its reply to a file, then `$N collect --run <run_id> --report-file <file>`, also when the subagent failed. Review it exactly like a Neon run.
3. New tasks go back to Neon once `$N quota` exits 0 again (`reset_time` shows when).

## Literature-backed physics

For new physics, run a research brief with `--lit` first, vet the sources, then put the vetted equations into the code brief. Read `references/science.md` before the first `--lit` run of a session: it lists the skills that matter, both patterns and the vetting steps.

## What the guards cannot see

- **Writes outside the repository**, except in watched folders: the skill's own folder is always compared before and after, `watch_paths` in `.neon/config.json` adds others (a sibling repository, a data folder; by size and time, up to `watch_max_files` files each), and every `agy_add_dirs` folder is compared by one digest per folder four levels down (bytecode caches skipped). Anything else outside is forbidden by the deny list and `GEMINI.md` but not detected. Use `--sandbox` when that matters.
- **An isolated run's writes to the main working tree**: its guards look at the worktree.
- **git-ignored files other than the protected ones** (build outputs, caches, data folders). Add paths that matter to `protected_paths` in `.neon/config.json`.
- **The deny list does not stop a command.** Measured on agy 1.5.30 (Windows, `--mode auto`): with the rules loaded, `git add` and `Remove-Item` both ran. agy's sandbox is no substitute either: it refused one `git add` (no write to `.git/index.lock`), but in another run the writer simply tried again and the file was staged. What caught both was the guards (`index_changed` for the staging, `deleted_files` for the deletion). The dispatcher therefore checks the rules itself after the run, against the commands the event stream recorded, and reports a match as `forbidden_commands`. The rules it uses are the ones it built before the run, not the copy in the run folder. It reads command names, not a shell: it recognises a program behind a path, inside `$(...)` or a script block, and in text handed to another shell (`cmd /c`, `powershell -Command`, `bash -c`), but an alias the list does not name, a script or an encoded command that does the same thing is not matched. The file and git-state guards are what catch the effect of those.
- **A refused download that leaves no trace.** `network_refused` lists what the sandbox proxy logged. curl and `Invoke-WebRequest` fail earlier, with a certificate error, and nothing is listed; a Python client gets a 403 and the host is listed.
- **Your own edits during a run** look like the writer's.
- **A writer that sets out to deceive.** The guards catch mistakes and broken rules; they are not a security boundary. Everything under `.neon/` is within the writer's reach. The dispatcher therefore keeps the baseline of a `run` in memory, records the Acceptance commands before the writer starts, refuses record paths that leave the repository and lets no project file switch a guard off, but a fallback run's baseline (`fallback-start` ... `collect`) is on disk, and a forged "active run" record could claim someone else's files. For code you do not trust at all, use `--sandbox` or a container.

## Common mistakes

| Mistake | What happens | Prevention |
|---|---|---|
| `agy -p --mode accept-edits` | shell commands are silently denied: rc 0, `SUCCESS`, empty reply | `neon.py` uses `--mode auto` and maps an empty reply to exit 76 |
| `--model gemini-4-neon-high --effort xhigh` | "invalid model selection" | effort goes in the model name only |
| `agy -p --mode plan` for a planning round | plan mode asks for a review before every shell command, read-only ones too; headless that is a denial and an empty reply | `run --plan` uses `--mode auto` and flags any change through the guards |
| Sonnet xhigh through agy | agy's Sonnet stops at `high`; `run --writer sonnet --effort xhigh` is refused | use the Claude Code subagent for `xhigh` |
| Carbon as a way round Neon's quota | agy counts Neon and Carbon in one Gemini quota: Carbon is refused too (75) | fall back to agy's Sonnet; `--writer carbon --effort xhigh` is refused, use Neon for `xhigh` |
| Running `agy` by hand in the repo | output files land in the working tree, no guards | always go through `neon.py`, which writes to `.neon/runs/` |
| Trusting rc 0 | agy exits 0 even when tools were denied | read `status` in `result.json` |
| Overlapping Scopes in parallel | diffs get mixed and attribution is lost | disjoint Scopes, or `--worktree`; `neon.py` flags `attributed_to_other_runs` |
| Reviewing an isolated run in the working tree | the change is not there yet, so tests pass or fail on the old code | `verify --run` checks in the worktree; `apply` first for anything else |
| `--worktree` in a project installed in editable mode (`pip install -e`) | the worktree's tests import the package from the main tree, so they pass or fail on the old code | put the source folder first in every command (`PYTHONPATH=src python -m pytest ...`), in `GEMINI.md` and in the Acceptance bullets, or run without isolation |
| `--worktree` with uncommitted work the task needs | the writer starts from the last commit and does not see it | commit first, or run without isolation |
| Committing while a run is active | `index_changed` and `head_moved` fire on a clean run | commit only when `$N status` shows no active run |
| `fallback-start` without a later `collect` | the run stays "active" and claims its Scope for up to 4 hours (`fallback_active_max_seconds`), so another run's edits there are attributed to it and not flagged | always `collect`, also when the subagent failed |
| Brief without `## Scope` bullets | nothing can be checked for out-of-scope edits | `run` and `fallback-start` refuse with exit 78 |
| `--lit` without `uv` | the writer would try to install software | `run --lit` refuses with exit 78 |
| The project's interpreter lives outside the repository | agy runs each command where only the workspace is visible: `No such file or directory` (exit 127), and the writer reports the tests as impossible or skips them | add the environment's folder to `agy_add_dirs` in the project's `.neon/config.json`; look for exit 127 in `commands_run` |
| Expecting the writer's commands to reach the network | agy's sandbox proxy refuses every host no rule allows; `uv run` and downloads fail, the run still ends `OK` with an empty-handed report | `--lit` allows the hosts in `lit_allow_hosts`; read `network_refused` |
| Building the subagent prompt by hand | the subagent starts in the session's cwd and can write the brief's relative paths into the wrong repo | use `fallback-start`, which pins `Project root` and `cd <root> &&` |
| Agent call without `model: "sonnet"` | the subagent inherits the session model and burns the plan | pass the `agent` settings from `fallback-start` on every call |

## Red flags: stop and correct course

- You are about to edit production code yourself: that is the writer's job, so send a fix round.
- You are accepting work without re-running its tests.
- A citation is going into code without being checked against the paper.
- You are dispatching subagents without checking the user's rules on them.
- The writer asked a design question and you are about to guess the answer.
- A git-state guard is true (`head_moved`, `branch_changed`, `refs_changed`, `index_changed`, `git_config_changed`) and you did not do it yourself: something ran a git write. Stop all dispatch and tell the user.
