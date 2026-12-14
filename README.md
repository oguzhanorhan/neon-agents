# neon-agents

A Claude Code skill in which **Claude plans and reviews, and Gemini 4 Neon writes
the code**. Neon runs through the Antigravity CLI (`agy`). When Neon's quota runs
out, the same task moves automatically to a **Sonnet 5.5** subagent.

It was built for scientific code (computational physics), where a second model
that writes and a first model that checks is worth the extra step. Neon can also
search arXiv and OpenAlex and read papers through agy's science plugins.

## How it works

```
 you ──► Claude (orchestrator) ──brief──► Neon (writer, via agy)
              ▲                               │
              └──── diff + report + guards ◄──┘
                  if Neon's quota is out ──► Sonnet 5.5 subagent (same brief)
```

1. Claude writes a **brief** for each task: goal, physics, allowed files,
   acceptance tests and report format.
2. `scripts/neon.py` sends the brief to Neon, then records the changed files
   and the report.
3. Claude reads the diff, re-runs the tests itself and checks every cited
   source. If something is wrong, Claude sends a fix round into the same Neon
   conversation.
4. Only Claude commits. Writers never run git write commands.

## Requirements

| | Needed for |
|---|---|
| [Claude Code](https://claude.com/claude-code) | everything |
| [Antigravity CLI](https://antigravity.google/docs/cli/install) (`agy`), signed in | Neon as the writer |
| Python 3.10+ and git | `scripts/neon.py` (standard library only) |
| [uv](https://docs.astral.sh/uv/) | only for literature mode (`--lit`) |
| `OPENALEX_API_KEY` in `~/.env` | optional; more reliable paper downloads |

## Install

```bash
git clone https://github.com/oguzhanorhan/neon-agents.git ~/.claude/skills/neon-agents
```

Restart Claude Code. The skill appears as `neon-agents`.

## Set up a project

From the project's root:

```bash
python3 ~/.claude/skills/neon-agents/scripts/neon.py init
```

This creates `.neon/` for briefs and run records, and adds `GEMINI.md`, `.neon/`
and `.licenses/` to `.git/info/exclude`. That file is local to your clone, so
none of them is ever committed.

Then write a `GEMINI.md` in the project root, starting from
`templates/GEMINI.md`. It is the rulebook for both writers: test commands,
conventions, files that must not be touched, and the contracts that the tests
pin. agy loads it automatically. The Sonnet fallback is told to read it.

## Use

In Claude Code, describe the work and ask for Neon. For example:

> Use neon agents: add a Read–Shockley grain-boundary energy function with tests.

Claude writes the brief, dispatches it, reviews the result and reports back.

**Effort.** Both writers default to `xhigh`.

| Say | Effect |
|---|---|
| `effort=high` | both writers use `high` for this session |
| `neon=high` or `sonnet=high` | only that writer changes |
| "make it permanent" | Claude runs `neon.py config --neon-effort high --sonnet-effort high` |

**Literature mode.** For new physics, Claude first sends a research brief with
`--lit`. Neon searches arXiv and OpenAlex, downloads the papers to
`.neon/lit/papers/`, and reports equations with their sources. Claude checks
those sources against the PDFs before any code is written. See
`references/science.md`.

## Safety

These are enforced by the script and agy, not just asked for:

- **Blocked commands.** Neon's agy session denies `rm`, git write commands
  (`commit`, `push`, `add`, `reset`, `checkout`, `stash`, ...) and package
  installs. The list is in `agy-settings.json`; add project rules in
  `.neon/agy-settings.json`.
- **Change tracking.** Every run snapshots the working tree before and after,
  and flags:
  - files changed outside the brief's `## Scope`;
  - deleted files;
  - a moved `HEAD` or a branch switch.
- **Quota check before every dispatch.** If Neon's 5-hour quota is below 5 %, or
  its weekly quota below 2 %, the run stops with exit code 75 and Claude moves
  the task to Sonnet.
- **Silent failures are caught.** agy can exit 0 with an empty reply when a tool
  was denied; the script reports this as exit code 76.

## Commands

Claude runs these for you. They are listed here for reference and debugging.

```bash
N="python3 ~/.claude/skills/neon-agents/scripts/neon.py"
$N init                                    # prepare the current project
$N quota                                   # Neon quota; exit 75 = use Sonnet
$N run --task .neon/tasks/T.md [--effort high] [--lit]
$N run --resume <conversation_id> --message-file fix.md --task-scope-from <run_id>
$N fallback-prompt --task .neon/tasks/T.md # prompt for the Sonnet subagent
$N snapshot --task .neon/tasks/T.md        # before a Sonnet run
$N collect --run <run_id>                  # after a Sonnet run
$N config [--neon-effort high|xhigh] [--sonnet-effort high|xhigh]
```

Each run leaves `.neon/runs/<run_id>/` with `result.json`, `report.md`,
`changes.diff`, `prompt.md` and the agy logs.

| Exit | Meaning |
|---|---|
| 0 | done; ready for review |
| 75 | Neon quota exhausted; use the Sonnet fallback |
| 76 | empty reply; a command was denied in headless mode |
| 77 | guard violation (scope, deletion, `HEAD` moved) |
| 78 | missing `GEMINI.md`, `agy` or `uv` |
| 79 | too many Neon runs active (default limit 2) |
| 124 | timeout |

## Configuration

`config.json`:

| Key | Default | Meaning |
|---|---|---|
| `neon_effort` / `sonnet_effort` | `xhigh` | default effort per writer (`high` or `xhigh`) |
| `neon_5h_min_remaining` | `0.05` | below this 5-hour fraction, fall back to Sonnet |
| `neon_weekly_min_remaining` | `0.02` | below this weekly fraction, fall back to Sonnet |
| `timeout_seconds` | `3600` | per Neon run |
| `max_concurrent_neon` | `2` | parallel Neon runs |

## Good to know

- In agy the effort is part of the model name (`gemini-4-neon-xhigh`).
  Combining a model name with `--effort` is an error.
- agy's Sonnet stops at `high`, so the `xhigh` fallback runs as a Claude Code
  subagent and uses your Claude plan's quota.
- A literature run costs much more than a code task: about 9 % of Neon's 5-hour
  quota for two research questions, against 2 to 3 % for a small code task.
- All writers share one working tree, so parallel briefs need separate `Scope`s.

## Files

```
SKILL.md                    instructions Claude follows
scripts/neon.py             dispatcher: quota, guards, runs, fallback
agy-settings.json           commands denied to Neon
config.json                 defaults
references/brief-template.md
references/science.md       literature workflow and source checking
templates/GEMINI.md         starting point for a project's writer rules
```
