# Troubleshooting

Start with `neon.py doctor`: it names a missing model, a low quota, an invalid
config, a run that was never closed and an agy version these notes were not
measured on.

## Dispatching

| Symptom or mistake | What happens | What to do |
|---|---|---|
| Brief without `## Scope` bullets | nothing could be checked for out-of-scope edits | `run` and `fallback-start` refuse with exit 78; `check` finds it earlier |
| `SCOPE_OVERLAP` (exit 79) | a run that is still active holds files of this Scope | wait, `collect` a forgotten fallback run, or use `--worktree` |
| `fallback-start` without a later `collect` | the run stays active and claims its Scope for up to 4 hours (`fallback_active_max_seconds`) | always `collect`, also when the subagent failed; `doctor` lists such runs |
| Carbon, Helium or Hydrogen as a way round Neon's quota | agy counts them in one Gemini quota: refused too (75) | fall back to agy's Sonnet, or dispatch with `--writer auto` |
| `xhigh` with Carbon, agy's Sonnet or Opus | they stop at `high`: refused | Neon, or the Claude Code subagent, for `xhigh` |
| A model is not offered any more | `doctor` fails under `models` | correct the model prefix (`agy models` lists the names) |
| `--lit` without `uv` | the writer would try to install software | `run --lit` refuses with exit 78 |
| Committing while a run is active | `index_changed` and `head_moved` fire on a clean run | commit only when `status` shows no active run |

## Commands the writer runs

| Symptom | Cause | What to do |
|---|---|---|
| Exit 127, `No such file or directory` for the project's interpreter | agy runs each command where only the workspace is visible | add the environment's folder to `agy_add_dirs` in `.neon/config.json` |
| Downloads fail, the run still ends `OK` with an empty-handed report | agy's sandbox proxy refuses every host no rule allows | `--lit` allows the hosts in `lit_allow_hosts`; read `network_refused` |
| `Invoke-WebRequest` fails with a certificate error, allowed host or not | Windows PowerShell does not trust the proxy's certificate | curl, or Python run through `uv run` |
| `blocked_commands` in the result | the command hook refused a git write, a deletion or an install | read in the report what the writer needed, and do it yourself if it is right |
| `hook_warning` in the result | agy did not ask the hook | `doctor --probe`; until it passes, look closely at `forbidden_commands` and the state guards |

## Isolated runs

| Mistake | What happens | What to do |
|---|---|---|
| Reviewing an isolated run in the working tree | the change is not there yet, so tests run on the old code | `verify --run` and `review --run` work in the worktree; `apply` first for anything else |
| A project installed in editable mode (`pip install -e`) | the worktree's tests import the package from the main tree | put the source folder first in every command (`PYTHONPATH=src python -m pytest ...`), in `GEMINI.md` and in the Acceptance bullets, or do not isolate |
| Uncommitted work the task needs | the writer starts from the last commit and does not see it | commit first, or do not isolate |

## agy itself

`neon.py` handles these; they matter when you look at agy's logs or are tempted
to call agy by hand. Don't: output files land in the working tree and no guard
runs.

| Call | What happens |
|---|---|
| `agy -p --mode accept-edits` | shell commands are silently denied: rc 0, `SUCCESS`, empty reply. `neon.py` uses `--mode auto` and maps an empty reply to exit 76 |
| `agy -p --mode plan` | no command runs; on 1.6.1 the model writes a plan outside the repository and asks for approval. `run --plan` uses `--mode auto` and flags any change |
| `--model gemini-4-neon-high --effort xhigh` | "invalid model selection": the effort is part of the model name |
| rc 0 | agy exits 0 even when tools were denied: read `status` in `result.json` |

## The Claude Code subagent

| Mistake | What happens | What to do |
|---|---|---|
| Building the prompt by hand | the subagent starts in the session's folder and can write the brief's relative paths into the wrong repository | use `fallback-start`, which pins the project root |
| Agent call without `model: "sonnet"` | it inherits the session's model and burns the plan | pass the `agent` settings from `fallback-start` on every call |
