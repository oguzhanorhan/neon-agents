#!/usr/bin/env python3
"""neon-agents dispatcher.

Runs a writer brief on Gemini 4 Neon through the Antigravity CLI (``agy``)
and gives the orchestrator a machine-readable result: quota pre-check,
hard deny rules for git writes and deletions, detection of silently denied
tools, a per-run change set with scope and HEAD guards, and conversation
resume for review rounds. The same snapshot/collect guards wrap a Sonnet
fallback writer.

Subcommands
  init             prepare the project (.neon/ dirs, local-only git excludes)
  quota            Neon quota; exit 75 when Neon must not be used
  config           show or change the default efforts and thresholds
  run              dispatch a brief to Neon, or resume a Neon conversation
  snapshot         record working-tree state before a Sonnet fallback writer
  collect          report what a Sonnet fallback writer changed
  fallback-prompt  print the Sonnet fallback prompt for a brief

Exit codes
  0 ok | 1 error | 75 Neon quota exhausted -> fall back to Sonnet
  76 empty reply (tools denied in headless mode) | 77 guard violation
  78 missing prerequisite | 79 too many Neon runs active | 124 timeout
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"
BASE_SETTINGS = SKILL_DIR / "agy-settings.json"

EXIT_OK, EXIT_ERR = 0, 1
EXIT_QUOTA, EXIT_EMPTY, EXIT_GUARD = 75, 76, 77
EXIT_PREREQ, EXIT_BUSY, EXIT_TIMEOUT = 78, 79, 124

EFFORTS = ("high", "xhigh")
DEFAULT_CONFIG = {
    "neon_effort": "xhigh",
    "sonnet_effort": "xhigh",
    "neon_model_prefix": "gemini-4-neon-",
    "neon_5h_min_remaining": 0.05,
    "neon_weekly_min_remaining": 0.02,
    "timeout_seconds": 3600,
    "max_concurrent_neon": 2,
}
EXCLUDE_MARKER = "# neon-agents: local-only orchestration files (never committed)"
EXCLUDE_LINES = ["/GEMINI.md", "/.neon/", "/.licenses/"]
QUOTA_PATTERNS = ("quota", "resource_exhausted", "exhausted")
DENIED_PATTERNS = ("auto-denied", "permission denied", "deny rule", "cannot prompt")
HASH_LIMIT = 64 * 1024 * 1024  # files above this are compared by size+mtime


# ----------------------------------------------------------------- helpers
def now_stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def emit(obj: dict) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


def find_agy() -> str | None:
    return shutil.which("agy") or (
        str(Path.home() / ".local/bin/agy")
        if (Path.home() / ".local/bin/agy").exists() else None)


def find_uv() -> str | None:
    return shutil.which("uv") or (
        str(Path.home() / ".local/bin/uv")
        if (Path.home() / ".local/bin/uv").exists() else None)


def git(root: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", "-C", str(root), *args],
                         capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout


def project_root(arg: str | None) -> Path:
    start = Path(arg or os.getcwd()).resolve()
    res = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if res.returncode != 0:
        print(f"not a git repository: {start}", file=sys.stderr)
        sys.exit(EXIT_PREREQ)
    return Path(res.stdout.strip())


def neon_dir(root: Path) -> Path:
    return root / ".neon"


def ensure_layout(root: Path) -> dict:
    nd = neon_dir(root)
    for sub in ("tasks", "runs", "active", "lit/papers"):
        (nd / sub).mkdir(parents=True, exist_ok=True)
    exclude = Path(git(root, "rev-parse", "--git-path", "info/exclude").strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    text = exclude.read_text() if exclude.exists() else ""
    added = False
    if EXCLUDE_MARKER not in text:
        block = "\n".join([EXCLUDE_MARKER, *EXCLUDE_LINES]) + "\n"
        exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + block)
        added = True
    return {"exclude_file": str(exclude), "exclude_block_added": added}


# ------------------------------------------------------------------ quota
def read_quota(cfg: dict) -> dict:
    agy = find_agy()
    out = {"neon_ok": None, "five_hour": None, "weekly": None,
           "thresholds": {"five_hour_min": cfg["neon_5h_min_remaining"],
                          "weekly_min": cfg["neon_weekly_min_remaining"]}}
    if not agy:
        out["error"] = "agy not found"
        return out
    try:
        res = subprocess.run([agy, "usage", "--json"], capture_output=True,
                             text=True, timeout=90, cwd=str(Path.home()))
        data = json.loads(res.stdout)
        groups = data["command"]["data"]["groups"]
    except Exception as exc:  # noqa: BLE001 - report, never crash the dispatcher
        out["error"] = f"could not read agy usage: {exc}"
        return out
    for grp in groups:
        for b in grp.get("buckets", []):
            entry = {"remaining": b.get("remaining_fraction"),
                     "reset_time": b.get("reset_time")}
            if b.get("id") == "gemini-5h":
                out["five_hour"] = entry
            elif b.get("id") == "gemini-weekly":
                out["weekly"] = entry
    r5 = (out["five_hour"] or {}).get("remaining")
    rw = (out["weekly"] or {}).get("remaining")
    ok = True
    reasons = []
    if r5 is not None and r5 < cfg["neon_5h_min_remaining"]:
        ok = False
        reasons.append(f"5-hour remaining {r5:.1%} < {cfg['neon_5h_min_remaining']:.0%}")
    if rw is not None and rw < cfg["neon_weekly_min_remaining"]:
        ok = False
        reasons.append(f"weekly remaining {rw:.1%} < {cfg['neon_weekly_min_remaining']:.0%}")
    out["neon_ok"] = ok
    if reasons:
        out["reasons"] = reasons
    if r5 is None or rw is None:
        out["note"] = "some quota figures unavailable; quota errors are still caught at run time"
    return out


# -------------------------------------------------------- brief and scope
def parse_scope(brief: str) -> list[str]:
    """Bullets under a '## Scope' heading, one path or glob each."""
    scope, inside = [], False
    for line in brief.splitlines():
        if re.match(r"^#{1,6}\s", line):
            inside = bool(re.match(r"^#{1,6}\s+Scope\b", line, re.I))
            continue
        if inside:
            m = re.match(r"^\s*[-*]\s+`?([^`\s]+)`?", line)
            if m:
                scope.append(m.group(1).strip())
    return scope


def in_scope(path: str, scope: list[str]) -> bool:
    # fnmatch's "*" also crosses "/", so "src/pkg/*" covers subfolders too.
    for pat in scope:
        if pat.startswith("./"):
            pat = pat[2:]
        if pat.endswith("/"):
            if path.startswith(pat):
                return True
        elif path == pat or fnmatch.fnmatch(path, pat):
            return True
    return False


# ------------------------------------------------------ snapshot/collect
def list_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "-c", "-o", "--exclude-standard", "-z")
    return sorted({p for p in out.split("\0") if p})


def fingerprint(path: Path) -> str | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    if st.st_size > HASH_LIMIT:
        return f"size:{st.st_size}:mtime:{st.st_mtime_ns}"
    h = hashlib.sha1()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def take_snapshot(root: Path, run_dir: Path) -> dict:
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
            "base_commit": base, "untracked": sorted(untracked), "files": fps}
    (run_dir / "snapshot.json").write_text(json.dumps(snap))
    return snap


def other_active_scopes(root: Path, run_id: str) -> dict[str, list[str]]:
    scopes = {}
    for f in (neon_dir(root) / "active").glob("*.json"):
        try:
            rec = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("run_id") == run_id or rec.get("finished"):
            continue
        pid = rec.get("pid")
        if pid:
            try:
                os.kill(pid, 0)
            except OSError:
                continue
        scopes[rec["run_id"]] = rec.get("scope", [])
    return scopes


def collect_changes(root: Path, run_dir: Path, run_id: str, scope: list[str]) -> dict:
    snap = json.loads((run_dir / "snapshot.json").read_text())
    before = snap["files"]
    now_files = list_files(root)
    changed, added, deleted = [], [], []
    for p in now_files:
        if p not in before:
            added.append(p)
        elif fingerprint(root / p) != before[p]:
            changed.append(p)
    for p in before:
        if p not in now_files and not (root / p).exists():
            deleted.append(p)
    touched = sorted(set(changed) | set(added) | set(deleted))
    others = other_active_scopes(root, run_id)
    out_of_scope, other_runs = [], {}
    for p in touched:
        if scope and in_scope(p, scope):
            continue
        owner = next((rid for rid, sc in others.items() if sc and in_scope(p, sc)), None)
        if owner:
            other_runs.setdefault(owner, []).append(p)
        elif scope:
            out_of_scope.append(p)
    # unified diff of this run's changes
    diff_parts = []
    pre_untracked = set(snap["untracked"])
    tracked_paths = [p for p in touched if p not in pre_untracked and p not in added]
    if tracked_paths:
        diff_parts.append(git(root, "diff", "--no-color", snap["base_commit"], "--",
                              *tracked_paths, check=False))
    for p in touched:
        if p in added or p in pre_untracked:
            old = run_dir / "pre_untracked" / p
            old_arg = os.path.relpath(old, root) if old.exists() else "/dev/null"
            new_arg = p if (root / p).exists() else "/dev/null"
            res = subprocess.run(["git", "diff", "--no-color", "--no-index", old_arg, new_arg],
                                 capture_output=True, text=True, cwd=str(root))
            diff_parts.append(res.stdout)
    (run_dir / "changes.diff").write_text("".join(diff_parts))
    head_now = git(root, "rev-parse", "HEAD").strip()
    branch_now = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    guards = {
        "head_moved": head_now != snap["head"],
        "branch_changed": branch_now != snap["branch"],
        "deleted_files": deleted,
        "out_of_scope": out_of_scope,
        "scope_checked": bool(scope),
    }
    guards["violation"] = bool(guards["head_moved"] or guards["branch_changed"]
                               or deleted or out_of_scope)
    return {"changed_files": touched, "attributed_to_other_runs": other_runs,
            "diff_file": str(run_dir / "changes.diff"), "guards": guards}


def register_active(root: Path, run_id: str, writer: str, scope: list[str],
                    pid: int | None) -> Path:
    path = neon_dir(root) / "active" / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "writer": writer, "scope": scope,
                                "pid": pid, "started": now_stamp(), "finished": False}))
    return path


def finish_active(path: Path) -> None:
    if path.exists():
        rec = json.loads(path.read_text())
        rec["finished"] = True
        rec["ended"] = now_stamp()
        path.write_text(json.dumps(rec))


def active_neon_runs(root: Path) -> list[str]:
    alive = []
    for f in (neon_dir(root) / "active").glob("*.json"):
        try:
            rec = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("finished") or rec.get("writer") != "neon":
            continue
        try:
            os.kill(rec["pid"], 0)
        except (OSError, KeyError, TypeError):
            continue
        alive.append(rec["run_id"])
    return alive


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
mention it in the report. uv is already installed; never install software. Besides the \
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


def brief_prompt(brief_path: Path, brief: str, gemini: Path, lit: bool) -> str:
    rel = brief_path
    return (PREAMBLE.format(gemini=gemini) + (LIT_BLOCK if lit else "")
            + f"\n<<<BRIEF {rel}\n{brief.rstrip()}\nBRIEF>>>\n")


# ------------------------------------------------------------- commands
def cmd_init(a) -> int:
    root = project_root(a.project)
    info = ensure_layout(root)
    gem = root / "GEMINI.md"
    info.update({"project": str(root), "gemini_md": gem.exists(),
                 "agy": find_agy(), "uv": find_uv(),
                 "template": str(SKILL_DIR / "templates/GEMINI.md")})
    if not gem.exists():
        info["todo"] = "write GEMINI.md for this project (start from the template)"
    emit(info)
    return EXIT_OK if find_agy() else EXIT_PREREQ


def cmd_quota(a) -> int:
    q = read_quota(load_config())
    emit(q)
    return EXIT_QUOTA if q["neon_ok"] is False else EXIT_OK


def cmd_config(a) -> int:
    cfg = load_config()
    changed = False
    for key, val in (("neon_effort", a.neon_effort), ("sonnet_effort", a.sonnet_effort)):
        if val:
            cfg[key] = val
            changed = True
    if a.five_hour_min is not None:
        cfg["neon_5h_min_remaining"] = a.five_hour_min
        changed = True
    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n")
    emit(cfg)
    return EXIT_OK


def merged_settings(root: Path, run_dir: Path) -> Path:
    base = json.loads(BASE_SETTINGS.read_text())
    proj = neon_dir(root) / "agy-settings.json"
    if proj.exists():
        extra = json.loads(proj.read_text())
        for key in ("deny", "allow"):
            add = extra.get("permissions", {}).get(key, [])
            if add:
                base.setdefault("permissions", {}).setdefault(key, [])
                base["permissions"][key] += [r for r in add if r not in base["permissions"][key]]
    out = run_dir / "agy-settings.json"
    out.write_text(json.dumps(base, indent=2))
    return out


def classify(proc_rc: int | None, stdout: str, stderr: str) -> tuple[str, int, dict]:
    denied = [ln.strip() for ln in stderr.splitlines()
              if any(p in ln.lower() for p in DENIED_PATTERNS)][:20]
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        tail = (stderr or stdout)[-1500:]
        status = "NEON_QUOTA" if any(p in tail.lower() for p in QUOTA_PATTERNS) else "ERROR"
        return status, EXIT_QUOTA if status == "NEON_QUOTA" else EXIT_ERR, \
            {"raw_tail": tail, "denied": denied}
    info = {"agy": data, "denied": denied}
    if data.get("status") == "SUCCESS":
        if not (data.get("response") or "").strip():
            return "EMPTY", EXIT_EMPTY, info
        return "OK", EXIT_OK, info
    err = (data.get("error") or "") + " " + stderr[-1500:]
    if any(p in err.lower() for p in QUOTA_PATTERNS):
        return "NEON_QUOTA", EXIT_QUOTA, info
    return "ERROR", EXIT_ERR, info


def cmd_run(a) -> int:
    cfg = load_config()
    root = project_root(a.project)
    ensure_layout(root)
    gemini = root / "GEMINI.md"
    if not gemini.exists():
        emit({"status": "PREREQ", "error": f"{gemini} missing; run init and write it"})
        return EXIT_PREREQ
    agy = find_agy()
    if not agy:
        emit({"status": "PREREQ", "error": "agy not found on PATH"})
        return EXIT_PREREQ
    if a.lit and not find_uv():
        emit({"status": "PREREQ", "error": "uv not installed; the literature skills need it"})
        return EXIT_PREREQ
    if not a.task and not a.resume:
        emit({"status": "ERROR", "error": "give --task, or --resume with --message"})
        return EXIT_ERR
    effort = a.effort or cfg["neon_effort"]
    model = cfg["neon_model_prefix"] + effort

    busy = active_neon_runs(root)
    if len(busy) >= cfg["max_concurrent_neon"] and not a.force:
        emit({"status": "BUSY", "active": busy, "max": cfg["max_concurrent_neon"]})
        return EXIT_BUSY

    if not a.skip_quota:
        q = read_quota(cfg)
        if q["neon_ok"] is False:
            emit({"status": "NEON_QUOTA", "quota": q,
                  "next": "fall back to Sonnet (see SKILL.md, Fallback)"})
            return EXIT_QUOTA

    brief_path = Path(a.task).resolve() if a.task else None
    brief = brief_path.read_text() if brief_path else ""
    scope = parse_scope(brief) if brief else []
    if a.resume and not brief_path and a.task_scope_from:
        prev = json.loads((neon_dir(root) / "runs" / a.task_scope_from / "result.json").read_text())
        scope = prev.get("scope", [])

    stem = brief_path.stem if brief_path else f"resume-{a.resume[:8]}"
    run_id = f"{stem}-{now_stamp()}-neon"
    run_dir = neon_dir(root) / "runs" / run_id
    run_dir.mkdir(parents=True)
    take_snapshot(root, run_dir)
    active = register_active(root, run_id, "neon", scope, os.getpid())

    if a.resume:
        msg = a.message or (Path(a.message_file).read_text() if a.message_file else "")
        if not msg:
            emit({"status": "ERROR", "error": "--resume needs --message or --message-file"})
            finish_active(active)
            return EXIT_ERR
        prompt = (msg.rstrip() + "\n\nWhen done, reply with the complete updated report in "
                  "the brief's Report format (the whole report, not only the changes).")
    else:
        prompt = brief_prompt(brief_path, brief, gemini, a.lit)
    (run_dir / "prompt.md").write_text(prompt)

    timeout = a.timeout or cfg["timeout_seconds"]
    cmd = [agy, "-p", prompt, "--model", model, "--mode", "auto",
           "--settings", str(merged_settings(root, run_dir)),
           "--output-format", "json", "--log-file", str(run_dir / "agy.log"),
           "--print-timeout", f"{timeout}s"]
    if a.resume:
        cmd += ["--conversation", a.resume]
    started = _dt.datetime.now()
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                              timeout=timeout + 120)
        rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        status, code, info = classify(rc, stdout, stderr)
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        rc, status, code, info = None, "TIMEOUT", EXIT_TIMEOUT, {"denied": []}
    (run_dir / "stderr.log").write_text(stderr)
    (run_dir / "agy_output.json").write_text(stdout)

    agy_data = info.get("agy", {})
    response = agy_data.get("response") or ""
    (run_dir / "report.md").write_text(response)
    changes = collect_changes(root, run_dir, run_id, scope)
    if code == EXIT_OK and changes["guards"]["violation"]:
        status, code = "GUARD_VIOLATION", EXIT_GUARD
    result = {
        "run_id": run_id, "writer": "neon", "model": model, "effort": effort,
        "status": status, "exit_code": code, "agy_returncode": rc,
        "conversation_id": agy_data.get("conversation_id") or a.resume,
        "task": str(brief_path) if brief_path else None, "resumed": a.resume,
        "lit": a.lit, "scope": scope,
        "seconds": round((_dt.datetime.now() - started).total_seconds(), 1),
        "usage": agy_data.get("usage"), "error": agy_data.get("error"),
        "denied_tools": info.get("denied", []),
        "report_file": str(run_dir / "report.md"), **changes,
    }
    if status == "NEON_QUOTA":
        result["next"] = "fall back to Sonnet; partial changes listed above stay in the tree"
    (run_dir / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    finish_active(active)
    emit({k: result[k] for k in ("run_id", "status", "exit_code", "conversation_id",
                                 "seconds", "changed_files", "guards", "denied_tools",
                                 "report_file", "diff_file")})
    return code


def cmd_snapshot(a) -> int:
    root = project_root(a.project)
    ensure_layout(root)
    brief_path = Path(a.task).resolve()
    scope = parse_scope(brief_path.read_text())
    run_id = f"{brief_path.stem}-{now_stamp()}-{a.writer}"
    run_dir = neon_dir(root) / "runs" / run_id
    run_dir.mkdir(parents=True)
    take_snapshot(root, run_dir)
    register_active(root, run_id, a.writer, scope, None)
    (run_dir / "meta.json").write_text(json.dumps(
        {"task": str(brief_path), "scope": scope, "writer": a.writer}))
    emit({"run_id": run_id, "scope": scope})
    return EXIT_OK


def cmd_collect(a) -> int:
    root = project_root(a.project)
    run_dir = neon_dir(root) / "runs" / a.run
    meta = json.loads((run_dir / "meta.json").read_text())
    changes = collect_changes(root, run_dir, a.run, meta["scope"])
    if a.report_file:
        shutil.copy2(a.report_file, run_dir / "report.md")
    result = {"run_id": a.run, "writer": meta["writer"], "task": meta["task"],
              "scope": meta["scope"], **changes,
              "status": "GUARD_VIOLATION" if changes["guards"]["violation"] else "OK"}
    (run_dir / "result.json").write_text(json.dumps(result, indent=2))
    finish_active(neon_dir(root) / "active" / f"{a.run}.json")
    emit(result)
    return EXIT_GUARD if changes["guards"]["violation"] else EXIT_OK


def cmd_fallback_prompt(a) -> int:
    root = project_root(a.project)
    brief_path = Path(a.task).resolve()
    text = FALLBACK_HEADER.format(gemini=root / "GEMINI.md", root=root)
    if a.after_run:
        prev = json.loads((neon_dir(root) / "runs" / a.after_run / "result.json").read_text())
        files = prev.get("changed_files") or []
        report = prev.get("report_file")
        has_report = bool(report) and Path(report).exists() and Path(report).read_text().strip()
        text += ("\nThe primary writer stopped part-way. Its partial changes are already in "
                 "the working tree" + (f" ({', '.join(files)})" if files else " (none recorded)")
                 + (f"; its partial report is {report}" if has_report else "")
                 + ". Inspect them, keep what is correct, and finish the task from the "
                 "current state.\n")
    if a.lit:
        text += ("\nLiterature: use the Consensus search tool (mcp__claude_ai_Consensus__search) "
                 "and web search to find primary sources; cite authors, year, title, DOI or "
                 "arXiv URL and the section or equation for every formula or parameter.\n")
    text += f"\n<<<BRIEF {brief_path}\n{brief_path.read_text().rstrip()}\nBRIEF>>>\n"
    text += "\nEnd with the report in exactly the format of the brief's Report section.\n"
    print(text)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="neon.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", help="project directory (default: cwd's git root)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(fn=cmd_init)
    sub.add_parser("quota").set_defaults(fn=cmd_quota)

    c = sub.add_parser("config")
    c.add_argument("--neon-effort", choices=EFFORTS)
    c.add_argument("--sonnet-effort", choices=EFFORTS)
    c.add_argument("--five-hour-min", type=float)
    c.set_defaults(fn=cmd_config)

    r = sub.add_parser("run")
    r.add_argument("--task", help="brief file (.neon/tasks/<name>.md)")
    r.add_argument("--effort", choices=EFFORTS, help="override the default Neon effort")
    r.add_argument("--resume", metavar="CONVERSATION_ID", help="continue a Neon conversation")
    r.add_argument("--message", help="follow-up message for --resume")
    r.add_argument("--message-file", help="follow-up message file for --resume")
    r.add_argument("--task-scope-from", metavar="RUN_ID",
                   help="with --resume and no --task: reuse that run's scope")
    r.add_argument("--lit", action="store_true", help="enable the literature skills block")
    r.add_argument("--timeout", type=int, help="seconds (default from config)")
    r.add_argument("--skip-quota", action="store_true")
    r.add_argument("--force", action="store_true", help="ignore max_concurrent_neon")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("snapshot")
    s.add_argument("--task", required=True)
    s.add_argument("--writer", default="sonnet")
    s.set_defaults(fn=cmd_snapshot)

    co = sub.add_parser("collect")
    co.add_argument("--run", required=True)
    co.add_argument("--report-file")
    co.set_defaults(fn=cmd_collect)

    f = sub.add_parser("fallback-prompt")
    f.add_argument("--task", required=True)
    f.add_argument("--after-run", metavar="RUN_ID")
    f.add_argument("--lit", action="store_true")
    f.set_defaults(fn=cmd_fallback_prompt)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
