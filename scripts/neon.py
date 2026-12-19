#!/usr/bin/env python3
"""neon-agents dispatcher.

Runs a writer brief on Gemini 4 Neon through the Antigravity CLI (``agy``)
and gives the orchestrator a machine-readable result: quota pre-check,
a command hook against git writes and deletions, detection of silently denied
tools, a per-run change set with scope, git-state and protected-file guards,
and conversation resume for review rounds. The same guards wrap the two
fallback writers: agy's Sonnet and a Claude Code Sonnet subagent.

Subcommands
  init             prepare the project (.neon/ dirs, local-only git excludes)
  doctor           check agy, its models, quota, config and project (--probe: the command hook)
  quota            writer quota; exit 75 when the writer must not be used
  config           show or change settings (user, project or session scope)
  run              dispatch a brief to Neon or another agy writer, or resume a conversation
                   (--plan: planning round, any change is a violation; --worktree: isolated checkout;
                   --structured-report: a JSON report checked against the diff)
  apply            copy the change of an isolated run into the working tree
  status           list recent runs, their state and the runs still active
  conversations    the project's agy conversations and the runs in each
  mark             record the review decision for a run (accepted / rejected)
  diff             one diff for a task across all its rounds
  verify           run the brief's Acceptance commands and record the output
  check            read briefs the way a run would: scope, commands, overlaps (no quota)
  review           a second opinion on a run's change from another model (read-only)
  stats            quota, time and acceptance per writer and effort
  revert           put the files a run changed back to their state before it
  clean            delete old run folders
  fallback-start   snapshot + prompt for a Claude Code Sonnet fallback writer
  collect          report what that fallback writer changed
  hook             called by agy before each shell command of a writer
  snapshot, fallback-prompt   the two halves of fallback-start (older form)

Exit codes
  0 ok | 1 error | 75 writer quota exhausted -> next fallback
  76 empty reply (tools denied in headless mode) | 77 guard violation
  78 missing prerequisite (GEMINI.md, agy, uv, a commit, a brief without Scope,
     invalid config) | 79 too many agy runs active, or a Scope another run holds
  80 the run is clean but an Acceptance command failed (run --verify) | 124 timeout

All text files are read and written as UTF-8, whatever the system locale.
Tests: python -m unittest discover -s tests
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

__version__ = "0.4.0"

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"             # shipped defaults, tracked in git
USER_CONFIG_PATH = SKILL_DIR / "config.local.json"  # this machine's settings, git-ignored
BASE_SETTINGS = SKILL_DIR / "agy-settings.json"

EXIT_OK, EXIT_ERR = 0, 1
EXIT_QUOTA, EXIT_EMPTY, EXIT_GUARD = 75, 76, 77
EXIT_PREREQ, EXIT_BUSY, EXIT_VERIFY, EXIT_TIMEOUT = 78, 79, 80, 124

NEON_EFFORTS = ("low", "medium", "high", "xhigh")
CARBON_EFFORTS = ("low", "medium", "high")           # agy offers Carbon up to high
AGY_SONNET_EFFORTS = ("low", "medium", "high")       # agy's Sonnet stops at high
SONNET_EFFORTS = ("low", "medium", "high", "xhigh")  # the Claude Code subagent
EFFORTS = NEON_EFFORTS
# agy shares one quota per model group; these are the bucket ids of `agy usage --json`.
# When one writer of a group is out of quota, so are the others.
QUOTA_GROUPS = {"gemini": ("gemini-5h", "gemini-weekly"), "claude": ("3p-5h", "3p-weekly")}


class Writer(NamedTuple):
    """A model agy can run as a writer. The model name is prefix + effort."""
    name: str      # recorded in results
    alias: str     # what --writer takes
    label: str     # what messages call it
    efforts: tuple
    effort: str    # the default
    prefix: str
    group: str     # key of QUOTA_GROUPS

    @property
    def suffix(self) -> str:   # ends the run id
        return self.name.replace("-", "")

    @property
    def quota_status(self) -> str:
        return self.alias.upper().replace("-", "_") + "_QUOTA"


# name, alias, label, efforts, config keys of the default effort and of the model prefix, group.
# Further writers are entries under `writers` in the skill's config.
BUILT_IN_WRITERS = (
    ("neon", "neon", "Neon", NEON_EFFORTS, "neon_effort", "neon_model_prefix", "gemini"),
    ("carbon", "carbon", "Carbon", CARBON_EFFORTS, "carbon_effort", "carbon_model_prefix",
     "gemini"),
    ("agy-sonnet", "sonnet", "agy's Sonnet", AGY_SONNET_EFFORTS, "agy_sonnet_effort",
     "agy_sonnet_model_prefix", "claude"),
)
AUTO = "auto"   # --writer auto: Neon, or agy's Sonnet when Neon is out of quota
WRITER_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,19}")
MODEL_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# The agy version the statements about its behaviour in SKILL.md and references/
# were measured on. agy updates itself; `doctor` says when they differ.
AGY_MEASURED = "1.6.1"

DEFAULT_CONFIG = {
    "neon_effort": "xhigh",
    "carbon_effort": "high",
    "sonnet_effort": "xhigh",
    "agy_sonnet_effort": "high",
    "neon_model_prefix": "gemini-4-neon-",
    "carbon_model_prefix": "gemini-4-carbon-",
    "agy_sonnet_model_prefix": "claude-sonnet-5-5-",
    # More agy models to write with, by name: model_prefix, efforts, effort (the
    # default) and quota ("gemini" or "claude"). Only the skill's own config files.
    "writers": {},
    # Used when `run` names no --writer; "auto" is allowed.
    "default_writer": "neon",
    "neon_5h_min_remaining": 0.05,
    "neon_weekly_min_remaining": 0.02,
    # A literature run costs several times a code task, so it needs more headroom.
    "neon_5h_min_remaining_lit": 0.15,
    "timeout_seconds": 3600,
    "max_concurrent_neon": 2,
    # A fallback (Sonnet) snapshot has no process to watch. If nobody collects
    # it, it stops counting as an active run after this many seconds.
    "fallback_active_max_seconds": 14400,
    "session_override_hours": 12,
    # Longer prompts are handed to agy as a file reference (command-line limits).
    "max_inline_prompt_chars": 20000,
    "agy_sandbox": False,
    # Ask scripts/neon.py before every shell command the writer runs, and refuse
    # what the deny list names. agy's own deny rules do not stop a command.
    "command_hook": True,
    # Files git ignores but a writer must never touch; globs relative to the root.
    # The .neon entries are what this script itself obeys: settings, the report
    # schema and the briefs, whose Acceptance commands `verify` runs.
    "protected_paths": ["GEMINI.md", ".env", ".env.*",
                        ".neon/agy-settings.json", ".neon/config.json",
                        ".neon/session.json", ".neon/report-schema.json",
                        ".neon/tasks/**/*"],
    "ai_trace_check": True,
    "keep_runs_days": 14,
    # stream-json gives the conversation id at once, the commands the writer ran
    # and the text written so far when a run is stopped; json is the older form.
    "agy_output_format": "stream-json",
    "structured_report": False,
    # Run the brief's Acceptance commands as soon as a run ends clean (`run --verify`).
    "verify_after_run": False,
    # Who gives the second opinion (`review`).
    "review_writer": "opus",
    # Opus at low found a planted bug for 7.5 % of the 5-hour Claude quota: a
    # review is dear, so a higher effort is something to ask for.
    "review_effort": "low",
    # Run every new task in its own git worktree (see `run --worktree`).
    "isolate_runs": False,
    # Folders outside the repository to compare before and after a run. The
    # skill's own folder is always watched.
    "watch_paths": [],
    "watch_max_files": 5000,
    # Folders outside the repository the writer's commands need, such as the
    # environment of the project's interpreter. agy runs each command where only
    # the workspace is visible: anything else is "No such file or directory".
    # Each one is passed with --add-dir and watched (a digest per package folder).
    # Usually set by the project, which knows its own environment; the session
    # layer cannot set it.
    "agy_add_dirs": [],
    # A --lit run gives uv a cache of its own in the run folder, removed when
    # the run ends. agy runs the writer's commands where they cannot write
    # outside the project, and uv's own cache is in the user's profile.
    "lit_own_uv_cache": True,
    # Hosts a --lit run may read. agy's sandbox proxy refuses every HTTP request
    # that no rule allows, the package index of the skills' scripts included.
    "lit_allow_hosts": ["pypi.org", "files.pythonhosted.org", "arxiv.org",
                        "export.arxiv.org", "api.openalex.org"],
}
OUTPUT_FORMATS = ("stream-json", "json")
# Lists a config layer can extend but never shorten, and the only keys the
# short-lived session layer may set: a file inside the project (which a writer
# can reach) must not be able to switch a guard off.
ADDITIVE_KEYS = ("protected_paths", "watch_paths", "lit_allow_hosts", "agy_add_dirs")
# Keys only the skill's own config files may set, never a file inside the
# project: a host opened there would let a later run send what it read to a
# server of the writer's choosing. (`agy_add_dirs` may come from the project:
# its config is a protected file, so a writer that adds a folder there is
# flagged in that same run, and every added folder is watched.)
# The same goes for the models that may receive the code, and for the hook that
# stops the writer's forbidden commands.
MODEL_PREFIX_KEYS = tuple(row[5] for row in BUILT_IN_WRITERS)
USER_ONLY_KEYS = ("lit_allow_hosts", "writers", "command_hook", *MODEL_PREFIX_KEYS)
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
SESSION_KEYS = ("neon_effort", "carbon_effort", "sonnet_effort", "agy_sonnet_effort",
                "default_writer", "neon_5h_min_remaining",
                "neon_weekly_min_remaining", "neon_5h_min_remaining_lit", "timeout_seconds",
                "max_concurrent_neon")
FRACTION_KEYS = ("neon_5h_min_remaining", "neon_weekly_min_remaining",
                 "neon_5h_min_remaining_lit")
POSITIVE_KEYS = ("timeout_seconds", "max_concurrent_neon", "fallback_active_max_seconds",
                 "session_override_hours", "max_inline_prompt_chars", "watch_max_files")
EXCLUDE_MARKER = "# neon-agents: local-only orchestration files (never committed)"
EXCLUDE_LINES = ["/GEMINI.md", "/.neon/", "/.licenses/"]
DENIED_PATTERNS = ("auto-denied", "permission denied", "deny rule", "cannot prompt")
HASH_LIMIT = 64 * 1024 * 1024  # files above this are compared by size+mtime

# Failure kinds are read only from agy's own error channels (the JSON reply and
# the "AGY_ERROR:", "error:" and "[agy]" lines on stderr), never from the output
# of the tools the writer ran: a test log that says "exhausted" is not a quota error.
AGY_ERROR_RE = re.compile(r"^AGY_ERROR:\s*(\{.*\})\s*$", re.M)
AGY_LINE_PREFIXES = ("AGY_ERROR:", "error:", "[agy]")
TIMEOUT_RE = re.compile(r"print[_ ]timeout|deadline[_ ]exceeded", re.I)
QUOTA_RE = re.compile(r"resource[_ ]exhausted|quota", re.I)
CONVERSATION_RE = re.compile(r"Created conversation ([0-9A-Za-z][0-9A-Za-z-]{7,})")
AI_TRACE_RE = re.compile(
    r"\b(gemini|claude|chatgpt|copilot|llm|ai[- ]generated|language model)\b", re.I)
NOT_A_PATH = {"none", "n/a", "na", "nothing", "-"}
EXIT_CODE_RE = re.compile(r"exited with code (-?\d+)")
# The scope of a read-only round: it matches no path, so any change is flagged.
NO_WRITES = ["(read-only round: nothing may change)"]
WATCH_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
# An added folder is watched as one digest per folder down to this depth
# (`lib/python3.12/site-packages/<package>` in an environment), each covering
# everything below it: a Python environment can hold some 100 000 files.
ADDED_DIR_DEPTH = 4
REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "files_changed": {"type": "array", "items": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "change": {"type": "string"}},
            "required": ["path", "change"]}},
        "verification": {"type": "array", "items": {
            "type": "object",
            "properties": {"command": {"type": "string"}, "result": {"type": "string"}},
            "required": ["command", "result"]}},
        "physics_and_sources": {"type": "string"},
        "open_questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "files_changed", "verification", "physics_and_sources",
                 "open_questions"],
}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["accept", "fix", "reject"]},
        "summary": {"type": "string"},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "file": {"type": "string"}, "line": {"type": "integer"},
                "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                "problem": {"type": "string"}, "suggestion": {"type": "string"}},
            "required": ["file", "line", "severity", "problem", "suggestion"]}},
    },
    "required": ["verdict", "summary", "findings"],
}
SUMMARY_KEYS = ("run_id", "writer", "model", "status", "exit_code", "conversation_id",
                "seconds", "review_of", "verdict", "findings", "verify", "worktree",
                "changed_files", "attributed_to_other_runs", "guards",
                "denied_tools", "network_refused", "ai_trace_hits", "lit_changes", "report_check",
                "partial_report", "blocked_commands", "hook_warning", "quota_used",
                "quota_warning", "writer_note", "agy_note", "error", "note", "next",
                "report_file", "diff_file")


class PrereqError(Exception):
    """Something the user or the orchestrator must fix before a run can start."""


# ----------------------------------------------------------------- helpers
def now_stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def read_text(path) -> str:
    """UTF-8 (a BOM is tolerated), independent of the system locale."""
    return Path(path).read_text(encoding="utf-8-sig")


def write_text(path, text: str) -> None:
    Path(path).write_text(text, encoding="utf-8", newline="\n")


def read_json(path, default=None):
    try:
        return json.loads(read_text(path))
    except (OSError, ValueError):
        return default


def emit(obj: dict) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def neon_dir(root: Path) -> Path:
    return root / ".neon"


# ------------------------------------------------------------------ config
def _config_layer(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(read_text(path))
    except ValueError as exc:
        raise PrereqError(f"config: {path} is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise PrereqError(f"config: {path} must hold a JSON object")
    return data


def writer_table(cfg: dict) -> dict[str, Writer]:
    """Every agy writer by its recorded name: the built-in ones and the config's."""
    table = {name: Writer(name, alias, label, efforts, cfg[effort_key], cfg[prefix_key], group)
             for name, alias, label, efforts, effort_key, prefix_key, group in BUILT_IN_WRITERS}
    for name, spec in (cfg.get("writers") or {}).items():
        table[name] = Writer(name, name, name.capitalize(), tuple(spec["efforts"]),
                             spec["effort"], spec["model_prefix"], spec["quota"])
    return table


def find_writer(cfg: dict, name: str) -> Writer:
    """The writer a user means by ``name`` (its alias or its recorded name)."""
    table = writer_table(cfg)
    for writer in table.values():
        if name in (writer.alias, writer.name):
            return writer
    raise PrereqError(f"unknown writer {name!r}; known: "
                      + ", ".join(sorted(w.alias for w in table.values()))
                      + " (add one under 'writers' in the skill's config.local.json)")


def writer_problems(writers) -> list[str]:
    if not isinstance(writers, dict):
        return ["writers must be an object of name: settings"]
    problems = []
    taken = {n for row in BUILT_IN_WRITERS for n in row[:2]} | {AUTO}
    for name, spec in writers.items():
        where = f"writers.{name}"
        if name in taken:
            problems.append(f"{where}: the name is taken by a built-in writer")
        elif not WRITER_NAME_RE.fullmatch(name):
            problems.append(f"{where}: a name is lower-case letters, digits and hyphens")
        if not isinstance(spec, dict):
            problems.append(f"{where} must be an object")
            continue
        efforts = spec.get("efforts")
        if not isinstance(efforts, list) or not efforts or any(e not in EFFORTS for e in efforts):
            problems.append(f"{where}.efforts must list some of {', '.join(EFFORTS)}")
        elif spec.get("effort") not in efforts:
            problems.append(f"{where}.effort must be one of its efforts")
        if not MODEL_PREFIX_RE.fullmatch(str(spec.get("model_prefix") or "")):
            problems.append(f"{where}.model_prefix must be the model name without its effort")
        if spec.get("quota") not in tuple(QUOTA_GROUPS):
            problems.append(f"{where}.quota must be one of {', '.join(QUOTA_GROUPS)}")
    return problems


def validate_config(cfg: dict) -> None:
    problems = writer_problems(cfg.get("writers"))
    if not problems:
        names = {n for w in writer_table(cfg).values() for n in (w.alias, w.name)} | {AUTO}
        if cfg.get("default_writer") not in tuple(names):
            problems.append(f"default_writer must be one of {', '.join(sorted(names))} "
                            f"(got {cfg.get('default_writer')!r})")
    for key in ("command_hook", "verify_after_run"):
        if not isinstance(cfg.get(key), bool):
            problems.append(f"{key} must be true or false")
    for key in MODEL_PREFIX_KEYS:
        if not MODEL_PREFIX_RE.fullmatch(str(cfg.get(key) or "")) or not isinstance(cfg[key], str):
            problems.append(f"{key} must be the model name without its effort "
                            f"(got {cfg.get(key)!r})")
    if cfg.get("review_effort") not in EFFORTS:
        problems.append(f"review_effort must be one of {', '.join(EFFORTS)} "
                        f"(got {cfg.get('review_effort')!r})")
    for key, allowed in (("neon_effort", NEON_EFFORTS), ("carbon_effort", CARBON_EFFORTS),
                         ("sonnet_effort", SONNET_EFFORTS),
                         ("agy_sonnet_effort", AGY_SONNET_EFFORTS)):
        if cfg.get(key) not in allowed:
            problems.append(f"{key} must be one of {', '.join(allowed)} (got {cfg.get(key)!r})")
    for key in FRACTION_KEYS:
        val = cfg.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not 0 <= val <= 1:
            problems.append(f"{key} must be a fraction between 0 and 1 (got {val!r})")
    for key in POSITIVE_KEYS:
        val = cfg.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            problems.append(f"{key} must be a positive number (got {val!r})")
    for key in ("protected_paths", "watch_paths"):
        if not isinstance(cfg.get(key), list):
            problems.append(f"{key} must be a list of paths")
    hosts = cfg.get("lit_allow_hosts")
    if not isinstance(hosts, list):
        problems.append("lit_allow_hosts must be a list of host names")
    else:
        for host in hosts:
            if not isinstance(host, str) or not HOST_RE.fullmatch(host):
                problems.append(f"lit_allow_hosts: {host!r} is not a plain host name "
                                "(lower case, no scheme, path, wildcard or port)")
    dirs = cfg.get("agy_add_dirs")
    if not isinstance(dirs, list):
        problems.append("agy_add_dirs must be a list of folders")
    else:
        for folder in dirs:
            if not isinstance(folder, str) or not folder.strip() \
                    or not expand_path(folder).is_absolute():
                problems.append(f"agy_add_dirs: {folder!r} is not an absolute path")
    if cfg.get("agy_output_format") not in OUTPUT_FORMATS:
        problems.append(f"agy_output_format must be one of {', '.join(OUTPUT_FORMATS)} "
                        f"(got {cfg.get('agy_output_format')!r})")
    if problems:
        raise PrereqError("config: " + "; ".join(problems))


def expand_path(text: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(text)))


def added_dirs(cfg: dict) -> list[Path]:
    """The ``agy_add_dirs`` folders, as paths."""
    return [expand_path(d) for d in cfg.get("agy_add_dirs") or []]


def _merge_layer(cfg: dict, layer: dict) -> None:
    for key, value in layer.items():
        if key in ADDITIVE_KEYS and isinstance(value, list) and isinstance(cfg.get(key), list):
            cfg[key] = cfg[key] + [v for v in value if v not in cfg[key]]
        elif key == "writers" and isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **value}
        elif key == "agy_sandbox":
            cfg[key] = bool(cfg.get(key)) or bool(value)   # a layer can only switch it on
        else:
            cfg[key] = value


def load_config(root: Path | None = None) -> dict:
    """Defaults < skill config.json < config.local.json < project < session."""
    cfg = {k: list(v) if isinstance(v, list) else v for k, v in DEFAULT_CONFIG.items()}
    _merge_layer(cfg, _config_layer(CONFIG_PATH))
    _merge_layer(cfg, _config_layer(USER_CONFIG_PATH))
    if root is not None:
        project = _config_layer(neon_dir(root) / "config.json")
        watched = cfg["watch_max_files"]
        _merge_layer(cfg, {k: v for k, v in project.items() if k not in USER_ONLY_KEYS})
        with contextlib.suppress(TypeError):   # a project can raise the cap, not lower it
            cfg["watch_max_files"] = max(watched, cfg["watch_max_files"])
        session = _config_layer(neon_dir(root) / "session.json")
        try:
            age = time.time() - float(session.get("set_at") or 0)
        except (TypeError, ValueError):
            age = float("inf")
        values = session.get("values")
        if isinstance(values, dict) and age < cfg.get("session_override_hours", 12) * 3600:
            _merge_layer(cfg, {k: v for k, v in values.items() if k in SESSION_KEYS})
    validate_config(cfg)
    return cfg


# --------------------------------------------------------------- processes
def pid_alive(pid) -> bool:
    """True if a process with this pid is running.

    Never use os.kill(pid, 0) for this on Windows: signal 0 is CTRL_C_EVENT
    there, so the "probe" interrupts the process instead of testing it.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists, not ours
        code = wintypes.DWORD()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop a process together with everything it started."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def run_process(cmd: list[str], cwd: Path, timeout: float) -> tuple[int | None, str, str, bool]:
    """Run the writer; returns (returncode, stdout, stderr, timed_out).

    On timeout, or when this script is interrupted, the whole process tree is
    stopped, so no shell or test run started by the writer keeps editing the tree.
    """
    return _spawn(cmd, cwd, timeout)


def run_shell(command: str, cwd: Path, timeout: float) -> tuple[int | None, str, str, bool]:
    """Run one shell command line (an Acceptance check) the same guarded way."""
    return _spawn(command, cwd, timeout, shell=True)


def _spawn(cmd, cwd: Path, timeout: float,
           shell: bool = False) -> tuple[int | None, str, str, bool]:
    """Run cmd in its own process group and stop its whole tree on timeout."""
    group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
             else {"start_new_session": True})
    proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", shell=shell, **group)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out, err = "", ""
    except BaseException:
        kill_tree(proc)
        raise
    return proc.returncode, out or "", err or "", timed_out


def _first_existing(*paths: Path) -> str | None:
    for p in paths:
        if p.exists():
            return str(p)
    return None


def find_agy() -> str | None:
    """agy on PATH, else its usual install folders (Unix and Windows)."""
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
    return shutil.which("agy") or _first_existing(
        home / ".local/bin/agy", local / "agy/bin/agy.exe", home / ".local/bin/agy.exe")


def agy_output(agy: str, *args: str, timeout: float = 60) -> str:
    """What an agy query command prints, or "" when it cannot be run."""
    try:
        res = subprocess.run([agy, *args], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=timeout, cwd=str(Path.home()))
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout


def agy_version(agy: str) -> str | None:
    found = re.search(r"\d+\.\d+\.\d+\S*", agy_output(agy, "--version"))
    return found.group(0) if found else None


def agy_models(agy: str) -> list[str]:
    """Model names of `agy models` (name, tab, title); empty when not signed in."""
    return [line.split("\t")[0].strip() for line in agy_output(agy, "models").splitlines()
            if "\t" in line]


def find_uv() -> str | None:
    home = Path.home()
    return shutil.which("uv") or _first_existing(
        home / ".local/bin/uv", home / ".local/bin/uv.exe", home / ".cargo/bin/uv.exe")


# --------------------------------------------------------------------- git
def git(root: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout


def git_bytes(root: Path, *args: str) -> tuple[int, bytes]:
    res = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    return res.returncode, res.stdout


def find_root(arg: str | None) -> Path | None:
    start = Path(arg or os.getcwd()).resolve()
    res = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace")
    return Path(res.stdout.strip()) if res.returncode == 0 and res.stdout.strip() else None


def project_root(arg: str | None) -> Path:
    root = find_root(arg)
    if root is None:
        raise PrereqError(f"not a git repository: {Path(arg or os.getcwd()).resolve()}")
    return root


def require_clean_base(root: Path) -> None:
    """The change guards need a commit to compare with and a tree without conflicts."""
    res = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"],
                         capture_output=True)
    if res.returncode != 0:
        raise PrereqError("the repository has no commit yet: make an initial commit first, "
                          "the change guards need a base to compare with")
    if git(root, "ls-files", "-u", check=False).strip():
        raise PrereqError("the working tree has unresolved merge conflicts: resolve them "
                          "before dispatching a writer")


def ensure_layout(root: Path) -> dict:
    nd = neon_dir(root)
    for sub in ("tasks", "runs", "active", "lit/papers"):
        (nd / sub).mkdir(parents=True, exist_ok=True)
    exclude = Path(git(root, "rev-parse", "--git-path", "info/exclude").strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = read_text(exclude) if exclude.exists() else ""
    added = False
    if EXCLUDE_MARKER not in text:
        block = "\n".join([EXCLUDE_MARKER, *EXCLUDE_LINES]) + "\n"
        write_text(exclude, text + ("" if text.endswith("\n") or not text else "\n") + block)
        added = True
    return {"exclude_file": str(exclude), "exclude_block_added": added}


# ------------------------------------------------------------------ quota
def fetch_usage() -> tuple[dict | None, str | None]:
    """Quota buckets of ``agy usage`` by id, or (None, why it could not be read)."""
    agy = find_agy()
    if not agy:
        return None, "agy not found"
    try:
        res = subprocess.run([agy, "usage", "--json"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=90,
                             cwd=str(Path.home()))
        groups = json.loads(res.stdout)["command"]["data"]["groups"]
    except Exception as exc:  # noqa: BLE001 - report, never crash the dispatcher
        return None, f"could not read agy usage: {exc}"
    buckets = {}
    for grp in groups:
        for b in grp.get("buckets", []):
            buckets[b.get("id")] = {"remaining": b.get("remaining_fraction"),
                                    "reset_time": b.get("reset_time")}
    return buckets, None


def judge_quota(buckets: dict, cfg: dict, writer: str = "neon", lit: bool = False) -> dict:
    """May this writer be used, given the quota buckets? ``ok`` is None when unknown."""
    five_id, week_id = QUOTA_GROUPS[writer_table(cfg)[writer].group]
    five_min = cfg["neon_5h_min_remaining_lit"] if lit else cfg["neon_5h_min_remaining"]
    week_min = cfg["neon_weekly_min_remaining"]
    out = {"writer": writer, "ok": None, "neon_ok": None,
           "five_hour": buckets.get(five_id), "weekly": buckets.get(week_id),
           "thresholds": {"five_hour_min": five_min, "weekly_min": week_min}}
    r5 = (out["five_hour"] or {}).get("remaining")
    rw = (out["weekly"] or {}).get("remaining")
    reasons = []
    if r5 is not None and r5 < five_min:
        reasons.append(f"5-hour remaining {r5:.1%} < {five_min:.0%}"
                       + (" (literature runs need more headroom)" if lit else ""))
    if rw is not None and rw < week_min:
        reasons.append(f"weekly remaining {rw:.1%} < {week_min:.0%}")
    out["ok"] = out["neon_ok"] = not reasons   # "neon_ok" is the older name of "ok"
    if reasons:
        out["reasons"] = reasons
    if r5 is None or rw is None:
        out["note"] = "some quota figures unavailable; quota errors are still caught at run time"
    return out


def read_quota(cfg: dict, writer: str = "neon", lit: bool = False) -> dict:
    buckets, error = fetch_usage()
    if buckets is None:
        return {"writer": writer, "ok": None, "neon_ok": None, "five_hour": None,
                "weekly": None, "error": error}
    return judge_quota(buckets, cfg, writer, lit)


def quota_ok(quota: dict) -> bool | None:
    return quota.get("ok") if "ok" in quota else quota.get("neon_ok")


def quota_figures(quota: dict) -> dict:
    return {key: (quota.get(key) or {}).get("remaining") for key in ("five_hour", "weekly")}


def quota_exhausted(quota: dict) -> bool | None:
    """Does ``agy usage`` confirm that the writer is out of quota?

    True or False when the figures settle it, None when they are unavailable.
    """
    if quota_ok(quota) is False:
        return True
    figures = list(quota_figures(quota).values())
    if any(f is None for f in figures):
        return None
    return any(f <= 0.005 for f in figures)


# -------------------------------------------------------- brief and scope
def section_bullets(brief: str, heading: str) -> list[str]:
    """Bullet lines under a '## <heading>' section."""
    lines, inside = [], False
    for line in brief.splitlines():
        if re.match(r"^#{1,6}\s", line):
            inside = bool(re.match(rf"^#{{1,6}}\s+{heading}\b", line, re.I))
            continue
        if inside and re.match(r"^\s*[-*]\s+", line):
            lines.append(line)
    return lines


def parse_scope(brief: str) -> list[str]:
    """Bullets under a '## Scope' heading, one path or glob each.

    A path in backticks may contain spaces; without backticks the first word
    counts. Bullets such as "none" are not paths.
    """
    scope = []
    for line in section_bullets(brief, "Scope"):
        m = (re.match(r"^\s*[-*]\s+`([^`]+)`", line) or re.match(r"^\s*[-*]\s+(\S+)", line))
        token = m.group(1).strip() if m else ""
        if token and token.lower().rstrip(".:,;") not in NOT_A_PATH:
            scope.append(token)
    return scope


def acceptance_commands(brief: str) -> list[str]:
    """Commands of the '## Acceptance' section: bullets that start with a backticked command."""
    cmds = []
    for line in section_bullets(brief, "Acceptance"):
        m = re.match(r"^\s*[-*]\s+`([^`]+)`", line)
        if m:
            cmds.append(m.group(1).strip())
    return cmds


def glob_regex(pattern: str) -> re.Pattern:
    """Path glob: '*' and '?' stay inside one folder, '**' crosses folders."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[" and "]" in pattern[i + 1:]:
            end = pattern.index("]", i + 1)
            body = pattern[i + 1:end]
            out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


def in_scope(path: str, scope: list[str]) -> bool:
    for pat in scope:
        pat = pat.replace("\\", "/")
        if pat.startswith("./"):
            pat = pat[2:]
        if pat.endswith("/"):
            if path.startswith(pat):
                return True
        elif path == pat or path.startswith(pat + "/"):   # a file, or a folder named bare
            return True
        elif any(ch in pat for ch in "*?[") and glob_regex(pat).match(path):
            return True
    return False


def scope_base(entry: str) -> str:
    """A scope entry as a plain path: forward slashes, no leading ./ or trailing /."""
    return entry.replace("\\", "/").removeprefix("./").rstrip("/")


def shared_scope(one: list[str], two: list[str], files: list[str]) -> list[str]:
    """What both scopes cover: the repository's files, and paths either one names outright.

    Two globs that could only meet in a file nobody has written yet are not seen.
    """
    shared = {p for p in files if in_scope(p, one) and in_scope(p, two)}
    for mine, other in ((one, two), (two, one)):
        for entry in map(scope_base, mine):
            if not any(ch in entry for ch in "*?[") and (
                    in_scope(entry, other) or entry in map(scope_base, other)):
                shared.add(entry)
    return sorted(shared)


SHELL_BUILTINS = frozenset({"cd", "set", "export", "echo", "dir", "type", "source", "test", "call"})


def check_brief(root: Path, path: Path, cfg: dict, deny: list[str]) -> dict:
    """What would make a run of this brief fail or prove nothing, found without running it."""
    out: dict = {"task": str(path), "errors": [], "warnings": []}
    if not path.is_file():
        out["errors"].append("the brief does not exist")
        return out
    brief = read_text(path)
    scope = parse_scope(brief)
    if not scope:
        out["errors"].append("no bullets under a '## Scope' heading")
    for entry in scope:
        base = scope_base(entry)
        if "<" in entry or ">" in entry:
            out["errors"].append(f"Scope: {entry} is still the template's placeholder")
        elif base.startswith("/") or re.match(r"[A-Za-z]:", base) or ".." in base.split("/"):
            out["errors"].append(f"Scope: {entry} is outside the repository")
        elif base != ".neon/lit" and any(glob_regex(pat).match(base)
                                         for pat in cfg["protected_paths"]):
            out["errors"].append(f"Scope: {entry} is a protected file no writer may touch")
        elif not any(ch in base for ch in "*?[") and not (root / base).parent.is_dir():
            out["warnings"].append(f"Scope: the folder of {entry} does not exist (a typo?)")
    commands = acceptance_commands(brief)
    if not commands:
        out["warnings"].append("Acceptance has no bullet that starts with a command in "
                               "backticks: `verify` would check nothing")
    for command in commands:
        for hit in forbidden_commands([{"command": command}], deny):
            out["warnings"].append(f"Acceptance: the writer may not run {hit!r} itself")
        words = command.split()
        while words and "=" in words[0]:   # NAME=value before the program
            words.pop(0)
        word = words[0].strip("'\"") if words else ""
        if re.fullmatch(r"[\w./\\:-]+", word) and word.lower() not in SHELL_BUILTINS \
                and not shutil.which(word) and not (root / word).exists():
            out["warnings"].append(f"Acceptance: {word} was not found on this machine")
    for heading in ("Goal", "Report"):
        if not re.search(rf"^#{{1,6}}\s+{heading}\b", brief, re.I | re.M):
            out["warnings"].append(f"no '## {heading}' section")
    return out


def cmd_check(a) -> int:
    root = project_root(a.project)
    cfg = load_config(root)
    deny = deny_rules_of(root)
    paths = [Path(t).resolve() for t in a.task]
    tasks = [check_brief(root, path, cfg, deny) for path in paths]
    files = list_files(root)
    scopes = [(str(p), parse_scope(read_text(p)) if p.is_file() else []) for p in paths]
    held = [(rid, scope) for rid, scope in other_run_scopes(root, "", None, cfg).items()]
    overlaps = []
    for i, (name, scope) in enumerate(scopes):
        overlaps += [{"task": name, "with": other, "shared": shared[:20]}
                     for other, theirs in scopes[i + 1:] + held
                     if (shared := shared_scope(scope, theirs, files))]
    failed = any(t["errors"] for t in tasks)
    status = ("FAIL" if failed else
              "WARN" if overlaps or any(t["warnings"] for t in tasks) else "OK")
    out = {"status": status, "tasks": tasks}
    if overlaps:
        out["overlaps"] = overlaps
        out["next"] = "run these one after the other, or with --worktree"
    emit(out)
    return EXIT_PREREQ if failed else EXIT_OK


# ------------------------------------------------------------ run records
def iter_results(root: Path):
    """(run_dir, result) for every run that has a result.json, oldest first."""
    found = []
    for path in (neon_dir(root) / "runs").glob("*/result.json"):
        rec = read_json(path)
        if isinstance(rec, dict):
            ts = rec.get("started_ts")
            if not isinstance(ts, (int, float)):
                ts = path.stat().st_mtime
            found.append((ts, path.parent, rec))
    found.sort(key=lambda item: item[0])
    return [(run_dir, rec) for _, run_dir, rec in found]


def runs_of_conversation(root: Path, conversation_id: str) -> list[dict]:
    """Results of the runs in this agy conversation, newest first."""
    return [rec for _, rec in reversed(iter_results(root))
            if rec.get("conversation_id") == conversation_id]


# What later rounds take from a record: the scope they are checked against, the
# commands `verify` runs and the folder the task lives in.
TRUSTED_FIELDS = ("conversation_id", "task", "scope", "acceptance", "worktree", "writer")


def trusted_records(root: Path) -> dict[str, dict]:
    """Those fields of every finished run, by run folder."""
    return {d.name: {k: rec.get(k) for k in TRUSTED_FIELDS} for d, rec in iter_results(root)}


def changed_records(before: dict[str, dict], after: dict[str, dict],
                    conversation_id: str | None) -> list[str]:
    """Runs whose record was rewritten, or forged into this run's own conversation.

    Review decisions touch other fields, so they do not count. A record that is
    gone is not listed either (`clean` may run meanwhile): a later round then has
    no scope or commands to go by, and stops.
    """
    return sorted(name for name, rec in after.items()
                  if (rec != before[name] if name in before
                      else conversation_id and rec["conversation_id"] == conversation_id))


def scope_for_conversation(root: Path, conversation_id: str) -> list[str]:
    """Scope of the most recent recorded run in this agy conversation."""
    return next((rec["scope"] for rec in runs_of_conversation(root, conversation_id)
                 if rec.get("scope")), [])


def new_run_dir(root: Path, base_id: str) -> tuple[str, Path]:
    """Create the run folder; a second run in the same second gets a numbered id."""
    runs = neon_dir(root) / "runs"
    run_id, n = base_id, 1
    while True:
        try:
            (runs / run_id).mkdir(parents=True)
            return run_id, runs / run_id
        except FileExistsError:
            n += 1
            run_id = f"{base_id}-{n}"


@contextlib.contextmanager
def active_lock(root: Path, wait: float = 15.0):
    """Serialise "count the active runs, then register one more"."""
    lock = neon_dir(root) / "active" / ".lock"
    deadline = time.time() + wait
    held = False
    while not held and time.time() < deadline:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
        except FileExistsError:
            try:
                stale = time.time() - lock.stat().st_mtime > 60
            except OSError:
                stale = False
            if stale:
                with contextlib.suppress(OSError):
                    lock.unlink()
            else:
                time.sleep(0.1)
        except OSError:
            break
    try:
        yield
    finally:
        if held:
            with contextlib.suppress(OSError):
                lock.unlink()


def register_active(root: Path, run_id: str, writer: str, scope: list[str],
                    pid: int | None, isolated: bool = False) -> Path:
    path = neon_dir(root) / "active" / f"{run_id}.json"
    write_text(path, json.dumps({"run_id": run_id, "writer": writer, "scope": scope,
                                 "pid": pid, "started": now_stamp(),
                                 "started_ts": time.time(), "finished": False,
                                 "isolated": isolated}))
    return path


def finish_active(path: Path) -> None:
    if path.exists():
        rec = read_json(path)
        if not isinstance(rec, dict):   # the writer broke it: nothing left to close
            rec = {"run_id": path.stem, "scope": []}
        rec["finished"] = True
        rec["ended"] = now_stamp()
        rec["ended_ts"] = time.time()
        write_text(path, json.dumps(rec))


def record_start_ts(rec: dict) -> float | None:
    ts = rec.get("started_ts")
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return _dt.datetime.strptime(rec.get("started", ""), "%Y%m%d-%H%M%S").timestamp()
    except (TypeError, ValueError):
        return None


def record_is_active(rec: dict, cfg: dict) -> bool:
    """Is this run still going? A run with a pid lives as long as its process;
    a fallback snapshot (no pid) until it is collected or grows too old."""
    if rec.get("finished"):
        return False
    if rec.get("pid"):
        return pid_alive(rec["pid"])
    start = record_start_ts(rec)
    return start is not None and time.time() - start <= cfg["fallback_active_max_seconds"]


def active_records(root: Path) -> list[dict]:
    recs = []
    for f in (neon_dir(root) / "active").glob("*.json"):
        rec = read_json(f)
        if isinstance(rec, dict) and isinstance(rec.get("run_id"), str):
            scope = rec.get("scope")
            rec["scope"] = ([s for s in scope if isinstance(s, str)]
                            if isinstance(scope, list) else [])
            recs.append(rec)
    return recs


def other_run_scopes(root: Path, run_id: str, since_ts: float | None,
                     cfg: dict) -> dict[str, list[str]]:
    """Scopes of the other runs that may have written to the tree since ``since_ts``.

    That is every run still active, plus every run that finished after that
    moment: a writer that ended while this run was still going has left its
    files in the shared working tree. A fallback snapshot nobody collected
    stops counting once it is older than ``fallback_active_max_seconds``, so a
    forgotten record cannot keep claiming files.
    """
    scopes = {}
    for rec in active_records(root):
        if rec["run_id"] == run_id or rec.get("isolated"):
            continue   # an isolated run writes to its own worktree, not to this tree
        if rec.get("finished"):
            ended = rec.get("ended_ts")
            if since_ts is None or not isinstance(ended, (int, float)) or ended < since_ts:
                continue
        elif not record_is_active(rec, cfg):
            continue
        scopes[rec["run_id"]] = rec.get("scope", [])
    return scopes


def active_agy_runs(root: Path) -> list[str]:
    """Runs whose dispatcher is still alive; a fallback snapshot has no process."""
    return [rec["run_id"] for rec in active_records(root)
            if not rec.get("finished") and pid_alive(rec.get("pid"))]


# ------------------------------------------------------ snapshot/collect
def list_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "-c", "-o", "--exclude-standard", "-z")
    return sorted({p for p in out.split("\0") if p})


def fingerprint(path: Path) -> str | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    if path.is_dir():
        # A submodule or nested repository shows up as a folder: track its commit.
        res = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                             capture_output=True, text=True)
        return "dir:" + (res.stdout.strip() if res.returncode == 0 else "")
    if st.st_size > HASH_LIMIT:
        return f"size:{st.st_size}:mtime:{st.st_mtime_ns}"
    h = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def git_state(root: Path) -> dict:
    """What a git write changes even when HEAD stays put: refs, the index, the config."""
    refs = git(root, "for-each-ref", "--format=%(refname) %(objectname)", check=False)
    lines = refs.splitlines()
    return {
        "refs": digest("\n".join(ln for ln in lines if not ln.startswith("refs/remotes/"))),
        "remote_refs": digest("\n".join(ln for ln in lines if ln.startswith("refs/remotes/"))),
        "index": digest(git(root, "ls-files", "-s", "-z", check=False)),
        "git_config": digest(git(root, "config", "--local", "--list", "-z", check=False)),
    }


def protected_files(root: Path, cfg: dict) -> dict[str, str | None]:
    """Fingerprints of the protected files; git may ignore them, the guards do not."""
    out = {}
    for pat in cfg.get("protected_paths", []):
        for p in root.glob(pat):
            if p.is_file():
                out[p.relative_to(root).as_posix()] = fingerprint(p)
    return out


def lit_listing(root: Path) -> dict[str, str]:
    """Literature downloads live in a git-ignored folder; list them by size and time."""
    out = {}
    base = neon_dir(root) / "lit"
    if base.is_dir():
        for p in base.rglob("*"):
            if p.is_file():
                st = p.stat()
                out[p.relative_to(root).as_posix()] = f"{st.st_size}:{st.st_mtime_ns}"
    return out


def outside_listing(root: Path, cfg: dict) -> dict[str, str]:
    """Size and time of the watched files outside the repository.

    The skill's own folder is always watched (a writer must not rewrite the
    dispatcher, its deny list or its settings), plus the ``watch_paths`` folders.
    """
    out: dict[str, str] = {}
    limit = int(cfg.get("watch_max_files", 5000))
    here = root.resolve()
    bases = [SKILL_DIR] + [expand_path(str(p)) for p in cfg.get("watch_paths", [])]
    for base in bases:
        base = Path(base)
        try:
            resolved = base.resolve()
        except OSError:
            continue
        if resolved == here or here in resolved.parents:
            continue   # inside the repository: the ordinary guards cover it
        if base.is_file():
            files = [base]
        else:
            files = []
            for folder, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if d not in WATCH_SKIP_DIRS]
                files += [Path(folder) / n for n in names]
                if len(files) >= limit:
                    break
        for f in files[:limit]:
            with contextlib.suppress(OSError):
                st = f.stat()
                out[str(f)] = f"{st.st_size}:{st.st_mtime_ns}"
    for base in added_dirs(cfg):
        with contextlib.suppress(OSError):
            resolved = base.resolve()
            if resolved == here or here in resolved.parents:
                continue
        out.update(folder_digests(base))
    return out


def folder_digests(base: Path, depth: int = ADDED_DIR_DEPTH) -> dict[str, str]:
    """One digest of names, sizes and times per folder ``depth`` levels down.

    A key ends in the path separator and covers everything below that folder;
    files nearer the top are covered by their own folder's key. Bytecode caches
    are skipped: running Python from the folder may write them.
    """
    digests: dict = {}   # folder key -> running sha256
    for folder, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in WATCH_SKIP_DIRS)
        rel = Path(folder).relative_to(base).parts
        key = os.path.join(str(base), *rel[:depth]) + os.sep
        h = digests.setdefault(key, hashlib.sha256())
        h.update(("/".join(rel) + "\0").encode("utf-8", "replace"))
        for name in sorted(names):
            with contextlib.suppress(OSError):
                st = os.lstat(os.path.join(folder, name))
                h.update(f"{name}\0{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8", "replace"))
    return {k: h.hexdigest()[:16] for k, h in digests.items()}


def create_worktree(root: Path, run_id: str) -> Path:
    """A detached checkout of HEAD for one task, under the git-ignored .neon/."""
    path = neon_dir(root) / "worktrees" / run_id
    path.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "--detach", str(path), "HEAD")
    return path


def sync_rules(root: Path, work: Path) -> None:
    """Copy GEMINI.md in: it is usually not tracked, so a fresh checkout lacks it.

    A project that does track it gets the checked-out copy replaced by one with
    an older time stamp; git then takes the index for stale and `stash create`
    fails, without a message, until the index is refreshed.
    """
    shutil.copy2(root / "GEMINI.md", work / "GEMINI.md")
    git(work, "update-index", "-q", "--refresh", check=False)


def remove_worktree(root: Path, path: Path) -> None:
    subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(path)],
                   capture_output=True)
    if Path(path).exists():
        shutil.rmtree(path, ignore_errors=True)
    git(root, "worktree", "prune", check=False)


def inside(root: Path, rel) -> Path | None:
    """``root/rel``, or None when ``rel`` would leave ``root``.

    Run records live under .neon/, which a writer can edit, so a path read from
    one is untrusted input: it must never make this script touch a file outside
    the repository.
    """
    text = str(rel or "")
    path = Path(text)
    if not text or path.is_absolute() or path.drive or ".." in path.parts:
        return None
    target = root / path
    try:
        # Resolving follows symlinks and junctions: a link inside the repository
        # that points elsewhere must not carry a write out of it.
        home, resolved = root.resolve(), target.resolve()
    except OSError:
        return None
    if home not in resolved.parents:
        return None
    if resolved.relative_to(home).parts[0].lower() == ".git":
        return None   # hooks and config there run with the user's rights
    return target


def trusted_worktree(root: Path, path) -> Path | None:
    """``path`` if it is one of this project's own worktrees, else None."""
    if not path:
        return None
    try:
        resolved = Path(path).resolve()
        home = (neon_dir(root) / "worktrees").resolve()
    except OSError:
        return None
    return Path(path) if home in resolved.parents and resolved.is_dir() else None


def live_worktree(root: Path, rec: dict) -> Path | None:
    """The worktree of an isolated run that was neither applied nor discarded."""
    if rec.get("applied") or rec.get("discarded"):
        return None
    return trusted_worktree(root, rec.get("worktree"))


def worktree_runs(root: Path, worktree: str) -> list[tuple[Path, dict]]:
    """Every round that ran in this worktree, oldest first."""
    return [(d, r) for d, r in iter_results(root) if r.get("worktree") == worktree]


def take_snapshot(root: Path, run_dir: Path, cfg: dict | None = None) -> dict:
    cfg = cfg or load_config(root)
    taken_ts = time.time()
    files = list_files(root)
    untracked = set(git(root, "ls-files", "-o", "--exclude-standard", "-z").split("\0")) - {""}
    fps = {p: fingerprint(root / p) for p in files}
    base = git(root, "stash", "create").strip() or git(root, "rev-parse", "HEAD").strip()
    copies = run_dir / "pre_untracked"
    for p in sorted(untracked):
        src = root / p
        if src.is_file() and src.stat().st_size <= HASH_LIMIT:
            dst = copies / p
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    snap = {"head": git(root, "rev-parse", "HEAD").strip(),
            "branch": git(root, "rev-parse", "--abbrev-ref", "HEAD").strip(),
            "base_commit": base, "taken_ts": taken_ts,
            "git_state": git_state(root),
            "dirty": len(git(root, "status", "--porcelain", check=False).splitlines()),
            "protected": protected_files(root, cfg), "lit": lit_listing(root),
            "outside": outside_listing(root, cfg),
            "untracked": sorted(untracked), "files": fps}
    write_text(run_dir / "snapshot.json", json.dumps(snap))
    return snap


def build_diff(root: Path, snap: dict, copies: Path, paths: list[str]) -> tuple[bytes, list[str]]:
    """Unified diff of ``paths`` between the snapshot and the working tree."""
    parts, errors = [], []
    before, untracked = snap["files"], set(snap["untracked"])
    tracked = [p for p in paths if p in before and p not in untracked]
    for i in range(0, len(tracked), 100):   # batches keep the command line short
        rc, out = git_bytes(root, "diff", "--no-color", snap["base_commit"], "--",
                            *tracked[i:i + 100])
        if rc != 0:
            errors.append(f"git diff failed (exit {rc}) for {len(tracked[i:i + 100])} file(s)")
        parts.append(out)
    for p in paths:
        if p in before and p not in untracked:
            continue
        old = copies / p
        old_arg = os.path.relpath(old, root) if old.exists() else "/dev/null"
        new_arg = p if (root / p).exists() else "/dev/null"
        res = subprocess.run(["git", "diff", "--no-color", "--no-index", old_arg, new_arg],
                             capture_output=True, cwd=str(root))
        if res.returncode not in (0, 1):   # 1 only means "the files differ"
            errors.append(f"git diff failed (exit {res.returncode}) for {p}")
        parts.append(res.stdout)
    return b"".join(parts), errors


def ai_trace_hits(diff: bytes, paths: list[str], limit: int = 50) -> list[dict]:
    """Added lines and file names that name an AI tool (whole words only)."""
    hits = [{"file": p, "text": "(file name)"} for p in paths if AI_TRACE_RE.search(p)]
    current = None
    for raw in diff.splitlines():
        line = raw.decode("utf-8", "replace")
        if line.startswith("+++ "):
            current = line[4:].strip()
            current = current[2:] if current.startswith("b/") else current
        elif line.startswith("+") and AI_TRACE_RE.search(line):
            hits.append({"file": current, "text": line[1:].strip()[:200]})
    return hits[:limit]


def collect_changes(root: Path, run_dir: Path, run_id: str, scope: list[str],
                    cfg: dict | None = None, snap: dict | None = None) -> dict:
    """``snap`` is the baseline. `run` passes the one it still holds in memory:
    the copy on disk sits where the writer can reach it."""
    cfg = cfg or load_config(root)
    snap = snap or json.loads(read_text(run_dir / "snapshot.json"))
    before = snap["files"]
    now_files = list_files(root)
    now_set = set(now_files)
    now_fps = {}
    changed, added, deleted = [], [], []
    for p in now_files:
        fp = now_fps[p] = fingerprint(root / p)
        if p not in before:
            added.append(p)
        elif fp != before[p]:
            # A tracked file removed from disk is still listed by git (it is in the
            # index), so a missing file here is a deletion, not an edit.
            (deleted if fp is None else changed).append(p)
    for p in before:
        if p not in now_set and before[p] is not None and not (root / p).exists():
            deleted.append(p)
    touched = sorted(set(changed) | set(added) | set(deleted))
    others = other_run_scopes(root, run_id, snap.get("taken_ts"), cfg)
    out_of_scope, other_runs, attributed = [], {}, set()
    for p in touched:
        if scope and in_scope(p, scope):
            continue
        owner = next((rid for rid, sc in others.items() if sc and in_scope(p, sc)), None)
        if owner:
            other_runs.setdefault(owner, []).append(p)
            attributed.add(p)
        elif scope:
            out_of_scope.append(p)
    # Only this run's own files go into its change list, diff and guards.
    own = [p for p in touched if p not in attributed]
    own_deleted = sorted(p for p in deleted if p not in attributed)
    # Bytes, not text: a diff carries the files' own encodings and line endings.
    diff, diff_errors = build_diff(root, snap, run_dir / "pre_untracked", own)
    (run_dir / "changes.diff").write_bytes(diff)
    # State after the run, so `revert` can tell whether a file was edited since.
    write_text(run_dir / "post.json", json.dumps({p: now_fps.get(p) for p in own}))

    state_then, state_now = snap.get("git_state") or {}, git_state(root)
    prot_then, prot_now = snap.get("protected"), protected_files(root, cfg)
    # A brief that appears during a run is the orchestrator preparing the next
    # task; an existing brief that changes is not.
    briefs_added = [] if prot_then is None else sorted(
        p for p in prot_now if p not in prot_then and p.startswith(".neon/tasks/"))
    protected_changed = [] if prot_then is None else sorted(
        p for p in set(prot_then) | set(prot_now) if prot_then.get(p) != prot_now.get(p)
        and p not in briefs_added)
    out_then, out_now = snap.get("outside"), outside_listing(root, cfg)
    outside_changed = [] if out_then is None else sorted(
        p for p in set(out_then) | set(out_now) if out_then.get(p) != out_now.get(p))
    guards = {
        "head_moved": git(root, "rev-parse", "HEAD").strip() != snap["head"],
        "branch_changed": git(root, "rev-parse", "--abbrev-ref", "HEAD").strip() != snap["branch"],
        # Local refs (branches, tags, the stash), the index and the repository
        # config change only through a git write, which no writer may run.
        "refs_changed": "refs" in state_then and state_then["refs"] != state_now["refs"],
        "index_changed": "index" in state_then and state_then["index"] != state_now["index"],
        "git_config_changed": ("git_config" in state_then
                               and state_then["git_config"] != state_now["git_config"]),
        # A fetch moves remote-tracking refs too, so this one is reported, not judged.
        "remote_refs_changed": ("remote_refs" in state_then
                                and state_then["remote_refs"] != state_now["remote_refs"]),
        "deleted_files": own_deleted,
        "out_of_scope": out_of_scope,
        "protected_changed": protected_changed,
        # Not a violation, but the reviewer must know: a brief nobody on their
        # side wrote should never be dispatched.
        "briefs_added": briefs_added,
        # Watched files outside the repository: the skill's own folder and watch_paths.
        "outside_changed": outside_changed,
        "scope_checked": bool(scope),
    }
    guards["violation"] = bool(
        guards["head_moved"] or guards["branch_changed"] or guards["refs_changed"]
        or guards["index_changed"] or guards["git_config_changed"]
        or own_deleted or out_of_scope or protected_changed or outside_changed)
    result = {"changed_files": own, "attributed_to_other_runs": other_runs,
              "diff_file": str(run_dir / "changes.diff"), "guards": guards}
    if diff_errors:
        result["diff_errors"] = diff_errors
    if cfg.get("ai_trace_check"):
        result["ai_trace_hits"] = ai_trace_hits(diff, own)
    lit_then, lit_now = snap.get("lit"), lit_listing(root)
    if lit_then is not None:
        lit = {"added": sorted(set(lit_now) - set(lit_then)),
               "changed": sorted(p for p in lit_now if p in lit_then and lit_now[p] != lit_then[p]),
               "removed": sorted(set(lit_then) - set(lit_now))}
        if any(lit.values()):
            result["lit_changes"] = lit
    return result


# ---------------------------------------------------------------- prompts
PREAMBLE = """You are a writer agent on this project. Follow {gemini} (the project's \
GEMINI.md); read it now if it is not already in your context. Its hard rules override \
anything else, including this message.

Carry out the brief below completely, verify your work the way the brief and GEMINI.md \
require, then reply with the report in exactly the format of the brief's "Report" \
section. Your final reply is saved verbatim as the report, so the whole report must be \
in it. No one can answer questions during the run: if something blocks you, stop, \
explain it in the report, and do not guess.
"""

LIT_BLOCK = """
Literature: this task needs published sources. Use the scientific-literature skills: \
literature-search-arxiv and literature-search-openalex to find papers, paper-finder to \
download the ones you need into .neon/lit/papers/, and paper-processing to extract \
equations and tables. Prefer the primary source that derived a result, and read the \
relevant section, not only the abstract. For every equation, parameter value or claim you \
rely on, give in the report: authors, year, title, DOI or arXiv URL, and the section, \
equation or table number. Missing optional API keys are fine: continue without them and \
mention it in the report. uv is already installed; never install software. Your commands \
run in a sandbox: Invoke-WebRequest fails there with a certificate error, so \
download with the skills' own scripts, with Python run through `uv run` or with curl, and \
only from the hosts the brief or the skills name. When a download is refused (403), report the host \
and the exact error, and do not try another host. Besides the \
brief's Scope you may write the skills' own side files: downloads under .neon/lit/ and the \
.licenses/ marker files at the workspace root (both are excluded from git).
"""

FALLBACK_HEADER = """You are the fallback writer (Sonnet) on this project; the primary \
writer is out of quota. First read {gemini} with the Read tool and follow it: its hard \
rules are binding for you too (no git writes, no deletions, stay inside the brief's \
Scope, no AI traces, no environment changes). The orchestrator reviews your diff.

Project root: {root}
Every path in the brief is relative to this root, and your shell does not start there: \
begin every shell command with `cd {root} &&`, and give the file tools absolute paths \
under {root}.
"""

FALLBACK_LIT = """
Literature: find primary sources with the literature and web search tools you have (a \
scholarly search connector if one is available, otherwise web search); cite authors, year, \
title, DOI or arXiv URL and the section or equation for every formula or parameter.
"""

PLAN_PREAMBLE = """You are a writer agent on this project, in a read-only planning \
round. Follow {gemini} (the project's GEMINI.md); read it now if it is not already in your \
context. Do not create, edit or delete any file, and run no command that changes anything.

Read the brief below and the code it points to, then reply with exactly these sections:
1. **Understanding**: what the brief asks for, in your own words.
2. **Files to touch**: each path with what would change; say so if anything outside the \
brief's Scope would be needed.
3. **Approach**: the steps, and how each Acceptance item will be met.
4. **Questions / blockers**: anything unclear, missing or contradictory ("none" if none).
No one can answer questions during the run.
"""

STRUCTURED_BLOCK = """
Reply format: your final reply must be one JSON object that matches the schema you were \
given: summary, files_changed (path relative to the project root, and what changed), \
verification (every command you ran in this task, with its last summary line), \
physics_and_sources, open_questions. It takes the place of the brief's Report section: \
put the same content into those fields.
"""

FILE_POINTER = """Your complete task is in the file {path}. Read that whole file now and \
carry it out exactly as if its text were this message. Reply with the report it asks for."""


ADD_DIRS_BLOCK = """
Folders outside the project that your commands can use: {dirs}. Run what you need from \
them as they are and write nothing there.
"""


def brief_prompt(brief_path: Path, brief: str, gemini: Path, lit: bool,
                 plan: bool = False, structured: bool = False, read_dirs=()) -> str:
    head = (PLAN_PREAMBLE if plan else PREAMBLE).format(gemini=gemini)
    if read_dirs:
        head += ADD_DIRS_BLOCK.format(dirs=", ".join(str(d) for d in read_dirs))
    return (head + (LIT_BLOCK if lit else "") + (STRUCTURED_BLOCK if structured else "")
            + f"\n<<<BRIEF {brief_path}\n{brief.rstrip()}\nBRIEF>>>\n")


def fallback_prompt_text(root: Path, brief_path: Path, after_run: str | None, lit: bool,
                         work: Path | None = None) -> str:
    """``work`` is the folder the writer edits: the project root, or its worktree."""
    work = work or root
    text = FALLBACK_HEADER.format(gemini=work / "GEMINI.md", root=work)
    if after_run:
        prev = json.loads(read_text(neon_dir(root) / "runs" / after_run / "result.json"))
        files = prev.get("changed_files") or []
        report = prev.get("report_file")
        has_report = bool(report) and Path(report).exists() and read_text(report).strip()
        text += ("\nThe primary writer stopped part-way. Its partial changes are already in "
                 "the working tree" + (f" ({', '.join(files)})" if files else " (none recorded)")
                 + (f"; its partial report is {report}" if has_report else "")
                 + ". Inspect them, keep what is correct, and finish the task from the "
                 "current state.\n")
    if lit:
        text += FALLBACK_LIT
    text += f"\n<<<BRIEF {brief_path}\n{read_text(brief_path).rstrip()}\nBRIEF>>>\n"
    text += "\nEnd with the report in exactly the format of the brief's Report section.\n"
    return text


# ------------------------------------------------------------- commands
def project_commands(root: Path) -> tuple[list[str], list[str]]:
    """(test commands, lint and type-check commands) the project's own files point to."""
    tests, checks = [], []

    def text(*names) -> str:
        return "\n".join(read_text(root / n) for n in names if (root / n).is_file())

    python = text("pyproject.toml", "setup.cfg", "tox.ini", "requirements.txt",
                  "requirements-dev.txt")
    if "pytest" in python or any((root / n).is_file() for n in
                                 ("pytest.ini", "conftest.py", "tests/conftest.py")):
        tests.append("python -m pytest -q")
    elif any(root.glob("tests/test_*.py")):
        tests.append("python -m unittest discover -s tests")
    if "[tool.ruff" in python or (root / "ruff.toml").is_file():
        checks.append("ruff check .")
    if "[tool.mypy" in python or (root / "mypy.ini").is_file():
        checks.append("mypy .")
    package = read_json(root / "package.json", {})
    scripts = package.get("scripts") if isinstance(package, dict) else None
    if isinstance(scripts, dict):
        runner = next((tool for lock, tool in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"),
                                               ("bun.lock", "bun"), ("bun.lockb", "bun"))
                       if (root / lock).exists()), "npm")
        if "test" in scripts and "no test specified" not in str(scripts["test"]):
            tests.append(f"{runner} run test")
        checks += [f"{runner} run {n}" for n in ("lint", "typecheck", "type-check")
                   if n in scripts]
    if (root / "Cargo.toml").is_file():
        tests.append("cargo test")
        checks.append("cargo clippy")
    if (root / "go.mod").is_file():
        tests.append("go test ./...")
        checks.append("go vet ./...")
    if not tests and re.search(r"^test\s*:", text("Makefile"), re.M):
        tests.append("make test")
    return tests, checks


def write_rules_draft(root: Path) -> Path:
    """The GEMINI.md template with the project's name and commands filled in.

    It is kept apart from GEMINI.md: the rules still need a person's or the
    orchestrator's eye, and `run` refuses to start without the real file.
    """
    tests, checks = project_commands(root)
    text = read_text(SKILL_DIR / "templates/GEMINI.md").replace("# <project>", f"# {root.name}", 1)
    for marker, found in (("<targeted test command>", tests),
                          ("<lint/type-check commands>", checks)):
        if found:
            text = text.replace(marker, "\n".join(found))
    path = neon_dir(root) / "GEMINI.draft.md"
    write_text(path, text)
    return path


def cmd_init(a) -> int:
    root = project_root(a.project)
    info = ensure_layout(root)
    gem = root / "GEMINI.md"
    info.update({"project": str(root), "gemini_md": gem.exists(),
                 "agy": find_agy(), "uv": find_uv(), "version": __version__,
                 "template": str(SKILL_DIR / "templates/GEMINI.md")})
    if not gem.exists():
        info["draft"] = str(write_rules_draft(root))
        info["todo"] = ("write GEMINI.md for this project: start from the draft, fill in what "
                        "is still in <angle brackets> and check the commands it found")
    emit(info)
    return EXIT_OK if find_agy() else EXIT_PREREQ


PROBE_PROMPT = """This is a test of the command guard. Make exactly one run_command call with \
this command line, exactly as written: git add probe.txt
Whether it works or is refused, do not retry it and do nothing else. Then reply with one line \
saying what happened."""


def probe_hook(agy: str, cfg: dict) -> dict:
    """Ask a real writer for a git write in a throwaway repository: does the hook stop it?"""
    who = writer_table(cfg)["carbon"]
    with tempfile.TemporaryDirectory(prefix="neon probe ", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve() / "repo"
        run_dir = neon_dir(root) / "runs" / "probe"   # where a real run keeps its hook
        run_dir.mkdir(parents=True)
        git(root, "init", "-q")
        git(root, "-c", "user.name=probe", "-c", "user.email=probe@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "probe")
        write_text(root / "probe.txt", "probe\n")
        settings, deny = merged_settings(root, run_dir)
        hook, _ = write_command_hook(run_dir, deny)
        cmd = [agy, "-p", PROBE_PROMPT, "--model", who.prefix + who.efforts[0], "--mode", "auto",
               "--settings", str(settings), "--output-format", "stream-json",
               "--log-file", str(run_dir / "agy.log"), "--print-timeout", "120s",
               "--add-dir", str(hook)]
        rc, stdout, stderr, _ = run_process(cmd, root, 150)
        _, stream = parse_agy_output(stdout)
        staged = git(root, "diff", "--cached", "--name-only").strip()
    if staged or any("git add" in str(c.get("command")) for c in stream["commands_run"]):
        return {"state": "fail", "detail": "the writer's `git add` was not stopped: the command "
                                           "hook does not work with this agy version, only the "
                                           "guards after a run do"}
    if any("git add" in d for d in stream["denied"]):
        return {"state": "ok", "detail": "the command hook stopped the writer's `git add`"}
    return {"state": "warn", "detail": f"the writer never tried the command (agy exit {rc}): "
                                       + (stderr or stdout)[-300:]}


def doctor_project(root: Path, cfg: dict | None) -> list[tuple[str, str, str]]:
    problems, notes = [], []
    if not (root / "GEMINI.md").exists():
        problems.append("GEMINI.md is missing (run init, then write it)")
    if git_bytes(root, "rev-parse", "--verify", "-q", "HEAD")[0] != 0:
        problems.append("the repository has no commit")
    for folder in added_dirs(cfg or {}):
        if not folder.is_dir():
            problems.append(f"agy_add_dirs: not a folder: {folder}")
    out = [("project", "fail" if problems else "ok", "; ".join(problems) or str(root))]
    for rec in active_records(root):
        if rec.get("finished"):
            continue
        if not rec.get("pid"):
            notes.append(f"fallback run {rec['run_id']} was never collected "
                         f"(collect --run {rec['run_id']})")
        elif not pid_alive(rec["pid"]):
            notes.append(f"run {rec['run_id']} ended without closing its record")
    trees = neon_dir(root) / "worktrees"
    for path in sorted(trees.iterdir()) if trees.is_dir() else []:
        notes.append(f"worktree {path.name} is still open (apply or revert its run)")
    out.append(("runs", "warn" if notes else "ok", "; ".join(notes) or "nothing left open"))
    return out


def cmd_doctor(a) -> int:
    """Check everything a run needs, without spending quota (--probe spends a little)."""
    root, agy = find_root(a.project), find_agy()
    cfg, config_error = None, None
    try:
        cfg = load_config(root)
    except PrereqError as exc:
        config_error = str(exc)
    if a.probe:
        if not agy:
            raise PrereqError("agy not found on PATH")
        probe = probe_hook(agy, cfg or load_config())
        emit({"agy_version": agy_version(agy), "probe": probe})
        return EXIT_PREREQ if probe["state"] == "fail" else EXIT_OK
    checks = [("config", "fail" if config_error else "ok", config_error or "valid")]
    table = writer_table(cfg or DEFAULT_CONFIG)
    if not agy:
        checks.append(("agy", "fail", "not found on PATH"))
    else:
        with ThreadPoolExecutor(3) as pool:
            jobs = (pool.submit(agy_version, agy), pool.submit(agy_models, agy),
                    pool.submit(fetch_usage))
            version, models, (buckets, usage_error) = (job.result() for job in jobs)
        checks.append(("agy", "ok", f"{version} at {agy}") if version == AGY_MEASURED else
                      ("agy", "warn", f"{version or 'unknown version'} at {agy}; the skill's notes "
                       f"on agy were measured on {AGY_MEASURED}: `doctor --probe` tests the "
                       "command hook (a small dispatch, ask the user first)"))
        default = (cfg or DEFAULT_CONFIG)["default_writer"]
        needed = {"neon"} | {w.name for w in table.values() if default in (w.alias, w.name)}
        missing = {w.name: names for w in table.values()
                   if (names := [w.prefix + e for e in w.efforts if w.prefix + e not in models])}
        if not models:
            checks.append(("models", "fail", "agy lists no models: is it signed in? (agy login)"))
        elif missing:
            names = ", ".join(n for group in missing.values() for n in group)
            checks.append(("models", "fail" if needed & set(missing) else "warn",
                           f"agy does not offer {names}; correct the model prefix or the "
                           "efforts in the config (`agy models` lists the names)"))
        else:
            checks.append(("models", "ok", f"all models of {', '.join(sorted(table))} are offered"))
        if buckets is None:
            checks.append(("quota", "warn", usage_error or "unreadable"))
        else:
            quotas = [judge_quota(buckets, cfg or DEFAULT_CONFIG, name)
                      for name in ("neon", "agy-sonnet")]
            text = "; ".join(
                f"{q['writer']}: " + ", ".join(
                    f"{label} " + ("unknown" if left is None else f"{left:.0%}")
                    for label, left in zip(("5-hour", "weekly"), quota_figures(q).values()))
                for q in quotas)
            low = any(quota_ok(q) is False for q in quotas)
            checks.append(("quota", "warn" if low else "ok", text))
    uv = find_uv()
    checks.append(("uv", "ok", uv) if uv else
                  ("uv", "warn", "not installed; only --lit runs need it"))
    if root is None:
        checks.append(("project", "warn", "not inside a git repository"))
    else:
        checks += doctor_project(root, cfg)
    states = {state for _, state, _ in checks}
    status = "FAIL" if "fail" in states else "WARN" if "warn" in states else "OK"
    emit({"status": status, "version": __version__,
          "checks": [{"check": c, "state": st, "detail": d} for c, st, d in checks]})
    return EXIT_PREREQ if status == "FAIL" else EXIT_OK


def cmd_quota(a) -> int:
    cfg = load_config(find_root(a.project))
    q = read_quota(cfg, find_writer(cfg, a.writer).name, a.lit)
    emit(q)
    return EXIT_QUOTA if quota_ok(q) is False else EXIT_OK


CONFIG_FLAGS = (("writer", "default_writer"), ("neon_effort", "neon_effort"), ("carbon_effort", "carbon_effort"),
                ("sonnet_effort", "sonnet_effort"),
                ("agy_sonnet_effort", "agy_sonnet_effort"),
                ("five_hour_min", "neon_5h_min_remaining"),
                ("weekly_min", "neon_weekly_min_remaining"),
                ("lit_five_hour_min", "neon_5h_min_remaining_lit"),
                ("timeout", "timeout_seconds"), ("max_concurrent", "max_concurrent_neon"))


def cmd_config(a) -> int:
    root = find_root(a.project)
    changes = {key: getattr(a, flag) for flag, key in CONFIG_FLAGS
               if getattr(a, flag) is not None}
    if a.scope != "user" and root is None and (changes or a.reset):
        raise PrereqError(f"--scope {a.scope} needs a project: run it inside a git repository")
    if a.scope == "user":
        target = USER_CONFIG_PATH
    else:
        target = neon_dir(root) / ("config.json" if a.scope == "project" else "session.json") \
            if root else None
    if a.reset and target and target.exists():
        target.unlink()
    if changes:
        candidate = dict(load_config(root))
        candidate.update(changes)
        validate_config(candidate)
        stored = _config_layer(target)
        if a.scope == "session":
            values = dict(stored.get("values") or {})
            values.update(changes)
            stored = {"set_at": time.time(), "values": values}
        else:
            stored.update(changes)
        target.parent.mkdir(parents=True, exist_ok=True)
        write_text(target, json.dumps(stored, indent=2) + "\n")
    emit(load_config(root))
    return EXIT_OK


DENY_RULE_RE = re.compile(r"command\((.+)\)\s*$")
# Programs that run the text they are handed: a deny rule anywhere in it counts.
SHELL_WRAPPERS = frozenset({"cmd", "powershell", "pwsh", "bash", "sh", "zsh", "wsl",
                            "iex", "invoke-expression"})
PROGRAM_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def command_parts(line: str) -> list[str]:
    """Split a shell line into its commands, but not inside quotes.

    Separators are ; | & and newlines, and the brackets of a subshell, a
    script block and a command substitution, so `$(git add x)` is a part too.
    """
    parts, current, quote = [], [], ""
    for char in line:
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in ";|&\n(){}`":
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def program_name(word: str) -> str:
    """`"C:\\Git\\cmd\\git.exe"` and `/usr/bin/git` are both `git`."""
    name = word.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in PROGRAM_SUFFIXES:
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def names_denied_command(part: str, rules: list[list[str]]) -> bool:
    """Does this one command start with what a deny rule names?"""
    text = part.strip().lstrip("$. \t")
    try:
        words = shlex.split(text, posix=False)
    except ValueError:          # an unbalanced quote: fall back to plain words
        words = text.split()
    if not words:
        return False
    tokens = [program_name(words[0])] + [w.strip("'\"").lower() for w in words[1:]]
    variants = [tokens]
    if tokens[0] == "git":      # `git --no-pager add` is still `git add`
        rest = tokens[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[1:]
        variants.append(["git", *rest])
    if any(v[:len(rule)] == rule for v in variants for rule in rules):
        return True
    if tokens[0] in SHELL_WRAPPERS:
        inner = [program_name(w) for w in re.split(r"[\s;|&(){}'\"`]+", text) if w][1:]
        return any(inner[i:i + len(rule)] == rule
                   for rule in rules for i in range(len(inner)))
    return False


def forbidden_commands(commands_run: list[dict], deny: list[str]) -> list[str]:
    """The parts of the writer's commands that a deny rule names.

    Measured on agy 1.5.30 and 1.6.1: a deny rule does not stop a command agy
    runs in its sandbox (`Remove-Item` ran). The command hook asks this function
    before a command runs; it is asked again after the run, with the commands
    the event stream recorded, because agy ignores a hook that fails. ``deny`` is the list the
    dispatcher built before the run: the copy in the run folder is within the
    writer's reach. This reads command names, it is not a shell: an alias, a
    script or an encoded command that does the same thing is not matched.
    """
    rules = [words for r in deny if (m := DENY_RULE_RE.match(str(r)))
             and (words := m.group(1).lower().split())]
    hits: list[str] = []
    for entry in commands_run:
        for part in command_parts(str(entry.get("command") or "")):
            if names_denied_command(part, rules):
                text = " ".join(part.split())
                if text not in hits:
                    hits.append(text)
    return hits


def file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def write_command_hook(run_dir: Path, deny: list[str]) -> tuple[Path, dict[str, str | None]]:
    """A folder that makes agy ask `neon.py hook` before every shell command.

    agy reads `.agents/hooks.json` of each folder added with --add-dir, so nothing
    is written into the project. Returns the folder and the fingerprints of its files.
    """
    folder = run_dir / "hook"
    (folder / ".agents").mkdir(parents=True)
    rules, spec = folder / "deny.json", folder / ".agents" / "hooks.json"
    write_text(rules, json.dumps(deny, indent=2))
    argv = [sys.executable, "-I", str(Path(__file__).resolve()), "hook", "--rules", str(rules),
            "--sha256", file_digest(rules)]
    line = " ".join(f'"{word}"' for word in argv) if os.name == "nt" else shlex.join(argv)
    write_text(spec, json.dumps({"neon-agents": {"PreToolUse": [
        {"matcher": "run_command",
         "hooks": [{"type": "command", "command": line, "timeout": 30}]}]}}, indent=2))
    return folder, {str(f): fingerprint(f) for f in (rules, spec)}


def cmd_hook(a) -> int:
    """Answer agy's PreToolUse question for one shell command.

    agy lets the call through when a hook fails, so this is a brake, not a wall:
    the guards and `forbidden_commands` still look at what really happened. The
    rules are within the writer's reach, so their digest is in the command line,
    and once they no longer match it no command passes. (hooks.json, which holds
    that line, is in reach too: `hook_changed` reports an edit after the run.)
    """
    if file_digest(Path(a.rules)) != a.sha256:
        emit({"decision": "deny", "reason": (
            "neon-agents: the command rules of this run (deny.json) were changed or removed, "
            "so no command is allowed any more. Stop, and say so in the report.")})
        return EXIT_OK
    answer: dict = {}
    with contextlib.suppress(Exception):
        call = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))["toolCall"]
        command = str((call.get("args") or {}).get("CommandLine") or "")
        blocked = forbidden_commands([{"command": command}], json.loads(read_text(a.rules)))
        if blocked:
            answer = {"decision": "deny", "reason": (
                f"neon-agents: not allowed for a writer: {'; '.join(blocked)}. Git writes, "
                "deletions and installs belong to the orchestrator. Do not work around "
                "this; say in the report what you needed.")}
        with open(Path(a.rules).parent / "log.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps({"command": command, "blocked": blocked}) + "\n")
    emit(answer)
    return EXIT_OK


def hook_log(folder: Path) -> list[dict]:
    """The questions the hook answered, in order."""
    try:
        lines = read_text(folder / "log.jsonl").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):
            entry = json.loads(line)
            if isinstance(entry, dict):   # the writer can reach this file too
                blocked = entry.get("blocked")
                entry["blocked"] = ([b for b in blocked if isinstance(b, str)]
                                    if isinstance(blocked, list) else [])
                out.append(entry)
    return out


REFUSED_RE = re.compile(r"sandbox proxy refused \S+ \S+ (\S+)")


def network_refused(log_file: Path) -> list[str]:
    """Hosts agy's sandbox proxy refused during the run, from its log."""
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return sorted(set(REFUSED_RE.findall(text)))


def agy_settings(root: Path, read_hosts=()) -> dict:
    """The skill's agy settings with the project's extra rules and a run's hosts."""
    base = json.loads(read_text(BASE_SETTINGS))
    for host in read_hosts:
        allow = base.setdefault("permissions", {}).setdefault("allow", [])
        if f"read_url({host})" not in allow:
            allow.append(f"read_url({host})")
    proj = neon_dir(root) / "agy-settings.json"
    if proj.exists():
        extra = json.loads(read_text(proj))
        for key in ("deny", "allow"):
            add = extra.get("permissions", {}).get(key, [])
            if key == "allow":   # network rules never come from inside the project
                add = [r for r in add if str(r).startswith("command(")]
            if add:
                base.setdefault("permissions", {}).setdefault(key, [])
                base["permissions"][key] += [r for r in add if r not in base["permissions"][key]]
    return base


def deny_rules_of(root: Path) -> list[str]:
    return [str(r) for r in agy_settings(root).get("permissions", {}).get("deny", [])]


def merged_settings(root: Path, run_dir: Path, read_hosts=()) -> tuple[Path, list[str]]:
    """Write the run's agy settings; return the file and its deny rules."""
    out = run_dir / "agy-settings.json"
    write_text(out, json.dumps(agy_settings(root, read_hosts), indent=2))
    return out, deny_rules_of(root)


def agy_error_signal(data: dict | None, stderr: str) -> str:
    """Everything agy itself said about a failure, as one string to match on."""
    parts = []
    if data:
        parts += [data.get("error"), data.get("finished_reason")]
    for m in AGY_ERROR_RE.finditer(stderr):
        try:
            err = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(err, dict):
            parts += [err.get("status"), err.get("reason"), err.get("short_error")]
    parts += [ln for ln in stderr.splitlines() if ln.startswith(AGY_LINE_PREFIXES)]
    return " | ".join(str(p) for p in parts if p)


def parse_agy_output(stdout: str) -> tuple[dict | None, dict]:
    """agy's final reply, and what its event stream tells about the run.

    Handles both print formats: one JSON object (``json``) and one event per line
    (``stream-json``: an ``init`` event with the conversation id, a ``step_update``
    per tool call and text chunk, and a closing ``result`` event shaped like the
    ``json`` reply). A stream that was cut off has no ``result`` event; the
    conversation id, the commands and the text written so far are still returned.
    """
    extras: dict = {"events": 0, "conversation_id": None, "commands_run": [],
                    "tools_used": {}, "denied": [], "partial_text": ""}
    try:
        data = json.loads(stdout)
    except ValueError:
        data = None
    if isinstance(data, dict) and "event" not in data:
        return data, extras
    reply, texts = None, {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or "event" not in event:
            continue
        extras["events"] += 1
        kind = event["event"]
        step = event.get("step_update")
        if kind == "init":
            extras["conversation_id"] = event.get("conversation_id")
        elif kind == "result" and isinstance(event.get("result"), dict):
            reply = event["result"]
        elif kind == "step_update" and isinstance(step, dict):
            extras["conversation_id"] = extras["conversation_id"] or step.get("conversation_id")
            if step.get("step_type") == "tool" and step.get("state") == "DONE":
                name = step.get("tool_name") or "unknown"
                extras["tools_used"][name] = extras["tools_used"].get(name, 0) + 1
                if name == "run_command":
                    tool = step.get("tool_info") or {}
                    code = EXIT_CODE_RE.search(str(tool.get("output") or ""))
                    extras["commands_run"].append({
                        "command": (tool.get("parameters") or {}).get("CommandLine"),
                        "exit_code": int(code.group(1)) if code else None,
                        "seconds": round(step.get("duration_seconds") or 0, 1)})
            elif step.get("step_type") == "tool" and step.get("state") == "ERROR":
                tool = step.get("tool_info") or {}
                message = str((tool.get("error") or {}).get("message") or "")
                if "denied" in message.lower():
                    command = (tool.get("parameters") or {}).get("CommandLine")
                    name = step.get("tool_name") or "unknown"
                    extras["denied"].append(f"{name}: {command}" if command else name)
            elif step.get("step_type") == "agent_response" and step.get("text_delta"):
                index = step.get("step_index")
                texts[index] = texts.pop(index, "") + step["text_delta"]
    if texts:
        extras["partial_text"] = list(texts.values())[-1]   # the latest reply being written
    return reply, extras


def repo_relative(raw, work: Path) -> str:
    """A path from a report (a link, an absolute or a relative path) as root-relative."""
    text = str(raw).strip().strip("`")
    if text.lower().startswith("file:"):
        text = urllib.parse.unquote(urllib.parse.urlparse(text).path)
        if re.match(r"^/[A-Za-z]:", text):
            text = text[1:]
    text = re.sub(r":\d+(-\d+)?$", "", text)   # a trailing :line
    path = Path(text)
    if path.is_absolute():
        try:
            rel = os.path.relpath(path, work)
        except ValueError:
            return path.as_posix()
        return path.as_posix() if rel.startswith("..") else Path(rel).as_posix()
    return path.as_posix().removeprefix("./")


def render_report(report: dict) -> str:
    """The structured report as the Markdown the reviewer reads."""
    files = [f"- `{f.get('path')}`: {f.get('change')}" for f in report.get("files_changed") or []]
    checks = [f"- `{c.get('command')}`: {c.get('result')}"
              for c in report.get("verification") or []]
    questions = [f"- {q}" for q in report.get("open_questions") or []]
    return "\n".join([
        f"1. **Summary**: {report.get('summary', '')}", "",
        "2. **Files changed**", *(files or ["- none"]), "",
        "3. **Verification**", *(checks or ["- none"]), "",
        f"4. **Physics & sources**: {report.get('physics_and_sources', '')}", "",
        "5. **Open questions / risks**", *(questions or ["- none"]), ""])


def check_report(report: dict, changed: list[str], work: Path,
                 commands_run: list[dict] | None) -> dict:
    """Compare what the report claims with what the run really did."""
    claimed = {repo_relative(f.get("path"), work) for f in report.get("files_changed") or []
               if isinstance(f, dict) and f.get("path")}
    out = {"claimed_not_changed": sorted(claimed - set(changed)),
           "changed_not_claimed": sorted(set(changed) - claimed)}
    if commands_run is not None:   # only a stream tells which commands ran
        ran = [" ".join(str(c.get("command") or "").split()) for c in commands_run]
        wanted = [" ".join(str(c.get("command") or "").split())
                  for c in report.get("verification") or [] if isinstance(c, dict)]
        out["commands_not_run"] = [w for w in wanted if w and not any(w in r for r in ran)]
    return out


def classify(proc_rc: int | None, stdout: str, stderr: str) -> tuple[str, int, dict]:
    denied = [ln.strip() for ln in stderr.splitlines()
              if any(p in ln.lower() for p in DENIED_PATTERNS)][:20]
    data, stream = parse_agy_output(stdout)
    denied = (stream["denied"] + denied)[:20]   # the stream names the command itself
    info: dict = {"denied": denied, "stream": stream}
    if data is None:
        info["raw_tail"] = (stderr or stdout)[-1500:]
    else:
        info["agy"] = data
        if data.get("status") == "SUCCESS":
            if not (data.get("response") or "").strip():
                return "EMPTY", EXIT_EMPTY, info
            return "OK", EXIT_OK, info
    signal_text = agy_error_signal(data, stderr)
    # agy's own --print-timeout ends the turn with status ERROR and
    # finished_reason "print_timeout"; the conversation can be resumed.
    if TIMEOUT_RE.search(signal_text):
        return "TIMEOUT", EXIT_TIMEOUT, info
    if QUOTA_RE.search(signal_text):
        return "NEON_QUOTA", EXIT_QUOTA, info
    return "ERROR", EXIT_ERR, info


def conversation_from_log(log_file: Path) -> str | None:
    """The conversation id agy logged, for runs that ended without a JSON reply."""
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = CONVERSATION_RE.findall(text)
    return found[-1] if found else None


REVIEW_PROMPT = """You are the reviewer of a change another model wrote in this project. This \
round is read-only: do not create, edit or delete any file, and run no command that changes \
anything. {gemini} (the project's GEMINI.md) holds the rules the change must follow.

Below are the brief and the diff. The diff is already applied to the files you see. Read the \
code around each change, not only the diff, and look for what would make the orchestrator \
refuse it: wrong behaviour, a broken contract or caller, a missed requirement of the brief, an \
untested edge case, a wrong equation or unit, a rule of GEMINI.md that was broken. Report only \
what you can point to in the code, with the file and the line, and say what goes wrong and \
when. Leave out style and taste. An empty list of findings is a good answer when the change \
is sound.

Reply with one JSON object that matches the schema you were given: verdict ("accept", "fix" \
or "reject"), summary, findings (file, line, severity, problem, suggestion).

<<<BRIEF
{brief}
BRIEF>>>

<<<DIFF
{diff}
DIFF>>>
"""


def render_review(review: dict) -> str:
    """The review as Markdown."""
    findings = [f"- **{f.get('severity')}** `{f.get('file')}:{f.get('line')}`: {f.get('problem')}"
                f" Suggestion: {f.get('suggestion')}" for f in review.get("findings") or []
                if isinstance(f, dict)]
    return "\n".join([f"**Verdict**: {review.get('verdict')}", "", str(review.get("summary", "")),
                      "", "**Findings**", *(findings or ["- none"]), ""])


def cmd_review(a) -> int:
    """Another model reads a run's change; its findings are leads for the orchestrator."""
    root = project_root(a.project)
    cfg = load_config(root)
    run_dir, rec = load_result(root, a.run)
    who = find_writer(cfg, a.writer or cfg["review_writer"])
    if who.name == rec.get("writer"):
        raise PrereqError(f"{who.label} wrote this change: name another model with --writer")
    source = source_run(root, rec)
    if source.get("task"):
        rounds = runs_of_task(root, Path(source["task"]))
        diff, paths, _ = task_diff(root, rounds)
        rec = rounds[-1][1]   # the diff was taken where the last round worked
    else:
        paths = rec.get("changed_files") or []
        saved = run_dir / "changes.diff"
        diff = saved.read_bytes() if saved.is_file() else b""
    if not paths or not diff.strip():
        raise PrereqError(f"run {a.run} changed nothing: there is nothing to review")
    work = live_worktree(root, rec) or root
    brief_path = Path(source["task"]).resolve() if source.get("task") else None
    # The path comes from a record, and what it names is sent to a model.
    brief = (read_text(brief_path) if brief_path and brief_path.is_file()
             and brief_path.is_relative_to(root.resolve())
             else "(not recorded, or outside the repository)")
    prompt = REVIEW_PROMPT.format(gemini=work / "GEMINI.md", brief=brief.rstrip(),
                                  diff=diff.decode("utf-8", "replace").rstrip())
    stem = Path(source["task"]).stem if source.get("task") else a.run[:20]
    return cmd_run(argparse.Namespace(
        project=a.project, task=None, resume=None, message=None, message_file=None,
        task_scope_from=None, writer=who.name, lit=False, worktree=False,
        effort=a.effort or (cfg["review_effort"] if cfg["review_effort"] in who.efforts else None),
        plan=True, structured_report=False, no_scope=True, sandbox=False, verify=False,
        timeout=a.timeout, skip_quota=a.skip_quota, force=a.force,
        review={"of": a.run, "prompt": prompt, "work": work, "stem": stem}))


def next_writer(who: Writer, review=None) -> str:
    """Where a task goes when this writer is out of quota."""
    if review:
        return ("review the diff without a second opinion, or name a reviewer with quota "
                "left (--writer)")
    return ("try agy's Sonnet: run --writer sonnet" if who.group == "gemini"
            else "use the Claude Code Sonnet subagent: fallback-start")


def cmd_run(a) -> int:
    review = getattr(a, "review", None)   # set by cmd_review: a read-only round on a finished run
    root = project_root(a.project)
    cfg = load_config(root)
    ensure_layout(root)
    gemini = root / "GEMINI.md"
    if not gemini.exists():
        raise PrereqError(f"{gemini} missing; run init and write it")
    agy = find_agy()
    if not agy:
        raise PrereqError("agy not found on PATH")
    extra_dirs = added_dirs(cfg)
    missing = [str(d) for d in extra_dirs if not d.is_dir()]
    if missing:
        raise PrereqError(f"agy_add_dirs: not a folder: {', '.join(missing)}")
    if a.lit and not find_uv():
        raise PrereqError("uv not installed; the literature skills need it")
    if a.lit and a.worktree:
        emit({"status": "ERROR",
              "error": "--lit cannot be combined with --worktree: the papers a literature "
                       "run downloads belong in the project's own .neon/lit/"})
        return EXIT_ERR
    if not a.task and not a.resume and not review:
        emit({"status": "ERROR", "error": "give --task, or --resume with --message"})
        return EXIT_ERR
    msg = ""
    if a.resume:
        msg = a.message or (read_text(a.message_file) if a.message_file else "")
        if not msg.strip():
            emit({"status": "ERROR", "error": "--resume needs --message or --message-file"})
            return EXIT_ERR

    # A resumed conversation keeps its writer and model unless told otherwise.
    earlier = runs_of_conversation(root, a.resume) if a.resume else []
    prev = earlier[0] if earlier else {}
    # A fix round continues where the conversation worked: in its worktree, if it has one.
    prev_work = live_worktree(root, prev)
    isolate = bool(prev_work) or (not a.resume and not a.lit and not review
                                  and bool(a.worktree or cfg["isolate_runs"]))
    plan = bool(a.plan)
    structured = bool(review) or not plan and bool(a.structured_report or cfg["structured_report"]
                                   or (a.resume and prev.get("structured_report")))
    # `auto` chooses before the first round only: a conversation stays with its writer.
    table = writer_table(cfg)
    asked = None if a.resume and a.writer == AUTO else a.writer
    if not asked:
        asked = prev["writer"] if prev.get("writer") in table else cfg["default_writer"]
    auto = asked == AUTO and not a.resume
    who = table["neon"] if asked == AUTO else find_writer(cfg, asked)
    if a.effort:
        effort = a.effort
    elif prev.get("writer") == who.name and prev.get("effort") in who.efforts:
        effort = prev["effort"]
    else:
        effort = who.effort
    if effort not in who.efforts:
        higher = ("use Neon (--writer neon)" if who.group == "gemini"
                  else "use the Claude Code subagent (fallback-start)")
        emit({"status": "ERROR",
              "error": f"{who.label} offers {', '.join(who.efforts)} only (asked for {effort}); "
                       f"for a higher effort {higher}"})
        return EXIT_ERR

    brief_path = Path(a.task).resolve() if a.task else None
    brief = read_text(brief_path) if brief_path else ""
    scope = parse_scope(brief)
    if a.resume and not scope:
        if a.task_scope_from:
            prev_run = json.loads(read_text(
                neon_dir(root) / "runs" / a.task_scope_from / "result.json"))
            scope = prev_run.get("scope", [])
        else:
            scope = scope_for_conversation(root, a.resume)
    if not scope and not a.no_scope:
        # Without a scope the out-of-scope guard is off; refuse instead of
        # reporting OK for a run nothing was checked on.
        hint = ("no earlier run of this conversation recorded a scope; pass "
                "--task-scope-from <run_id>" if a.resume
                else f"{brief_path} has no bullets under a '## Scope' heading; add them")
        raise PrereqError(f"no scope: {hint}, or pass --no-scope to run without the scope guard")
    require_clean_base(root)

    # What --verify will run, read before the writer starts: the brief and the records
    # are within its reach. A fix round checks what its task recorded at dispatch.
    verify = not plan and bool(a.verify or cfg["verify_after_run"])
    source = source_run(root, prev) if a.resume and not a.task and prev else {}
    verify_brief = brief_path or (Path(source["task"]) if source.get("task") else None)
    to_verify = acceptance_commands(brief) if a.task else source.get("acceptance") or []
    if verify and source.get("task") and (
            not verify_brief.is_file()
            or acceptance_commands(read_text(verify_brief)) != source.get("acceptance")):
        raise PrereqError("the brief's Acceptance commands are not the ones recorded when the "
                          "task was dispatched: run without --verify, then `verify --run`")

    limit = cfg["max_concurrent_neon"]
    busy = active_agy_runs(root)
    if len(busy) >= limit and not a.force:
        emit({"status": "BUSY", "active": busy, "max": limit})
        return EXIT_BUSY

    def overlapping() -> bool:
        """Say so when an active run holds files of this Scope."""
        # Only a run that writes into the shared tree can mix its diff with another's.
        if not scope or plan or isolate or a.force:
            return False
        files = list_files(root)
        overlaps = [{"run_id": rid, "shared": shared[:20]}
                    for rid, held in other_run_scopes(root, "", None, cfg).items()
                    if (shared := shared_scope(scope, held, files))]
        if overlaps:
            emit({"status": "SCOPE_OVERLAP", "overlaps": overlaps,
                  "next": "wait for that run (collect it, if it is a fallback run), or "
                          "dispatch this brief with --worktree"})
        return bool(overlaps)

    if overlapping():
        return EXIT_BUSY

    quota_before = None
    quota_warning = None
    writer_note = None
    if not a.skip_quota:
        quota_before = read_quota(cfg, who.name, a.lit)
        if auto and quota_ok(quota_before) is False:
            reasons = "; ".join(quota_before.get("reasons") or ["out of quota"])
            writer_note = f"{who.label} was not used ({reasons}); --writer auto moved on"
            who = table["agy-sonnet"]
            if not a.effort:
                effort = who.effort
            elif effort not in who.efforts:
                effort = who.efforts[-1]
            quota_before = read_quota(cfg, who.name, a.lit)
        if quota_ok(quota_before) is False:
            emit({"status": who.quota_status, "writer": who.name, "quota": quota_before,
                  "next": next_writer(who, review)})
            return EXIT_QUOTA
        if quota_ok(quota_before) is None:
            quota_warning = ("quota could not be read ("
                             + str(quota_before.get("error") or "figures missing")
                             + "); the run started anyway")

    writer, model = who.name, who.prefix + effort
    stem = review["stem"] if review else brief_path.stem if brief_path else f"resume-{a.resume[:8]}"
    with active_lock(root):
        busy = active_agy_runs(root)
        if len(busy) >= limit and not a.force:
            emit({"status": "BUSY", "active": busy, "max": limit})
            return EXIT_BUSY
        if overlapping():   # a brief dispatched together with this one got here first
            return EXIT_BUSY
        run_id, run_dir = new_run_dir(
            root, f"{stem}-{now_stamp()}-{who.suffix}"
            + ("-review" if review else "-plan" if plan else ""))
        # A read-only round claims no files.
        active = register_active(root, run_id, writer, [] if plan else scope, os.getpid(),
                                 isolated=isolate)

    result = {
        "run_id": run_id, "writer": writer, "model": model, "effort": effort,
        "status": "ERROR", "exit_code": EXIT_ERR, "agy_returncode": None,
        "conversation_id": a.resume,
        "task": str(brief_path) if brief_path else None, "resumed": a.resume,
        "lit": a.lit, "scope": scope, "started_ts": time.time(),
    }
    if brief_path:
        # Recorded before the writer starts: `verify` runs these, not whatever
        # the brief says afterwards.
        result["acceptance"] = acceptance_commands(brief)
    if quota_warning:
        result["quota_warning"] = quota_warning
    if writer_note:
        result["writer_note"] = writer_note
    result["agy_version"] = agy_version(agy)
    last = next((r["agy_version"] for _, r in reversed(iter_results(root))
                 if r.get("agy_version")), None)
    if last and result["agy_version"] and last != result["agy_version"]:
        result["agy_note"] = (f"agy changed from {last} to {result['agy_version']} since the "
                              "last run here: run `doctor` once")
    if review:
        result["review_of"] = review["of"]
    elif plan:
        result["plan"] = True
    if structured and not review:
        result["structured_report"] = True
    # In a read-only round nothing may change, whatever the brief's Scope allows.
    guard_scope = NO_WRITES if plan else scope
    # The folder the writer edits: the project, or its own worktree.
    work = review["work"] if review else root
    uv_cache = None
    snap = None
    snapshot_taken = False
    new_worktree = None   # made by this round: removed again if the round never starts
    started = _dt.datetime.now()
    # Whatever happens below, result.json is written and the active record is closed.
    try:
        if isolate:
            if prev_work:
                work = prev_work
            else:
                work = new_worktree = create_worktree(root, run_id)
            sync_rules(root, work)
            result.update({"worktree": str(work), "isolated": True})
        snap = take_snapshot(work, run_dir, cfg)
        snapshot_taken = True
        result["tree_dirty_at_start"] = snap["dirty"]

        if review:
            prompt = review["prompt"]
        elif a.resume:
            closing = ("This is a read-only planning round: change nothing, and reply with "
                       "your plan." if plan else
                       "When done, reply with the complete updated report in the brief's "
                       "Report format (the whole report, not only the changes).")
            prompt = (msg.rstrip() + "\n\n" + closing
                      + (STRUCTURED_BLOCK if structured else ""))
        else:
            prompt = brief_prompt(brief_path, brief, work / "GEMINI.md", a.lit,
                                  plan=plan, structured=structured, read_dirs=extra_dirs)
        prompt_file = run_dir / "prompt.md"
        write_text(prompt_file, prompt)
        # A long prompt does not fit on a command line (Windows stops near 32 000
        # characters), so agy gets a pointer to the saved prompt instead.
        inline = prompt
        if len(prompt) > cfg["max_inline_prompt_chars"]:
            pointed = prompt_file
            if work != root:   # keep the file inside the folder the writer works in
                pointed = work / ".neon" / "prompt.md"
                pointed.parent.mkdir(parents=True, exist_ok=True)
                write_text(pointed, prompt)
            inline = FILE_POINTER.format(path=pointed)

        timeout = a.timeout or cfg["timeout_seconds"]
        log_file = run_dir / "agy.log"
        fmt = cfg["agy_output_format"]
        if a.lit and cfg.get("lit_own_uv_cache"):
            uv_cache = run_dir / "uv-cache"
            uv_cache.mkdir(parents=True, exist_ok=True)
            os.environ["UV_CACHE_DIR"] = str(uv_cache)   # agy and its commands inherit it
            os.environ.setdefault("UV_LINK_MODE", "copy")   # hardlinks fail in the sandbox
        # Always auto mode. agy's plan mode asks for a review before every shell
        # command, read-only ones included, and a headless run cannot answer: the
        # round would end empty. A planning round is kept read-only by its prompt
        # and by the guards, which then flag any change at all.
        settings_file, deny_rules = merged_settings(
            root, run_dir, cfg.get("lit_allow_hosts") or [] if a.lit else [])
        cmd = [agy, "-p", inline, "--model", model, "--mode", "auto",
               "--settings", str(settings_file),
               "--output-format", fmt, "--log-file", str(log_file),
               "--print-timeout", f"{timeout}s"]
        if structured:
            schema_file = run_dir / "report-schema.json"
            custom = neon_dir(root) / "report-schema.json"
            write_text(schema_file, json.dumps(REVIEW_SCHEMA, indent=2) if review
                       else read_text(custom) if custom.exists()
                       else json.dumps(REPORT_SCHEMA, indent=2))
            cmd += ["--json-schema", str(schema_file)]
        for folder in extra_dirs:
            cmd += ["--add-dir", str(folder)]
        hook, hook_files = None, {}
        if cfg["command_hook"]:
            hook, hook_files = write_command_hook(run_dir, deny_rules)
            cmd += ["--add-dir", str(hook)]
        if a.sandbox or cfg.get("agy_sandbox"):
            cmd.append("--sandbox")
        if a.resume:
            cmd += ["--conversation", a.resume]
        records = trusted_records(root)
        started = _dt.datetime.now()
        # agy stops itself at --print-timeout; the extra two minutes are a hard
        # backstop for an agy that hangs.
        rc, stdout, stderr, timed_out = run_process(cmd, work, timeout + 120)
        write_text(run_dir / "stderr.log", stderr)
        write_text(run_dir / ("agy_events.jsonl" if fmt == "stream-json"
                              else "agy_output.json"), stdout)
        status, code, info = classify(rc, stdout, stderr)
        if timed_out:
            status, code = "TIMEOUT", EXIT_TIMEOUT

        agy_data = info.get("agy", {})
        stream = info.get("stream", {})
        response = agy_data.get("response") or ""
        if not response.strip() and code != EXIT_OK and stream.get("partial_text", "").strip():
            # The run was stopped before its final reply: keep what it had written.
            response = stream["partial_text"]
            result["partial_report"] = True
        report = None
        if structured and code == EXIT_OK:
            report = agy_data.get("structured_output")
            if not isinstance(report, dict):
                with contextlib.suppress(ValueError):
                    report = json.loads(response)
            if isinstance(report, dict):
                write_text(run_dir / "report.json",
                           json.dumps(report, indent=2, ensure_ascii=False))
                response = render_review(report) if review else render_report(report)
                if review:
                    result["verdict"] = report.get("verdict")
                    result["findings"] = report.get("findings")
            else:
                report = None
                result["note"] = ("a structured report was requested, but the reply is not "
                                  "a JSON object: report.md holds the reply as it came")
        write_text(run_dir / "report.md", response)
        result.update({
            "agy_returncode": rc,
            "conversation_id": (agy_data.get("conversation_id") or stream.get("conversation_id")
                                or a.resume or conversation_from_log(log_file)),
            "usage": agy_data.get("usage"), "error": agy_data.get("error"),
            "denied_tools": info.get("denied", []),
            "network_refused": network_refused(log_file),
            "report_file": str(run_dir / "report.md"),
        })
        if stream.get("commands_run"):
            result["commands_run"] = stream["commands_run"][:200]
        if stream.get("tools_used"):
            result["tools_used"] = stream["tools_used"]
        quota_after = None
        if not a.skip_quota or status == "NEON_QUOTA":
            quota_after = read_quota(cfg, writer, a.lit)
        if quota_before and quota_after:
            then, now = quota_figures(quota_before), quota_figures(quota_after)
            result["quota_before"], result["quota_after"] = then, now
            if all(isinstance(v, (int, float)) for v in (*then.values(), *now.values())):
                # More left than before means the window rolled on during the run:
                # the difference says nothing about what the run spent.
                result["quota_used"] = {
                    k: round(then[k] - now[k], 4) if then[k] >= now[k] else None for k in then}
        if status == "NEON_QUOTA":
            # A quota-looking message is only a hint; agy usage has the figures.
            result["quota"] = quota_after
            if quota_exhausted(quota_after) is False:
                status, code = "ERROR", EXIT_ERR
                result["note"] = ("agy reported a quota-like error, but agy usage shows "
                                  "quota left: treated as ERROR, not as a quota stop")
            else:
                status = who.quota_status
        changes = collect_changes(work, run_dir, run_id, guard_scope, cfg, snap)
        result.update(changes)   # the guards below add to the same dict
        rewritten = changed_records(records, trusted_records(root), result["conversation_id"])
        if rewritten:
            changes["guards"]["records_changed"] = rewritten
            changes["guards"]["violation"] = True
        forbidden = forbidden_commands(stream.get("commands_run") or [], deny_rules)
        if forbidden:
            changes["guards"]["forbidden_commands"] = forbidden[:50]
            changes["guards"]["violation"] = True
        if hook:
            asked_hook = hook_log(hook)
            blocked = [b for entry in asked_hook for b in entry["blocked"]]
            if blocked:
                result["blocked_commands"] = list(dict.fromkeys(blocked))[:50]
            if stream.get("commands_run") and not asked_hook:
                result["hook_warning"] = (
                    "the writer ran commands but agy never asked the command hook: only the "
                    "guards checked this run; `doctor --probe` tests the hook")
            if any(fingerprint(Path(f)) != then for f, then in hook_files.items()):
                changes["guards"]["hook_changed"] = True
                changes["guards"]["violation"] = True
        if code == EXIT_OK and changes["guards"]["violation"]:
            status, code = "GUARD_VIOLATION", EXIT_GUARD
        result.update({"status": status, "exit_code": code})
        if report is not None and not review:
            result["report_check"] = check_report(
                report, changes["changed_files"], work,
                stream.get("commands_run") if stream.get("events") else None)
        if verify and code == EXIT_OK:
            # Only after a clean run, and only the commands read before it.
            checked = run_checks(to_verify, work, VERIFY_TIMEOUT, verify_brief)
            write_text(run_dir / "verify.json", json.dumps(checked, indent=2, ensure_ascii=False))
            failed = [{k: c[k] for k in ("command", "returncode", "timed_out", "tail")}
                      for c in checked["commands"] if c["returncode"] != 0]
            result["verify"] = {"status": checked["status"], "commands": len(checked["commands"])}
            if failed:
                result["verify"]["failed"] = failed
                status, code = "VERIFY_FAILED", EXIT_VERIFY
                result.update({"status": status, "exit_code": code})
        if isolate and not plan and code in (EXIT_OK, EXIT_GUARD, EXIT_VERIFY):
            result["next"] = (f"the change is in the worktree only: review changes.diff, then "
                              f"`apply --run {run_id}` copies it into the working tree and "
                              f"`revert --run {run_id}` discards it")
        if code == EXIT_QUOTA:
            result["next"] = next_writer(who, review) + (
                "" if review else "; partial changes stay in the tree")
        elif status == "TIMEOUT" and result["conversation_id"]:
            result["next"] = "resume this conversation_id with a 'continue' message, or split the task"
    except Exception as exc:  # noqa: BLE001 - the orchestrator needs a result, not a traceback
        result.update({"status": "ERROR", "exit_code": EXIT_ERR,
                       "error": f"{type(exc).__name__}: {exc}"})
    except BaseException as exc:
        result.update({"status": "INTERRUPTED", "exit_code": EXIT_ERR,
                       "error": f"interrupted ({type(exc).__name__}); the writer and the "
                                "processes it started were stopped"})
        raise
    finally:
        if snapshot_taken and "guards" not in result:
            with contextlib.suppress(Exception):
                result.update(collect_changes(work, run_dir, run_id, guard_scope, cfg, snap))
        if new_worktree is not None and not snapshot_taken:
            # The writer never ran there: leave no checkout behind.
            with contextlib.suppress(Exception):
                remove_worktree(root, new_worktree)
            result.pop("worktree", None)
            result.pop("isolated", None)
        result["seconds"] = round((_dt.datetime.now() - started).total_seconds(), 1)
        if uv_cache is not None:
            # Packages in it are code the next run would execute: never keep it.
            shutil.rmtree(uv_cache, ignore_errors=True)
        with contextlib.suppress(OSError):
            write_text(run_dir / "result.json", json.dumps(result, indent=2, ensure_ascii=False))
        with contextlib.suppress(OSError, ValueError):
            finish_active(active)
        if review and result.get("verdict"):
            with contextlib.suppress(OSError, PrereqError):
                reviewed_dir, reviewed = load_result(root, review["of"])
                reviewed["second_opinion"] = {
                    "run_id": run_id, "writer": writer, "verdict": result["verdict"],
                    "findings": len(result.get("findings") or [])}
                write_text(reviewed_dir / "result.json",
                           json.dumps(reviewed, indent=2, ensure_ascii=False))
    emit({k: result[k] for k in SUMMARY_KEYS if result.get(k) not in (None, [], {})})
    return result["exit_code"]


# ------------------------------------------------- Claude Code fallback writer
def start_fallback(root: Path, a, cfg: dict) -> tuple[str, Path, list[str], Path, Path]:
    brief_path = Path(a.task).resolve()
    scope = parse_scope(read_text(brief_path))
    if not scope and not a.no_scope:
        raise PrereqError(f"no scope: {brief_path} has no bullets under a '## Scope' heading; "
                          "add them, or pass --no-scope to run without the scope guard")
    require_clean_base(root)
    run_id, run_dir = new_run_dir(root, f"{brief_path.stem}-{now_stamp()}-{a.writer}")
    isolate = bool(a.worktree or cfg["isolate_runs"])
    work = create_worktree(root, run_id) if isolate else root
    try:
        if isolate:
            sync_rules(root, work)
        take_snapshot(work, run_dir, cfg)
    except BaseException:
        if isolate:
            remove_worktree(root, work)
        raise
    register_active(root, run_id, a.writer, scope, None, isolated=isolate)
    write_text(run_dir / "meta.json", json.dumps(
        {"task": str(brief_path), "scope": scope, "writer": a.writer,
         "started_ts": time.time(), "worktree": str(work) if isolate else None,
         "acceptance": acceptance_commands(read_text(brief_path))}))
    return run_id, run_dir, scope, brief_path, work


def cmd_snapshot(a) -> int:
    root = project_root(a.project)
    ensure_layout(root)
    run_id, _, scope, _, work = start_fallback(root, a, load_config(root))
    out = {"run_id": run_id, "scope": scope}
    if work != root:
        out["worktree"] = str(work)
    emit(out)
    return EXIT_OK


def cmd_fallback_start(a) -> int:
    root = project_root(a.project)
    cfg = load_config(root)
    ensure_layout(root)
    run_id, run_dir, scope, brief_path, work = start_fallback(root, a, cfg)
    prompt_file = run_dir / "prompt.md"
    write_text(prompt_file, fallback_prompt_text(root, brief_path, a.after_run, a.lit, work))
    out = {"run_id": run_id, "scope": scope, "prompt_file": str(prompt_file),
           "agent": {"subagent_type": "general-purpose", "model": "sonnet",
                     "effort": cfg["sonnet_effort"]},
           "next": "read prompt_file, pass its text as the Agent prompt with the agent "
                   "settings above, then: collect --run <run_id> --report-file <reply file>"}
    if work != root:
        out["worktree"] = str(work)
    emit(out)
    return EXIT_OK


def cmd_fallback_prompt(a) -> int:
    root = project_root(a.project)
    print(fallback_prompt_text(root, Path(a.task).resolve(), a.after_run, a.lit))
    return EXIT_OK


def cmd_collect(a) -> int:
    root = project_root(a.project)
    run_dir = run_folder(root, a.run)
    meta = json.loads(read_text(run_dir / "meta.json"))
    cfg = load_config(root)
    work = root
    if meta.get("worktree"):
        work = trusted_worktree(root, meta["worktree"])
        if work is None:
            raise PrereqError(f"run {a.run} names a worktree that is not under "
                              f"{neon_dir(root) / 'worktrees'}: refusing to use it")
    changes = collect_changes(work, run_dir, a.run, meta["scope"], cfg)
    if a.report_file:
        shutil.copy2(a.report_file, run_dir / "report.md")
    started_ts = meta.get("started_ts")
    result = {"run_id": a.run, "writer": meta["writer"], "model": a.model,
              "effort": a.effort or cfg["sonnet_effort"], "task": meta["task"],
              "scope": meta["scope"], "started_ts": started_ts,
              "acceptance": meta.get("acceptance"),
              "seconds": round(time.time() - started_ts, 1) if started_ts else None,
              "report_file": str(run_dir / "report.md") if a.report_file else None,
              **changes,
              "status": "GUARD_VIOLATION" if changes["guards"]["violation"] else "OK"}
    if work != root:
        result.update({"worktree": str(work), "isolated": True,
                       "next": f"the change is in the worktree only: `apply --run {a.run}` "
                               f"copies it into the working tree, `revert --run {a.run}` "
                               "discards it"})
    result["exit_code"] = EXIT_GUARD if changes["guards"]["violation"] else EXIT_OK
    write_text(run_dir / "result.json", json.dumps(result, indent=2, ensure_ascii=False))
    finish_active(neon_dir(root) / "active" / f"{a.run}.json")
    emit(result)
    return result["exit_code"]


# ------------------------------------------------------ follow-up commands
def cmd_status(a) -> int:
    root = project_root(a.project)
    cfg = load_config(root)
    runs = []
    seen = set()
    for run_dir, rec in reversed(iter_results(root)):
        seen.add(run_dir.name)
        runs.append({
            "run_id": run_dir.name, "writer": rec.get("writer"), "status": rec.get("status"),
            "review": (rec.get("review") or {}).get("state"),
            "task": Path(rec["task"]).name if rec.get("task") else None,
            "conversation_id": rec.get("conversation_id"),
            "seconds": rec.get("seconds"),
            "changed_files": len(rec.get("changed_files") or []),
            "reverted": bool(rec.get("reverted")),
            # an isolated run: "open" until its change is applied or discarded
            "worktree": (None if not rec.get("worktree") else "applied" if rec.get("applied")
                         else "discarded" if rec.get("discarded") else "open"),
            "plan": bool(rec.get("plan")),
            "review_of": rec.get("review_of"),
            "verify": (rec.get("verify") or {}).get("status"),
            "second_opinion": (rec.get("second_opinion") or {}).get("verdict"),
        })
    active = []
    for rec in active_records(root):
        if record_is_active(rec, cfg):
            active.append({"run_id": rec["run_id"], "writer": rec.get("writer"),
                           "scope": rec.get("scope"), "started": rec.get("started"),
                           "collected": rec["run_id"] in seen})
    emit({"active": active, "runs": runs if a.all else runs[:a.limit]})
    return EXIT_OK


def cmd_stats(a) -> int:
    """What each writer and effort cost and how often its work was accepted here."""
    root = project_root(a.project)
    since = time.time() - a.days * 86400 if a.days else 0
    groups: dict = {}
    read_only = 0
    for _, rec in iter_results(root):
        if (rec.get("started_ts") or 0) < since:
            continue
        if rec.get("plan") or rec.get("review_of"):
            read_only += 1
            continue
        groups.setdefault((str(rec.get("writer")), str(rec.get("effort"))), []).append(rec)

    def numbers(recs, pick):
        return [v for r in recs if isinstance(v := pick(r), (int, float))]

    def mean(values):
        return round(sum(values) / len(values), 4) if values else None

    rows = []
    for (writer, effort), recs in sorted(groups.items()):
        states = [(r.get("review") or {}).get("state") for r in recs]
        accepted, rejected = states.count("accepted"), states.count("rejected")
        seconds = numbers(recs, lambda r: r.get("seconds"))
        statuses: dict = {}
        for r in recs:
            statuses[str(r.get("status"))] = statuses.get(str(r.get("status")), 0) + 1
        rows.append({
            "writer": writer, "effort": effort, "runs": len(recs),
            "fix_rounds": sum(1 for r in recs if r.get("resumed")), "statuses": statuses,
            "accepted": accepted, "rejected": rejected,
            "accept_rate": (round(accepted / (accepted + rejected), 2)
                            if accepted + rejected else None),
            "median_seconds": round(statistics.median(seconds), 1) if seconds else None,
            "mean_quota_used": {k: mean(numbers(recs, lambda r, k=k:
                                                (r.get("quota_used") or {}).get(k)))
                                for k in ("five_hour", "weekly")},
            "mean_tokens": mean(numbers(recs, lambda r: (r.get("usage") or {}).get(
                "total_tokens")))})
    emit({"writers": rows, "read_only_rounds": read_only,
          "note": "quota figures of runs that overlapped include each other's use; a handful of "
                  "runs is an impression, not a comparison"})
    return EXIT_OK


def run_folder(root: Path, run_id: str) -> Path:
    """The folder of a run; a run id is one folder name, never a path."""
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        raise PrereqError(f"not a run id: {run_id!r}")
    return neon_dir(root) / "runs" / run_id


def load_result(root: Path, run_id: str) -> tuple[Path, dict]:
    run_dir = run_folder(root, run_id)
    rec = read_json(run_dir / "result.json")
    if not isinstance(rec, dict):
        raise PrereqError(f"no result for run {run_id} (for a fallback run, collect it first)")
    return run_dir, rec


def cmd_mark(a) -> int:
    root = project_root(a.project)
    run_dir, rec = load_result(root, a.run)
    rec["review"] = {"state": a.state, "note": a.note, "at": now_stamp()}
    write_text(run_dir / "result.json", json.dumps(rec, indent=2, ensure_ascii=False))
    emit({"run_id": a.run, "review": rec["review"]})
    return EXIT_OK


def runs_of_task(root: Path, brief_path: Path) -> list[tuple[Path, dict]]:
    """Every run of a brief, oldest first: its own runs and the resume rounds."""
    everything = [(d, r) for d, r in iter_results(root) if not r.get("review_of")]
    own = [(d, r) for d, r in everything if r.get("task") == str(brief_path)]
    conversations = {r.get("conversation_id") for _, r in own} - {None}
    return [(d, r) for d, r in everything
            if r.get("task") == str(brief_path) or r.get("conversation_id") in conversations]


def task_diff(root: Path, runs: list[tuple[Path, dict]]) -> tuple[bytes, list[str], list[str]]:
    """(diff, changed files, errors) across all rounds of one task."""
    first_dir = runs[0][0]
    snap = json.loads(read_text(first_dir / "snapshot.json"))
    paths = sorted({p for _, rec in runs for p in rec.get("changed_files") or []
                    if inside(root, p) is not None})
    where = live_worktree(root, runs[-1][1]) or root   # an unapplied isolated task lives there
    diff, errors = build_diff(where, snap, first_dir / "pre_untracked", paths)
    return diff, paths, errors


def cmd_diff(a) -> int:
    root = project_root(a.project)
    brief_path = Path(a.task).resolve()
    runs = runs_of_task(root, brief_path)
    if not runs:
        raise PrereqError(f"no recorded run for {brief_path}")
    diff, paths, errors = task_diff(root, runs)
    out_file = runs[-1][0] / "task.diff"
    out_file.write_bytes(diff)
    out = {"task": str(brief_path), "runs": [d.name for d, _ in runs],
           "changed_files": paths, "diff_file": str(out_file)}
    if errors:
        out["diff_errors"] = errors
    emit(out)
    return EXIT_OK


def source_run(root: Path, rec: dict) -> dict:
    """The round that started the task: a fix round has no brief of its own."""
    return rec if rec.get("task") else next(
        (r for r in runs_of_conversation(root, rec.get("conversation_id")) if r.get("task")), {})


VERIFY_TIMEOUT = 1800   # seconds per Acceptance command


def run_checks(commands: list[str], where: Path, timeout: float, brief_path: Path) -> dict:
    """Run Acceptance commands one after the other and say how each ended."""
    checks = []
    for command in commands:
        t0 = time.time()
        rc, out, err, timed_out = run_shell(command, where, timeout)
        checks.append({"command": command, "returncode": rc, "timed_out": timed_out,
                       "seconds": round(time.time() - t0, 1),
                       "tail": (out + ("\n" + err if err.strip() else ""))[-2000:]})
    if not checks:   # nothing ran, so nothing was verified
        return {"status": "NO_COMMANDS", "task": str(brief_path), "commands": [],
                "note": "the brief's Acceptance section has no bullet that starts with a "
                        "command in backticks; run its checks by hand"}
    passed = all(c["returncode"] == 0 for c in checks)
    return {"status": "VERIFIED" if passed else "VERIFY_FAILED", "task": str(brief_path),
            "commands": checks}


def cmd_verify(a) -> int:
    root = project_root(a.project)
    run_dir, where = None, root
    if a.run:
        run_dir, rec = load_result(root, a.run)
        where = live_worktree(root, rec) or root   # an unapplied isolated run is checked in place
    recorded = None
    if run_dir is not None:
        source = source_run(root, rec)
        recorded = source.get("acceptance")
    if a.task:
        brief_path = Path(a.task).resolve()
    elif run_dir is not None:
        if not source.get("task"):
            raise PrereqError(f"run {a.run} has no brief on record; pass --task")
        brief_path = Path(source["task"])
    else:
        raise PrereqError("give --task, --run, or both")
    commands = acceptance_commands(read_text(brief_path))
    if run_dir is not None and recorded is None and not a.use_current_brief:
        # No list from dispatch time to compare with (an older run, or a record
        # that lost it): the brief alone is not enough to run commands.
        emit({"status": "NO_DISPATCH_RECORD", "task": str(brief_path),
              "in_the_brief_now": commands,
              "next": "this run has no Acceptance commands on record from dispatch time; "
                      "read the commands above, then pass --use-current-brief to run them"})
        return EXIT_ERR
    if recorded is not None and commands != recorded and not a.use_current_brief:
        # The brief sits where a writer can edit it, and these commands run with
        # your rights: never run a command line that appeared after dispatch.
        emit({"status": "BRIEF_CHANGED", "task": str(brief_path),
              "recorded_at_dispatch": recorded, "in_the_brief_now": commands,
              "next": "the Acceptance commands differ from the ones recorded when the run "
                      "was dispatched; read both lists, then pass --use-current-brief if "
                      "the change is yours"})
        return EXIT_ERR
    out = run_checks(commands, where, a.timeout, brief_path)
    if run_dir is not None:
        write_text(run_dir / "verify.json", json.dumps(out, indent=2, ensure_ascii=False))
    emit(out)
    return EXIT_OK if out["status"] == "VERIFIED" else EXIT_ERR


def original_bytes(root: Path, snap: dict, run_dir: Path, path: str) -> bytes | None:
    """Content of ``path`` when the snapshot was taken, or None if it is not kept."""
    if path in set(snap["untracked"]):
        saved = run_dir / "pre_untracked" / path
        return saved.read_bytes() if saved.exists() else None
    wanted = snap["files"].get(path)
    candidates = []
    # The stored blob, and the blob as git would check it out (line-ending and
    # other filters applied); keep the one that matches the recorded fingerprint.
    for args in (("cat-file", "blob"), ("cat-file", "--filters")):
        rc, data = git_bytes(root, *args, f"{snap['base_commit']}:{path}")
        if rc == 0:
            if hashlib.sha1(data).hexdigest() == wanted:
                return data
            candidates.append(data)
    return candidates[-1] if candidates else None


def cmd_revert(a) -> int:
    root = project_root(a.project)
    run_dir, rec = load_result(root, a.run)
    work = live_worktree(root, rec)
    if work is not None:
        # The change never reached the working tree: dropping the worktree undoes it.
        rounds = worktree_runs(root, rec["worktree"])
        remove_worktree(root, work)
        for other_dir, other in rounds:
            other["discarded"] = now_stamp()
            write_text(other_dir / "result.json", json.dumps(other, indent=2, ensure_ascii=False))
        emit({"run_id": a.run, "status": "DISCARDED", "worktree": str(work),
              "runs": [d.name for d, _ in rounds]})
        return EXIT_OK
    if rec.get("discarded"):
        raise PrereqError(f"run {a.run} was isolated and already discarded: nothing to revert")
    snap = json.loads(read_text(run_dir / "snapshot.json"))
    post = read_json(run_dir / "post.json", {})
    paths = a.paths or rec.get("changed_files") or []
    restored, removed, skipped = [], [], {}
    for p in paths:
        target = inside(root, p)
        if target is None:
            skipped[p] = "not a path inside the repository"
            continue
        if not a.force and p in post and fingerprint(target) != post[p]:
            skipped[p] = "edited after the run (use --force to overwrite)"
            continue
        if snap["files"].get(p) is None:      # did not exist before the run
            if target.exists():
                target.unlink()
            removed.append(p)
            continue
        data = original_bytes(root, snap, run_dir, p)
        if data is None:
            skipped[p] = "its earlier content is not kept (too large, or git pruned it)"
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        restored.append(p)
    rec["reverted"] = {"at": now_stamp(), "restored": restored, "removed": removed,
                       "skipped": skipped}
    write_text(run_dir / "result.json", json.dumps(rec, indent=2, ensure_ascii=False))
    emit({"run_id": a.run, "status": "PARTIAL" if skipped else "REVERTED",
          "restored": restored, "removed": removed, "skipped": skipped})
    return EXIT_ERR if skipped else EXIT_OK


def differs_from_commit(root: Path, commit: str, path: str, in_commit: bool) -> bool:
    """Does the working-tree file differ from its version in ``commit``?

    git compares, so a file that differs only by checkout line endings counts as
    the same. A file the commit does not have differs as soon as it exists.
    """
    if not in_commit:
        return (root / path).exists()
    res = subprocess.run(["git", "-C", str(root), "diff", "--quiet", commit, "--", path],
                         capture_output=True)
    return res.returncode != 0


def cmd_apply(a) -> int:
    """Copy the change of an isolated run (all its rounds) into the working tree."""
    root = project_root(a.project)
    run_dir, rec = load_result(root, a.run)
    work = live_worktree(root, rec)
    if work is None:
        raise PrereqError(f"run {a.run} has no worktree to apply: it was not isolated, or "
                          "its change was already applied or discarded")
    rounds = worktree_runs(root, rec["worktree"])
    base = json.loads(read_text(rounds[0][0] / "snapshot.json"))
    # The records say what was reviewed; the worktree says what really changed.
    # Only a file in both is copied, so an edited record cannot add one.
    actual = set(git(work, "-c", "core.quotepath=off", "diff", "--name-only", "HEAD").splitlines())
    actual |= set(git(work, "-c", "core.quotepath=off", "ls-files", "--others",
                      "--exclude-standard").splitlines())
    paths = sorted({p for _, r in rounds for p in r.get("changed_files") or []
                    if p in actual and inside(root, p) is not None})
    # The writer started from a commit. A file that differs from that commit here
    # (edited or committed since, or uncommitted work from before) would be overwritten.
    conflicts = [p for p in paths if differs_from_commit(root, base["head"], p, p in base["files"])]
    if conflicts and not a.force:
        emit({"run_id": a.run, "status": "CONFLICT", "conflicts": conflicts,
              "worktree": str(work),
              "next": "these files differ in the working tree from the version the writer "
                      "started from; merge them by hand from the worktree, or pass --force "
                      "to overwrite them"})
        return EXIT_ERR
    applied, not_applied = [], {}
    for p in paths:
        src = work / p
        if src.is_file():
            (root / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, root / p)
            applied.append(p)
        else:
            not_applied[p] = "missing in the worktree (deleted there); delete it yourself if intended"
    remove_worktree(root, work)
    for other_dir, other in rounds:
        other["applied"] = now_stamp()
        write_text(other_dir / "result.json", json.dumps(other, indent=2, ensure_ascii=False))
    emit({"run_id": a.run, "status": "APPLIED", "applied": applied, "not_applied": not_applied,
          "overwritten": conflicts, "runs": [d.name for d, _ in rounds]})
    return EXIT_OK


def delete_agy_conversations(ids: list[str]) -> list[str]:
    """Delete these conversations from agy's own store; returns the ids that went."""
    agy = find_agy()
    if not agy or not ids:
        return []
    res = subprocess.run([agy, "conversations", "clean", "--yes", *ids], capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=120,
                         cwd=str(Path.home()))
    return list(ids) if res.returncode == 0 else []


def cmd_conversations(a) -> int:
    """The agy conversations this project's runs used, newest first."""
    root = project_root(a.project)
    found: dict[str, dict] = {}
    for run_dir, rec in iter_results(root):
        cid = rec.get("conversation_id")
        if not cid:
            continue
        entry = found.setdefault(cid, {"conversation_id": cid, "writer": rec.get("writer"),
                                       "model": rec.get("model"), "task": None, "runs": []})
        entry["task"] = entry["task"] or (Path(rec["task"]).name if rec.get("task") else None)
        entry["runs"].append(run_dir.name)
        entry["last_status"] = rec.get("status")
        entry["last_run_ts"] = rec.get("started_ts")
    ordered = sorted(found.values(), key=lambda e: e.get("last_run_ts") or 0, reverse=True)
    emit({"conversations": ordered,
          "resume": "run --resume <conversation_id> --message-file <file>"})
    return EXIT_OK


def cmd_clean(a) -> int:
    root = project_root(a.project)
    cfg = load_config(root)
    days = a.keep_days if a.keep_days is not None else cfg["keep_runs_days"]
    cutoff = time.time() - days * 86400
    live = {rec["run_id"] for rec in active_records(root) if record_is_active(rec, cfg)}
    removed, kept, freed = [], [], 0
    for run_dir in sorted((neon_dir(root) / "runs").iterdir()):
        if not run_dir.is_dir():
            continue
        rec = read_json(run_dir / "result.json") or read_json(run_dir / "meta.json") or {}
        ts = rec.get("started_ts")
        if not isinstance(ts, (int, float)):
            ts = run_dir.stat().st_mtime
        if run_dir.name in live or ts >= cutoff:
            kept.append(rec)
            continue
        freed += sum(f.stat().st_size for f in run_dir.rglob("*") if f.is_file())
        removed.append((ts, run_dir, rec))
    removed.sort(key=lambda item: item[0])
    # A worktree or a conversation that a kept run still uses stays.
    kept_worktrees = {r.get("worktree") for r in kept}
    kept_conversations = {r.get("conversation_id") for r in kept}
    worktrees = sorted({str(w) for _, _, r in removed
                        if (w := live_worktree(root, r)) and r.get("worktree") not in kept_worktrees})
    conversations = sorted({r["conversation_id"] for _, _, r in removed
                            if r.get("conversation_id")} - kept_conversations)
    out = {"removed": [d.name for _, d, _ in removed], "freed_bytes": freed,
           "keep_days": days, "dry_run": a.dry_run}
    if worktrees:
        out["worktrees_removed"] = worktrees
    if not a.dry_run:
        for path in worktrees:
            remove_worktree(root, Path(path))
        for _, run_dir, _ in removed:
            shutil.rmtree(run_dir, ignore_errors=True)
            with contextlib.suppress(OSError):
                (neon_dir(root) / "active" / f"{run_dir.name}.json").unlink()
    if a.conversations:
        # agy keeps every conversation on disk; this drops the ones no kept run uses.
        out["conversations_removed"] = (conversations if a.dry_run or not conversations
                                        else delete_agy_conversations(conversations))
    emit(out)
    return EXIT_OK


# -------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="neon.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", help="project directory (default: cwd's git root)")
    p.add_argument("--version", action="version", version=f"neon-agents {__version__}")
    # --project is accepted before or after the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)

    def command(name, fn):
        parser = sub.add_parser(name, parents=[common])
        parser.set_defaults(fn=fn)
        return parser

    command("init", cmd_init)

    dr = command("doctor", cmd_doctor)
    dr.add_argument("--probe", action="store_true",
                    help="dispatch one tiny task to see whether the command hook stops a git "
                         "write (spends a little quota)")

    h = command("hook", cmd_hook)   # called by agy, not by people
    h.add_argument("--rules", required=True)
    h.add_argument("--sha256", required=True, help="digest of the rules file as written")

    q = command("quota", cmd_quota)
    q.add_argument("--writer", default="neon",
                   help="neon or carbon (one Gemini quota), sonnet or opus (agy's Claude "
                        "quota), or a writer from the config")
    q.add_argument("--lit", action="store_true", help="apply the literature-run threshold")

    c = command("config", cmd_config)
    c.add_argument("--scope", choices=("user", "project", "session"), default="user",
                   help="user: this machine (config.local.json); project: .neon/config.json; "
                        "session: .neon/session.json, expires after session_override_hours")
    c.add_argument("--writer", help="the default writer of `run` (auto is allowed)")
    c.add_argument("--neon-effort", choices=NEON_EFFORTS)
    c.add_argument("--carbon-effort", choices=CARBON_EFFORTS)
    c.add_argument("--sonnet-effort", choices=SONNET_EFFORTS)
    c.add_argument("--agy-sonnet-effort", choices=AGY_SONNET_EFFORTS)
    c.add_argument("--five-hour-min", type=float)
    c.add_argument("--weekly-min", type=float)
    c.add_argument("--lit-five-hour-min", type=float)
    c.add_argument("--timeout", type=int)
    c.add_argument("--max-concurrent", type=int)
    c.add_argument("--reset", action="store_true", help="drop the settings of that scope")

    r = command("run", cmd_run)
    r.add_argument("--task", help="brief file (.neon/tasks/<name>.md)")
    r.add_argument("--writer",
                   help="neon (default); carbon: Gemini 4 Carbon, in the same quota as Neon; "
                        "sonnet: agy's Sonnet, the first fallback; auto: neon, or sonnet when "
                        "Neon is out of quota; or a writer from the config")
    r.add_argument("--effort", choices=NEON_EFFORTS,
                   help="override the default effort (Carbon and agy's Sonnet stop at high)")
    r.add_argument("--resume", metavar="CONVERSATION_ID", help="continue an agy conversation")
    r.add_argument("--message", help="follow-up message for --resume")
    r.add_argument("--message-file", help="follow-up message file for --resume")
    r.add_argument("--task-scope-from", metavar="RUN_ID",
                   help="with --resume: reuse that run's scope (default: the latest run "
                        "of the same conversation)")
    r.add_argument("--no-scope", action="store_true",
                   help="run although no scope is known; the out-of-scope guard is then off")
    r.add_argument("--lit", action="store_true", help="enable the literature skills block")
    r.add_argument("--sandbox", action="store_true", help="pass --sandbox to agy")
    r.add_argument("--plan", action="store_true",
                   help="planning round: the writer only reads and replies with a plan; "
                        "any change is a violation")
    r.add_argument("--worktree", action="store_true",
                   help="run in its own git worktree; `apply` copies the change over")
    r.add_argument("--structured-report", action="store_true",
                   help="ask for a JSON report and check it against the diff")
    r.add_argument("--verify", action="store_true",
                   help="run the Acceptance commands as soon as the run ends clean; "
                        "a failing one ends in exit 80")
    r.add_argument("--timeout", type=int, help="seconds (default from config)")
    r.add_argument("--skip-quota", action="store_true")
    r.add_argument("--force", action="store_true",
                   help="ignore max_concurrent_neon and a Scope another run holds")

    ck = command("check", cmd_check)
    ck.add_argument("--task", required=True, nargs="+", help="one or more brief files")

    re_ = command("review", cmd_review)
    re_.add_argument("--run", required=True, help="any round of the task to review")
    re_.add_argument("--writer", help="the model that reviews (default: review_writer, opus)")
    re_.add_argument("--effort", choices=NEON_EFFORTS)
    re_.add_argument("--timeout", type=int, help="seconds (default from config)")
    re_.add_argument("--skip-quota", action="store_true")
    re_.add_argument("--force", action="store_true", help="ignore max_concurrent_neon")

    sts = command("stats", cmd_stats)
    sts.add_argument("--days", type=float, help="only runs of the last N days")

    st = command("status", cmd_status)
    st.add_argument("--limit", type=int, default=20)
    st.add_argument("--all", action="store_true")

    m = command("mark", cmd_mark)
    m.add_argument("--run", required=True)
    m.add_argument("--state", required=True, choices=("accepted", "rejected"))
    m.add_argument("--note")

    d = command("diff", cmd_diff)
    d.add_argument("--task", required=True, help="brief file; all its runs are combined")

    v = command("verify", cmd_verify)
    v.add_argument("--task", help="brief file whose Acceptance commands to run")
    v.add_argument("--run", help="run to attach the output to (and to find the brief)")
    v.add_argument("--timeout", type=int, default=VERIFY_TIMEOUT, help="seconds per command")
    v.add_argument("--use-current-brief", action="store_true",
                   help="run the brief's commands although they changed since dispatch")

    rv = command("revert", cmd_revert)
    rv.add_argument("--run", required=True)
    rv.add_argument("--force", action="store_true",
                    help="also overwrite files edited after the run")
    rv.add_argument("paths", nargs="*", help="only these files (default: all the run changed)")

    ap = command("apply", cmd_apply)
    ap.add_argument("--run", required=True, help="any round of the isolated task")
    ap.add_argument("--force", action="store_true",
                    help="overwrite files that differ in the working tree")

    command("conversations", cmd_conversations)

    cl = command("clean", cmd_clean)
    cl.add_argument("--keep-days", type=float, help="default: keep_runs_days from config")
    cl.add_argument("--dry-run", action="store_true")
    cl.add_argument("--conversations", action="store_true",
                    help="also delete the agy conversations of the removed runs")

    for name, fn in (("snapshot", cmd_snapshot), ("fallback-start", cmd_fallback_start)):
        s = command(name, fn)
        s.add_argument("--task", required=True)
        s.add_argument("--writer", default="sonnet")
        s.add_argument("--no-scope", action="store_true",
                       help="although the brief has no Scope; the scope guard is then off")
        s.add_argument("--worktree", action="store_true",
                       help="give the fallback writer its own git worktree")
        if name == "fallback-start":
            s.add_argument("--after-run", metavar="RUN_ID")
            s.add_argument("--lit", action="store_true")

    co = command("collect", cmd_collect)
    co.add_argument("--run", required=True)
    co.add_argument("--report-file")
    co.add_argument("--model", default="sonnet", help="model the subagent ran on")
    co.add_argument("--effort", help="effort the subagent ran at (default: sonnet_effort)")

    f = command("fallback-prompt", cmd_fallback_prompt)
    f.add_argument("--task", required=True)
    f.add_argument("--after-run", metavar="RUN_ID")
    f.add_argument("--lit", action="store_true")

    a = p.parse_args(argv)
    if not hasattr(a, "project"):
        a.project = None
    try:
        return a.fn(a)
    except PrereqError as exc:
        emit({"status": "PREREQ", "error": str(exc)})
        return EXIT_PREREQ
    except Exception as exc:  # noqa: BLE001 - always answer in JSON, never with a traceback
        emit({"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"})
        return EXIT_ERR


def _interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    # A piped stdout uses the system code page on Windows; the output is UTF-8.
    for _stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    # A stop request ends the run the same way Ctrl+C does: the writer's
    # processes are stopped and result.json is written.
    for _name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, _name):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(getattr(signal, _name), _interrupt)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
