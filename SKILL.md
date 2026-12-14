---
name: neon-agents
description: Use when Claude should orchestrate and review while Gemini 4 Neon writes the code through the Antigravity CLI (agy), when the user mentions neon agents, "neon yazsın", delegating implementation to Neon or agy, or wants literature-backed computational physics code via the agy science skills; also when Neon's 5-hour or weekly quota is exhausted and its tasks must move to a Sonnet 5.5 fallback writer, or when the user changes the Neon or Sonnet effort (xhigh or high).
---

# Neon agents: Claude orchestrates, Neon writes

## Roles

| Who | Does | Never does |
|---|---|---|
| **Claude** (this session) | plans, writes briefs, dispatches, reviews diffs, re-runs tests, vets sources, owns git | writes the production code itself |
| **Neon** (`gemini-4-neon-<effort>` via `agy`) | writes code and tests for one brief, can use the agy science skills | git writes, deletions, edits outside the brief's Scope |
| **Sonnet 5.5** (Claude Code subagent) | the same writer job when Neon's quota is out | anything Neon may not do |

Both writers follow the project's `GEMINI.md`, the single rules file for writers.

## Effort

The defaults live in `config.json` next to this file: `neon_effort` and `sonnet_effort`, both `xhigh`.

| User says | Do |
|---|---|
| `effort=high` (both) | this session: `run --effort high` and `effort: "high"` on the Sonnet Agent |
| `neon=high` or `sonnet=high` | override only that writer for this session |
| "make it permanent" | `python3 ~/.claude/skills/neon-agents/scripts/neon.py config --neon-effort high --sonnet-effort high` |

Only `high` and `xhigh` are valid. In agy the effort is part of the model name: `gemini-4-neon-xhigh`, and never `--effort`.

## Quick reference

`N="python3 $HOME/.claude/skills/neon-agents/scripts/neon.py"`, run from the project root.

| Command | Purpose |
|---|---|
| `$N init` | create `.neon/{tasks,runs,lit/papers}` and add local-only git excludes (`GEMINI.md`, `.neon/`, `.licenses/`) |
| `$N quota` | Neon 5-hour and weekly remaining; exit 75 means Neon must not be used |
| `$N run --task .neon/tasks/T.md [--effort high] [--lit]` | dispatch a brief to Neon |
| `$N run --resume <conversation_id> --message-file F --task-scope-from <run_id>` | review round in the same Neon conversation |
| `$N fallback-prompt --task T.md [--after-run <run_id>] [--lit]` | prompt for the Sonnet fallback |
| `$N snapshot --task T.md` / `$N collect --run <run_id>` | wrap a Sonnet run with the same guards |

| Exit | Status | Next step |
|---|---|---|
| 0 | OK | review |
| 75 | NEON_QUOTA | go to the Fallback section |
| 76 | EMPTY | a command was denied in headless mode: read `denied_tools` and `stderr.log`, then resume and tell Neon to finish without that command |
| 77 | GUARD_VIOLATION | HEAD moved or branch changed: stop all dispatch and tell the user. Out-of-scope files: widen the Scope or ask for a revert |
| 78 | PREREQ | missing `GEMINI.md`, `agy` or `uv` (for `--lit`) |
| 79 | BUSY | `max_concurrent_neon` (2) runs are active; wait for one to finish |
| 124 | TIMEOUT | inspect the partial diff; resume with "continue" or split the task |
| 1 | ERROR | read `stderr.log` and retry once, then fall back |

Every run writes `.neon/runs/<run_id>/`: `result.json`, `report.md`, `changes.diff`, `prompt.md`, `stderr.log`, `agy.log`.

## Workflow

1. **Prepare.** Run `$N init`. If the project has no `GEMINI.md`, write one from `templates/GEMINI.md`. It must cover the project's test commands, conventions, contracts and local-only paths. Keep `GEMINI.md` out of git: `init` puts it in `.git/info/exclude`, never in the tracked `.gitignore`.
2. **Write the brief** from `references/brief-template.md` into `.neon/tasks/<task-id>.md`. Every brief needs Goal, Context, Physics, Scope, Acceptance, Out of scope and Report. Concurrent briefs must have disjoint Scopes, because all writers share one working tree.
3. **Dispatch** with the Bash tool and `run_in_background: true`, then wait for the completion notification and do not poll. Run at most 2 Neon tasks at once.
4. **Read `result.json`** and act on the exit code (table above).
5. **Review** against the checklist below. Read `changes.diff` itself, not only the report.
6. **Fix round.** Write the findings to a file and `run --resume <conversation_id> --message-file <file> --task-scope-from <run_id>`. After 2 failed rounds, move the task to Sonnet or take the question to the user. Do not fix it yourself.
7. **Accept.** Only Claude stages and commits, following the project's commit rules.

## Review checklist

- `result.json`: `status`, `guards` (`head_moved`, `out_of_scope`, `deleted_files`), `denied_tools`, `attributed_to_other_runs`.
- The full `changes.diff` for this run.
- Re-run every Acceptance command yourself; the writer's "passed" is a claim, not evidence. Run the project's full suite before accepting a batch.
- Physics: the equation matches its cited source (see `references/science.md`), units are stated, and a limiting-case test exists.
- No AI traces: `grep -n -i -E 'gemini|claude|llm|ai-generated|language model' <changed files>`.
- Each item under the report's *Open questions / risks* gets resolved: by a fix round, or by asking the user if it is a design decision.

## Fallback to Sonnet 5.5

Fall back when `run` exits 75 or `quota` exits 75 before dispatch. The default threshold is 5-hour remaining below 5 % or weekly below 2 %.

1. Check the user's agent-budget rules in memory first: the concurrency cap and the plan-usage gate. If there are none, run at most 2 Sonnet subagents at once. If a usage gate applies and no usage figure is available, ask the user and do not dispatch.
2. `$N snapshot --task T.md` returns a `run_id`.
3. `$N fallback-prompt --task T.md [--after-run <neon_run_id>] [--lit]` prints the prompt. Pass `--after-run` when Neon stopped part-way, so Sonnet continues from the partial changes.
4. Call the Agent tool with `subagent_type: "general-purpose"`, `model: "sonnet"`, `effort: <sonnet effort: config or session override>`, `prompt: <printed prompt>`.
5. When it returns, save its reply to a file, then `$N collect --run <run_id> --report-file <file>`. Review it exactly like a Neon run.
6. New tasks go back to Neon once `$N quota` exits 0 again (`reset_time` shows when).

## Literature-backed physics

For new physics, run a research brief with `--lit` first, vet the sources, then put the vetted equations into the code brief. Read `references/science.md` before the first `--lit` run of a session: it lists the skills that matter, both patterns and the vetting steps.

## Common mistakes

| Mistake | What happens | Prevention |
|---|---|---|
| `agy -p --mode accept-edits` | shell commands are silently denied: rc 0, `SUCCESS`, empty reply | `neon.py` uses `--mode auto` and maps an empty reply to exit 76 |
| `--model gemini-4-neon-high --effort xhigh` | "invalid model selection" | effort goes in the model name only |
| Sonnet xhigh through agy | agy's Sonnet stops at `high` | the Sonnet fallback is a Claude Code subagent |
| Running `agy` by hand in the repo | output files land in the working tree | always go through `neon.py`, which writes to `.neon/runs/` |
| Trusting rc 0 | agy exits 0 even when tools were denied | read `status` in `result.json` |
| Overlapping Scopes in parallel | diffs get mixed and attribution is lost | disjoint Scopes; `neon.py` flags `attributed_to_other_runs` |
| `--lit` without `uv` | Neon would try to install software | `run --lit` refuses with exit 78 |
| Sonnet prompt without the project root | the subagent starts in the session's cwd, so it can write the brief's relative paths into the wrong repo | always build the prompt with `fallback-prompt`, which pins `Project root` and `cd <root> &&` |
| Agent call without `model: "sonnet"` | the subagent inherits the session model (Opus) and burns the plan | pass `model` and `effort` on every fallback Agent call |

## Red flags: stop and correct course

- You are about to edit production code yourself: that is the writer's job, so send a fix round.
- You are accepting work without re-running its tests.
- A citation is going into code without being checked against the paper.
- You are dispatching Sonnet without checking the agent-budget rules.
- The writer asked a design question and you are about to guess the answer.
- `head_moved` is true: something ran a git write. Stop all dispatch and tell the user.
