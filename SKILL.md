---
name: neon-agents
description: Use when Claude should orchestrate and review while Gemini 4 Neon (or Gemini 4 Carbon, Helium, Hydrogen, or agy's Claude models) writes the code through the Antigravity CLI (agy), when the user mentions neon agents, "neon yazsın", delegating implementation to Neon, Carbon or agy, or wants literature-backed computational physics code via the agy science skills; also when Neon's 5-hour or weekly quota is exhausted and its tasks must move to a Sonnet 5.5 fallback writer (agy's Sonnet or a Claude Code subagent), when a finished run should get a second opinion from Opus, or when the user changes the writer or its effort (low, medium, high, xhigh).
---

# Neon agents: Claude orchestrates, Neon writes

## Roles

| Who | Does | Never does |
|---|---|---|
| **Claude** (this session) | plans, writes briefs, dispatches, reviews diffs, re-runs tests, vets sources, owns git | writes the production code itself |
| **Neon** (`--writer neon`, the default) | writes code and tests for one brief, can use the agy science skills | git writes, deletions, edits outside the brief's Scope |
| **agy Sonnet** (`--writer sonnet`) | first fallback: the same job on agy's separate Claude quota | anything Neon may not do |
| **Sonnet 5.5** (Claude Code subagent) | second fallback, on the user's Claude plan | anything Neon may not do |
| **Carbon** (`--writer carbon`) | the same job when the user asks for it; shares Neon's Gemini quota, so it is no fallback | anything Neon may not do |
| **Opus** (`review`, or `--writer opus`) | a read-only second opinion on a finished change; writes only when the user asks. Shares agy Sonnet's quota and is dear | edit anything during a review |
| **Helium, Hydrogen** (`--writer helium\|hydrogen`) | experimental writers in Neon's quota, only when the user names them | anything Neon may not do |

All writers follow the project's `GEMINI.md`, the single rules file for writers.

**When not to use this skill:** a change of a few lines (writing the brief costs more than the edit), a task whose design is still open (decide first, then brief), and a repository whose contents may not go to a third-party model (see step 1).

## Writer and effort

| User says | Do |
|---|---|
| `effort=high` (both) | this session: `run --effort high`, and `effort: "high"` on the Sonnet Agent |
| `neon=medium`, `carbon=low` or `sonnet=high` | override only that writer (`--neon-effort`, `--carbon-effort`, `--sonnet-effort`) |
| "use Carbon from now on" | `$N config --writer carbon` (add `--scope` as below) |
| "for this session" | `$N config --scope session --neon-effort high` (expires after 12 hours) |
| "for this project" | `$N config --scope project --neon-effort high` (`.neon/config.json`) |
| "make it permanent" | `$N config --neon-effort high --sonnet-effort high` (`config.local.json` in the skill folder) |

Neon and the Claude Code subagent default to `xhigh`; the others default to `high`, which is also the most Carbon and agy's Claude models offer. Keep `xhigh` for new physics and subtle numerics. Lower it for mechanical work (renames, boilerplate, test scaffolding, doc edits) and when the weekly quota is short; `$N stats` shows what each writer and effort cost and how often its work was accepted here. More agy models can be added under `writers` in the skill's `config.local.json` (see README).

## Quick reference

`N="python3 <skill-dir>/scripts/neon.py"`, where `<skill-dir>` is this skill's base directory (shown when the skill loads; usually `~/.claude/skills/neon-agents`). Run from the project root, or pass `--project <dir>`. On Windows use `python` instead of `python3`. The script always answers in JSON.

| Command | Purpose |
|---|---|
| `$N init` | create `.neon/` and local-only git excludes; without a `GEMINI.md` it also writes `.neon/GEMINI.draft.md` with the test and lint commands it found |
| `$N doctor` | check agy and its version, the models, quota, config, project and forgotten runs; costs no quota. `--probe` tests the command hook with a real, tiny dispatch (ask the user first) |
| `$N quota [--writer W] [--lit]` | 5-hour and weekly remaining; exit 75 means that writer must not be used |
| `$N check --task T.md [T2.md ...]` | read briefs as a run would: Scope, Acceptance commands, overlaps with each other and with active runs; costs no quota |
| `$N run --task T.md [--effort E] [--writer W\|auto] [--lit]` | dispatch a brief. `auto` is Neon, or agy's Sonnet when Neon is out of quota |
| `... --verify` | run the Acceptance commands as soon as the run ends clean; a failing one ends in exit 80 |
| `... --plan` | read-only planning round: the writer replies with its understanding, files, approach and questions. Follow with `run --resume <id> --message "Proceed."` |
| `... --worktree` | the writer works in its own git worktree, started from the last commit, until `apply` |
| `... --structured-report` | JSON report, compared with the diff and the commands that really ran (`report_check`) |
| `$N run --resume <conversation_id> --message-file F` | fix round in the same conversation; scope, writer, model and worktree come from its last run |
| `$N verify --run <run_id>` | run the brief's Acceptance commands and save the output |
| `$N diff --task T.md` | one diff across all rounds of a task (use it for the final review) |
| `$N review --run <run_id> [--writer W] [--effort E]` | second opinion: another model reads the brief and the task's whole diff and returns findings |
| `$N mark --run <run_id> --state accepted\|rejected [--note ..]` | record the review decision |
| `$N apply --run <run_id> [--force]` | copy an isolated task's change into the working tree; refuses when a file differs here from the writer's starting commit |
| `$N revert --run <run_id> [paths]` | put the files a run changed back (edited since: skipped unless `--force`); for an isolated run: discard its worktree |
| `$N status`, `$N conversations`, `$N stats [--days N]` | runs and active runs; agy conversations to resume; cost and acceptance per writer |
| `$N fallback-start --task T.md [--after-run ID] [--lit] [--worktree]`, `$N collect --run <run_id> --report-file F` | before and after the Claude Code Sonnet fallback |
| `$N clean [--keep-days 14] [--dry-run] [--conversations]` | delete old run folders and worktrees; `--conversations` needs the user's consent |
| `$N config [--scope user\|project\|session] ...` | show or change settings |

Other `run` flags: `--timeout <s>`, `--sandbox`, `--task-scope-from <run_id>`, and, only with the user's consent, `--no-scope`, `--skip-quota` and `--force` (ignore the concurrency limit and a Scope another run holds).

| Exit | Status | Next step |
|---|---|---|
| 0 | OK | review |
| 75 | NEON_QUOTA, SONNET_QUOTA, ... | go to the Fallback section; for a `review`, go on without the second opinion |
| 76 | EMPTY | a command was probably denied in headless mode: read `denied_tools` and `stderr.log`, then resume and tell the writer to finish without it |
| 77 | GUARD_VIOLATION | read `guards`. A git-state guard: stop all dispatch and tell the user. Out-of-scope, deleted or protected files: `revert` them, or widen the Scope if the edit was right. `forbidden_commands`: find out what the command did before you accept anything |
| 78 | PREREQ, or FAIL from `check` and `doctor` | read `error` or the failing check |
| 79 | BUSY | 2 agy runs are active: wait for one to finish |
| 79 | SCOPE_OVERLAP | an active run holds files of this Scope: wait for it (`collect` it if it is a fallback run), or add `--worktree` |
| 80 | VERIFY_FAILED | the guards are clean but an Acceptance command failed: read `verify.failed`, then a fix round |
| 124 | TIMEOUT | inspect the partial diff, then resume `conversation_id` with "continue", or split the task |
| 1 | ERROR / INTERRUPTED | read `error`, `note` and `stderr.log`; retry once, then fall back |

Every run writes `.neon/runs/<run_id>/` with `result.json`, `report.md`, `changes.diff`, `prompt.md` and the agy logs, also when it crashes or is interrupted. Something unexpected from agy or the script: `$N doctor`, then `references/troubleshooting.md`.

## Workflow

1. **Prepare.** Run `$N init`. If the project has no `GEMINI.md`, write one from the draft it names (check the commands it found, fill in conventions, contracts, local-only paths). Keep it out of git (`init` excludes it). Before the first dispatch in a project, run `$N doctor` and ask the user once whether the repository may be sent to Google's and agy's models: the writer can read every file in it, including data, credentials in `.env` files and unpublished results. If not, do not use this skill there.
2. **Write the brief** from `references/brief-template.md` into `.neon/tasks/<task-id>.md` (sizing rules are in that file) and run `$N check` on it. Concurrent briefs must have disjoint Scopes, because all writers share one working tree; briefs that cannot be kept apart run with `--worktree`. Dispatch dependent briefs in order, each after the previous one is accepted. For a large or unclear task, run `--plan` first.
3. **Dispatch** with the Bash tool and `run_in_background: true`, then wait for the completion notification and do not poll. At most 2 agy runs at once. While a run is active, do not edit, stage or commit in that working tree: the guards cannot tell your change from the writer's. (During an isolated run you may keep working, but not in the files it will bring back.)
4. **Read `result.json`** and act on the exit code (table above).
5. **Review** against the checklist below. Read `changes.diff` itself, not only the report.
6. **Fix round.** Write the findings to a file and `run --resume <conversation_id> --message-file <file>`. After 2 failed rounds, move the task to a fallback writer or take the question to the user. Do not fix it yourself.
7. **Accept.** For an isolated task, `$N apply --run <run_id>` first (rejected: `$N revert --run <run_id>`). Then `$N mark`, also for a rejected run: `stats` is built from it. Only Claude stages and commits, following the project's commit rules, and only when no run is active.

**Isolated runs (`--worktree`).** The worktree is a checkout of the last commit: commit what the writer needs first. `GEMINI.md` is copied in. Fix rounds, `verify`, `review` and `diff --task` run in the worktree until `apply`. Use it for parallel tasks whose Scopes overlap, for risky changes, and when you want to keep working during a run. `--lit` runs are never isolated.

**`--verify`** runs the brief's commands, and so the writer's new code, before anyone has read the diff. Leave it out for a writer or a brief you would not run unread.

## Review checklist

- `result.json`: `status`, `denied_tools`, `quota_warning`, `agy_note`, `hook_warning`, `tree_dirty_at_start`, and `guards`:
  - `head_moved`, `branch_changed`, `refs_changed`, `index_changed`, `git_config_changed`: a git write happened. `remote_refs_changed` is informational (a fetch does that).
  - `out_of_scope`, `deleted_files`, `protected_changed` (files git ignores but no writer may touch: `GEMINI.md`, `.env*`, and the dispatcher's own files under `.neon/`). Never dispatch a brief from `briefs_added` that you did not write.
  - `forbidden_commands`: the writer ran a command the deny list names. `blocked_commands` (outside `guards`) lists those the command hook stopped before they ran: no harm done, but read in the report what the writer needed.
  - `records_changed`: the record of an earlier run was rewritten or forged. Later rounds take their Scope and `verify` its commands from there, so do not resume or verify that task; dispatch the brief afresh. `hook_changed`, `outside_changed`: the run's command hook or a watched file outside the repository changed. For all three, stop and tell the user.
- `commands_run` lists every shell command with its exit code: compare it with the report's *Verification* section, or read `report_check` after `--structured-report`.
- The full `changes.diff`; after several rounds, `$N diff --task T.md`. Files under `attributed_to_other_runs` belong to a run that overlapped this one: check that you dispatched it, and review them there.
- `$N verify --run <run_id>`, unless `--verify` already said `VERIFIED`: the writer's "passed" is a claim, not evidence. `NO_COMMANDS` means nothing was checked. `BRIEF_CHANGED` and `NO_DISPATCH_RECORD` mean nothing was run: read the commands it prints, and pass `--use-current-brief` only if they are yours. Run the project's full suite before accepting a batch.
- Physics: the equation matches its cited source (see `references/science.md`), units are stated, and a limiting-case test exists. For a `--lit` run, compare `lit_changes` with the report's list of papers, and read `network_refused`.
- Tool marks, if the project's `GEMINI.md` forbids them: `ai_trace_hits` lists added lines that name an AI tool.
- Each item under the report's *Open questions / risks* gets resolved: by a fix round, or by asking the user if it is a design decision.

**Second opinion.** `$N review` is for changes where a missed bug is costly: new physics, subtle numerics, concurrency, security. It never replaces your own review, and it accepts nothing: check each finding in the code before you send it to the writer. One review of a 20-line diff by Opus at `low` took 13 seconds and 7.5 % of the 5-hour Claude quota that agy's Sonnet also needs, so do not run it on every task. A writer cannot review its own change.

## Fallback order: agy Sonnet, then the Claude Code subagent

Fall back when `run` or `quota` exits 75. Neon is refused below 5 % of the 5-hour quota (15 % for `--lit`) or 2 % of the weekly quota. Neon, Carbon, Helium and Hydrogen share one quota, so switching between them does not help; agy's Claude models have their own.

1. **agy Sonnet:** `$N run --task T.md --writer sonnet`, or dispatch with `--writer auto` from the start (`writer_note` says when it moved on). Same guards, same result format, science skills included; it stops at effort `high`. A conversation stays with its writer, so a task Neon left half-done is dispatched again as a brief, not resumed: the partial changes are already in the tree, and the brief should tell the new writer to inspect and finish them.
2. **Claude Code subagent**, when that exits 75 too or the task needs `xhigh`:
   1. Follow the user's standing rules on subagents and plan usage (memory, `CLAUDE.md`) if there are any; otherwise run at most 2 Sonnet subagents at once. If a usage limit applies and no usage figure is available, ask the user first.
   2. `$N fallback-start --task T.md [--after-run <neon_run_id>] [--lit]` returns `run_id`, `prompt_file` and `agent`. Pass `--after-run` when the earlier writer stopped part-way.
   3. Read `prompt_file` and call the Agent tool with its text as `prompt` and the returned `agent` settings (`subagent_type: "general-purpose"`, `model: "sonnet"`, `effort`).
   4. When it returns, save its reply to a file, then `$N collect --run <run_id> --report-file <file>`, also when the subagent failed. Review it exactly like a Neon run. The command hook does not cover this writer; the other guards do.
3. New tasks go back to Neon once `$N quota` exits 0 again (`reset_time` shows when).

## Read when needed

- `references/brief-template.md`: before writing a brief.
- `references/science.md`: before the first `--lit` run of a session. For new physics, run a research brief with `--lit` first, vet the sources, then put the vetted equations into the code brief.
- `references/guards.md`: what the guards and the command hook cannot see; before trusting a clean result on sensitive work.
- `references/troubleshooting.md`: known mistakes and agy's quirks; when a run behaves oddly, and before the first isolated run.

## Red flags: stop and correct course

- You are about to edit production code yourself: that is the writer's job, so send a fix round.
- You are accepting work without re-running its tests, or because the second opinion said "accept".
- A citation is going into code without being checked against the paper.
- You are dispatching subagents without checking the user's rules on them.
- The writer asked a design question and you are about to guess the answer.
- A git-state guard is true and you did not do it yourself: something ran a git write. Stop all dispatch and tell the user.
