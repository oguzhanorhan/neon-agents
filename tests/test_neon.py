"""Tests for scripts/neon.py.

Run from the skill folder:  python -m unittest discover -s tests -v

The tests never start agy: the process runner is replaced by a fake writer
that edits a throwaway git repository and returns what agy would print.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
NEON_PY = Path(__file__).resolve().parents[1] / "scripts" / "neon.py"
_spec = importlib.util.spec_from_file_location("neon", NEON_PY)
neon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(neon)
REAL_CONFIG_PATH = neon.CONFIG_PATH

BRIEF = "# t1: demo\n\n## Goal\nx\n\n## Scope\n- `src/`\n\n## Report\n1. Summary\n"
NO_SCOPE_BRIEF = "# t1: demo\n\n## Goal\nx\n"
CONV = "825fbab9-cbfe-4fe1-a96c-260ea8997200"
QUOTA_OK = {"ok": True, "neon_ok": True,
            "five_hour": {"remaining": 0.8}, "weekly": {"remaining": 0.6}}
QUOTA_OUT = {"ok": False, "neon_ok": False,
             "five_hour": {"remaining": 0.0}, "weekly": {"remaining": 0.6},
             "reasons": ["5-hour remaining 0.0% < 5%"]}
SLEEPER = "import time; time.sleep(60)"


def agy_reply(status="SUCCESS", response="report", **extra):
    return json.dumps({"conversation_id": CONV, "status": status, "response": response, **extra})


def agy_stream(*steps, result=True, response="report", status="SUCCESS", **extra):
    """What agy prints with --output-format stream-json: one event per line."""
    events = [{"event": "init", "conversation_id": CONV, "init": {"model": "m"}}]
    events += [{"event": "step_update", "step_update": {"conversation_id": CONV, **s}}
               for s in steps]
    if result:
        events.append({"event": "result", "result": {
            "conversation_id": CONV, "status": status, "response": response, **extra}})
    return "".join(json.dumps(e) + "\n" for e in events)


def command_step(command, code=0):
    return {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": command},
                          "output": f"Command exited with code {code}.\n\nCommand output:\n"}}


def denied_step(command):
    return {"step_index": 2, "state": "ERROR", "step_type": "tool", "tool_name": "run_command",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": command},
                          "error": {"type": "TOOL_ERROR", "message":
                                    f'permission check failed for unsandboxed "{command}": '
                                    "user denied permission to run command"}}}


def text_step(text):
    return {"step_index": 4, "state": "ACTIVE", "step_type": "agent_response",
            "text_delta": text}


def structured(summary="done", files=("src/a.py",), commands=()):
    return {"summary": summary,
            "files_changed": [{"path": f, "change": "edited"} for f in files],
            "verification": [{"command": c, "result": "ok"} for c in commands],
            "physics_and_sources": "n/a", "open_questions": []}


def force_kill(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, 9)


def run_main(argv, writer=None, quota=QUOTA_OK):
    """Run neon.py's main() in-process. Returns (exit code, printed JSON, runner mock)."""
    if isinstance(quota, list):
        answers = list(quota)
        quota_kw = {"side_effect": lambda *a, **k: answers.pop(0) if len(answers) > 1 else answers[0]}
    else:
        quota_kw = {"return_value": quota}
    out = io.StringIO()
    with mock.patch.object(neon, "find_agy", return_value="agy-not-installed-for-tests"), \
            mock.patch.object(neon, "run_process", side_effect=writer) as runner, \
            mock.patch.object(neon, "read_quota", **quota_kw), \
            contextlib.redirect_stdout(out):
        code = neon.main(argv)
    return code, json.loads(out.getvalue()), runner


class TempDirCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        # Never read or write the skill's own config files: work on copies.
        skill_config = self.tmp / "skill-config.json"
        skill_config.write_bytes(REAL_CONFIG_PATH.read_bytes())
        for name, path in (("CONFIG_PATH", skill_config),
                           ("USER_CONFIG_PATH", self.tmp / "user-config.json")):
            patcher = mock.patch.object(neon, name, path, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)


class RepoCase(TempDirCase):
    """A small git repository with the .neon layout and a GEMINI.md."""

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "tester")
        self.git("config", "user.email", "tester@example.invalid")
        for rel in ("src/a.py", "src/b.py", "a/x.py", "b/y.py"):
            self.write(rel, "value = 1\n")
        self.commit_all()
        neon.ensure_layout(self.repo)
        self.write("GEMINI.md", "rules\n")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout

    def commit_all(self, message="init"):
        self.git("add", "-A")
        self.git("-c", "commit.gpgsign=false", "commit", "-q", "-m", message)

    def write(self, rel, body):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8", newline="\n")
        return path

    def brief(self, text=BRIEF, name="t1"):
        return self.write(f".neon/tasks/{name}.md", text)

    def snapshot(self, run_id):
        run_dir = self.repo / ".neon" / "runs" / run_id
        run_dir.mkdir(parents=True)
        neon.take_snapshot(self.repo, run_dir)
        return run_dir

    def active_records(self):
        return [json.loads(f.read_text(encoding="utf-8"))
                for f in (self.repo / ".neon" / "active").glob("*.json")]

    def cli(self, *argv, writer=None, quota=QUOTA_OK):
        return run_main(["--project", str(self.repo), *argv], writer, quota)

    def editing(self, edits=None, deletes=(), reply=None):
        """A fake writer that changes files in the repository, then replies like agy."""
        def writer(cmd, cwd, timeout):
            for rel, body in (edits or {}).items():
                self.write(rel, body)
            for rel in deletes:
                (self.repo / rel).unlink()
            return 0, reply or agy_reply(), "", False
        return writer

    def run_task(self, edits=None, deletes=(), extra=(), brief=None):
        return self.cli("run", "--task", str(brief or self.brief()), *extra,
                        writer=self.editing(edits or {"src/a.py": "value = 2\n"}, deletes))

    def run_dir_of(self, printed):
        return self.repo / ".neon" / "runs" / printed["run_id"]

    def result_of(self, printed):
        return json.loads((self.run_dir_of(printed) / "result.json").read_text(encoding="utf-8"))

    def agy_arg(self, runner, flag):
        cmd = runner.call_args[0][0]
        return cmd[cmd.index(flag) + 1]


# ------------------------------------------------------------ liveness probe
class PidAliveTests(unittest.TestCase):
    def test_live_process_is_alive_and_keeps_running_after_the_probe(self):
        child = subprocess.Popen([sys.executable, "-c", SLEEPER])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.5)

        alive = neon.pid_alive(child.pid)
        time.sleep(0.5)

        self.assertTrue(alive)
        self.assertIsNone(child.poll(), "probing must not stop the process")

    def test_exited_process_is_not_alive(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()

        self.assertFalse(neon.pid_alive(child.pid))

    def test_missing_pid_is_not_alive(self):
        for pid in (None, 0, -1, "12"):
            self.assertFalse(neon.pid_alive(pid), pid)


# ------------------------------------------------------------- tool lookup
class FindToolTests(unittest.TestCase):
    def lookup(self, finder, rel_path):
        """Call finder with an empty PATH and one executable at rel_path under a fake home."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        exe = home / rel_path
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        with mock.patch.object(neon.shutil, "which", return_value=None), \
                mock.patch.object(neon.Path, "home", return_value=home), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": str(home / "AppData/Local")}):
            return finder(), str(exe)

    def test_agy_is_found_in_its_windows_install_folder_when_not_on_path(self):
        found, expected = self.lookup(neon.find_agy, "AppData/Local/agy/bin/agy.exe")

        self.assertEqual(found, expected)

    def test_uv_exe_is_found_in_local_bin_when_not_on_path(self):
        found, expected = self.lookup(neon.find_uv, ".local/bin/uv.exe")

        self.assertEqual(found, expected)

    def test_missing_tool_is_none(self):
        with mock.patch.object(neon.shutil, "which", return_value=None), \
                mock.patch.object(neon.Path, "home", return_value=Path("no-such-home")), \
                mock.patch.dict(os.environ, {"LOCALAPPDATA": "no-such-appdata"}):
            self.assertIsNone(neon.find_agy())


# ------------------------------------------------------------ process runner
class RunProcessTests(unittest.TestCase):
    def test_output_is_decoded_as_utf8(self):
        code = "import sys; sys.stdout.buffer.write('∇·E = ρ/ε₀'.encode('utf-8'))"

        rc, out, err, timed_out = neon.run_process([sys.executable, "-c", code], Path.cwd(), 30)

        self.assertEqual((rc, out, timed_out), (0, "∇·E = ρ/ε₀", False))

    def test_timeout_stops_the_grandchild_too(self):
        parent = ("import subprocess, sys, time\n"
                  f"c = subprocess.Popen([sys.executable, '-c', {SLEEPER!r}])\n"
                  "print(c.pid, flush=True)\n"
                  "time.sleep(60)\n")

        rc, out, err, timed_out = neon.run_process([sys.executable, "-c", parent], Path.cwd(), 3)

        grandchild = int(out.strip())
        self.addCleanup(force_kill, grandchild)
        deadline = time.time() + 5
        while neon.pid_alive(grandchild) and time.time() < deadline:
            time.sleep(0.2)
        self.assertTrue(timed_out)
        self.assertFalse(neon.pid_alive(grandchild), "a process started by the writer survived")


# ---------------------------------------------------------------- classify
class ClassifyTests(unittest.TestCase):
    def test_agy_print_timeout_is_a_timeout(self):
        stdout = agy_reply("ERROR", "", finished_reason="print_timeout",
                           error="print timeout after 3600s with the turn still in progress")
        stderr = ('AGY_ERROR: {"short_error":"print timeout","status":"DEADLINE_EXCEEDED",'
                  '"retryable":false,"reason":"print_timeout"}\n')

        status, code, info = neon.classify(3, stdout, stderr)

        self.assertEqual((status, code), ("TIMEOUT", neon.EXIT_TIMEOUT))
        self.assertEqual(info["agy"]["conversation_id"], CONV)

    def test_tool_output_mentioning_exhausted_is_not_a_quota_error(self):
        stderr = "pytest-rerunfailures: retries exhausted after 3 attempts\n"

        status, code, _ = neon.classify(1, "not json", stderr)

        self.assertEqual((status, code), ("ERROR", neon.EXIT_ERR))

    def test_agy_resource_exhausted_is_a_quota_error(self):
        stdout = agy_reply("ERROR", "", error="model request failed")
        stderr = 'AGY_ERROR: {"short_error":"limit reached","status":"RESOURCE_EXHAUSTED"}\n'

        status, code, _ = neon.classify(1, stdout, stderr)

        self.assertEqual((status, code), ("NEON_QUOTA", neon.EXIT_QUOTA))

    def test_agy_error_line_without_json_output_is_a_quota_error(self):
        status, code, _ = neon.classify(1, "", "error: quota exceeded for this model\n")

        self.assertEqual((status, code), ("NEON_QUOTA", neon.EXIT_QUOTA))

    def test_success_with_an_empty_reply_is_empty(self):
        status, code, _ = neon.classify(0, agy_reply(response="  "), "")

        self.assertEqual((status, code), ("EMPTY", neon.EXIT_EMPTY))


# ------------------------------------------------------------------- scope
class ScopeTests(unittest.TestCase):
    def test_backticked_path_with_spaces_is_one_scope_entry(self):
        self.assertEqual(neon.parse_scope("## Scope\n- `docs/user guide.md` (the intro)\n"),
                         ["docs/user guide.md"])

    def test_none_bullet_is_not_a_scope_entry(self):
        self.assertEqual(neon.parse_scope("## Scope\n- none\n- n/a\n"), [])

    def test_single_star_stays_inside_one_folder(self):
        self.assertTrue(neon.in_scope("src/x.py", ["src/*.py"]))
        self.assertFalse(neon.in_scope("src/deep/x.py", ["src/*.py"]))

    def test_double_star_crosses_folders(self):
        self.assertTrue(neon.in_scope("src/x.py", ["src/**/*.py"]))
        self.assertTrue(neon.in_scope("src/deep/er/x.py", ["src/**/*.py"]))
        self.assertFalse(neon.in_scope("tests/x.py", ["src/**/*.py"]))

    def test_folder_named_without_a_trailing_slash_covers_its_files(self):
        self.assertTrue(neon.in_scope("src/pkg/a.py", ["src/pkg"]))
        self.assertFalse(neon.in_scope("src/pkg2/a.py", ["src/pkg"]))


# ------------------------------------------------------------------- quota
class QuotaJudgeTests(unittest.TestCase):
    BUCKETS = {"gemini-5h": {"remaining": 0.10}, "gemini-weekly": {"remaining": 0.5},
               "3p-5h": {"remaining": 0.01}, "3p-weekly": {"remaining": 0.9}}

    def test_ten_percent_is_enough_for_a_code_task(self):
        self.assertTrue(neon.judge_quota(self.BUCKETS, neon.DEFAULT_CONFIG, "neon")["ok"])

    def test_literature_run_needs_more_five_hour_quota_than_a_code_task(self):
        verdict = neon.judge_quota(self.BUCKETS, neon.DEFAULT_CONFIG, "neon", lit=True)

        self.assertFalse(verdict["ok"])

    def test_agy_sonnet_is_judged_on_the_third_party_buckets(self):
        verdict = neon.judge_quota(self.BUCKETS, neon.DEFAULT_CONFIG, "agy-sonnet")

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["five_hour"]["remaining"], 0.01)

    def test_carbon_shares_the_gemini_buckets_with_neon(self):
        # agy counts Neon and Carbon in one quota group: Carbon is another
        # writer, not a way round an exhausted Neon quota.
        carbon = neon.judge_quota(self.BUCKETS, neon.DEFAULT_CONFIG, "carbon")
        gemini = neon.judge_quota(self.BUCKETS, neon.DEFAULT_CONFIG, "neon")

        self.assertEqual((carbon["five_hour"], carbon["weekly"]),
                         (gemini["five_hour"], gemini["weekly"]))


# ------------------------------------------------------------ change guards
class CollectTests(RepoCase):
    def test_deleting_a_tracked_file_inside_scope_is_a_violation(self):
        run_dir = self.snapshot("r1")
        (self.repo / "src/a.py").unlink()

        res = neon.collect_changes(self.repo, run_dir, "r1", ["src/"])

        self.assertEqual(res["guards"]["deleted_files"], ["src/a.py"])
        self.assertTrue(res["guards"]["violation"])

    def test_files_of_a_run_that_finished_meanwhile_stay_attributed_to_it(self):
        other = neon.register_active(self.repo, "A", "neon", ["a/"], None)
        run_dir = self.snapshot("B")
        self.write("a/x.py", "value = 2\n")   # written by run A
        self.write("b/y.py", "value = 2\n")   # written by run B
        neon.finish_active(other)

        res = neon.collect_changes(self.repo, run_dir, "B", ["b/"])

        self.assertEqual(res["attributed_to_other_runs"], {"A": ["a/x.py"]})
        self.assertEqual(res["guards"]["out_of_scope"], [])
        self.assertFalse(res["guards"]["violation"])

    def test_files_attributed_to_another_run_are_left_out_of_this_runs_diff(self):
        other = neon.register_active(self.repo, "A", "neon", ["a/"], None)
        run_dir = self.snapshot("B")
        self.write("a/x.py", "value = 2\n")
        self.write("b/y.py", "value = 2\n")
        neon.finish_active(other)

        res = neon.collect_changes(self.repo, run_dir, "B", ["b/"])

        diff = (run_dir / "changes.diff").read_text(encoding="utf-8")
        self.assertEqual(res["changed_files"], ["b/y.py"])
        self.assertIn("b/y.py", diff)
        self.assertNotIn("a/x.py", diff)

    def test_run_that_finished_before_the_snapshot_owns_nothing(self):
        other = neon.register_active(self.repo, "A", "neon", ["a/"], None)
        neon.finish_active(other)
        time.sleep(0.05)
        run_dir = self.snapshot("B")
        self.write("a/x.py", "value = 2\n")

        res = neon.collect_changes(self.repo, run_dir, "B", ["b/"])

        self.assertEqual(res["guards"]["out_of_scope"], ["a/x.py"])
        self.assertTrue(res["guards"]["violation"])

    def test_abandoned_fallback_snapshot_does_not_hide_an_out_of_scope_edit(self):
        rec_path = neon.register_active(self.repo, "old-sonnet", "sonnet", ["src/"], None)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        ten_hours_ago = time.time() - 10 * 3600
        rec["started_ts"] = ten_hours_ago
        rec["started"] = time.strftime("%Y%m%d-%H%M%S", time.localtime(ten_hours_ago))
        rec_path.write_text(json.dumps(rec), encoding="utf-8")
        run_dir = self.snapshot("C")
        self.write("src/a.py", "value = 99\n")

        res = neon.collect_changes(self.repo, run_dir, "C", ["b/"])

        self.assertEqual(res["guards"]["out_of_scope"], ["src/a.py"])
        self.assertTrue(res["guards"]["violation"])

    def test_recent_fallback_snapshot_still_owns_its_scope(self):
        neon.register_active(self.repo, "sonnet-now", "sonnet", ["src/"], None)
        run_dir = self.snapshot("C")
        self.write("src/a.py", "value = 99\n")

        res = neon.collect_changes(self.repo, run_dir, "C", ["b/"])

        self.assertEqual(res["attributed_to_other_runs"], {"sonnet-now": ["src/a.py"]})


class GuardTests(RepoCase):
    def collect(self, run_dir, scope=("src/",)):
        return neon.collect_changes(self.repo, run_dir, run_dir.name, list(scope))

    def test_rewriting_the_rules_file_is_a_violation_although_git_ignores_it(self):
        run_dir = self.snapshot("r1")
        self.write("GEMINI.md", "no rules any more\n")

        res = self.collect(run_dir)

        self.assertEqual(res["guards"]["protected_changed"], ["GEMINI.md"])
        self.assertTrue(res["guards"]["violation"])

    def test_deleting_a_git_ignored_env_file_is_a_violation(self):
        self.write(".gitignore", ".env\n")
        self.write(".env", "KEY=1\n")
        run_dir = self.snapshot("r1")
        (self.repo / ".env").unlink()

        res = self.collect(run_dir)

        self.assertEqual(res["guards"]["protected_changed"], [".env"])
        self.assertTrue(res["guards"]["violation"])

    def test_staging_a_file_is_a_violation(self):
        run_dir = self.snapshot("r1")
        self.write("src/a.py", "value = 2\n")
        self.git("add", "src/a.py")

        res = self.collect(run_dir)

        self.assertTrue(res["guards"]["index_changed"])
        self.assertTrue(res["guards"]["violation"])

    def test_creating_a_tag_is_a_violation(self):
        run_dir = self.snapshot("r1")
        self.git("tag", "v-sneaky")

        res = self.collect(run_dir)

        self.assertTrue(res["guards"]["refs_changed"])
        self.assertTrue(res["guards"]["violation"])

    def test_changing_the_repository_config_is_a_violation(self):
        run_dir = self.snapshot("r1")
        self.git("config", "core.hooksPath", "elsewhere")

        res = self.collect(run_dir)

        self.assertTrue(res["guards"]["git_config_changed"])
        self.assertTrue(res["guards"]["violation"])

    def test_moved_remote_tracking_ref_is_reported_without_being_a_violation(self):
        run_dir = self.snapshot("r1")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

        res = self.collect(run_dir)

        self.assertTrue(res["guards"]["remote_refs_changed"])
        self.assertFalse(res["guards"]["violation"])

    def test_unchanged_repository_has_no_violation(self):
        run_dir = self.snapshot("r1")

        res = self.collect(run_dir)

        self.assertFalse(res["guards"]["violation"])

    def test_downloaded_paper_is_listed_although_git_ignores_the_folder(self):
        run_dir = self.snapshot("r1")
        self.write(".neon/lit/papers/read1949.txt", "pdf\n")

        res = self.collect(run_dir)

        self.assertEqual(res["lit_changes"]["added"], [".neon/lit/papers/read1949.txt"])
        self.assertFalse(res["guards"]["violation"])

    def test_added_line_naming_an_ai_tool_is_reported(self):
        run_dir = self.snapshot("r1")
        self.write("src/a.py", "value = 1\n# written by Claude\nm = re.fullmatch(p, s)\n")

        res = self.collect(run_dir)

        self.assertEqual([(h["file"], h["text"]) for h in res["ai_trace_hits"]],
                         [("src/a.py", "# written by Claude")])

    def test_folder_entry_gets_a_fingerprint_instead_of_crashing(self):
        self.assertIsInstance(neon.fingerprint(self.repo / "src"), str)


# ------------------------------------------------------------- run command
class RunCommandTests(RepoCase):
    def test_report_with_math_symbols_is_saved_as_utf8(self):
        report = "1. **Physics**: ∇·E = ρ/ε₀, ısıl iletkenlik λ"

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=self.editing({"src/a.py": "value = 2\n"},
                                                        reply=agy_reply(response=report)))

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(Path(printed["report_file"]).read_text(encoding="utf-8"), report)

    def test_crashing_writer_still_leaves_a_result_and_closes_the_active_record(self):
        def writer(cmd, cwd, timeout):
            raise RuntimeError("boom")

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_ERR)
        self.assertEqual(self.result_of(printed)["status"], "ERROR")
        self.assertIn("boom", self.result_of(printed)["error"])
        self.assertEqual([r["finished"] for r in self.active_records()], [True])

    def test_interrupted_run_is_recorded_and_closes_the_active_record(self):
        def writer(cmd, cwd, timeout):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.cli("run", "--task", str(self.brief()), writer=writer)

        results = list((self.repo / ".neon" / "runs").glob("*/result.json"))
        self.assertEqual(json.loads(results[0].read_text(encoding="utf-8"))["status"],
                         "INTERRUPTED")
        self.assertEqual([r["finished"] for r in self.active_records()], [True])

    def test_missing_brief_file_is_reported_as_json_error(self):
        code, printed, runner = self.cli("run", "--task", str(self.repo / "nope.md"))

        self.assertEqual(code, neon.EXIT_ERR)
        self.assertEqual(printed["status"], "ERROR")
        runner.assert_not_called()

    def test_agy_print_timeout_exits_124_and_keeps_the_conversation_id(self):
        reply = agy_reply("ERROR", "", finished_reason="print_timeout",
                          error="print timeout after 3600s with the turn still in progress")

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=lambda cmd, cwd, timeout: (3, reply, "", False))

        self.assertEqual(code, neon.EXIT_TIMEOUT)
        self.assertEqual(printed["status"], "TIMEOUT")
        self.assertEqual(printed["conversation_id"], CONV)

    def test_hard_timeout_recovers_the_conversation_id_from_the_agy_log(self):
        def writer(cmd, cwd, timeout):
            log = Path(cmd[cmd.index("--log-file") + 1])
            log.write_text("I1214 22:07:43.779172       1 server.go:1432] Created conversation "
                           f"{CONV} (backend=BACKEND_TYPE_UNSPECIFIED)\n", encoding="utf-8")
            return None, "", "", True

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_TIMEOUT)
        self.assertEqual(printed["conversation_id"], CONV)

    def test_quota_like_error_is_an_error_when_agy_usage_shows_quota_left(self):
        reply = agy_reply("ERROR", "", error="disk quota exceeded while writing cache")

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=lambda cmd, cwd, timeout: (1, reply, "", False),
                                    quota=[QUOTA_OK, QUOTA_OK])

        self.assertEqual(code, neon.EXIT_ERR)
        self.assertEqual(printed["status"], "ERROR")

    def test_quota_error_confirmed_by_agy_usage_exits_75(self):
        reply = agy_reply("ERROR", "", error="quota exceeded")

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=lambda cmd, cwd, timeout: (1, reply, "", False),
                                    quota=[QUOTA_OK, QUOTA_OUT])

        self.assertEqual(code, neon.EXIT_QUOTA)
        self.assertEqual(printed["status"], "NEON_QUOTA")

    def test_quota_spent_by_the_run_is_recorded(self):
        after = {"ok": True, "five_hour": {"remaining": 0.75}, "weekly": {"remaining": 0.59}}

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=self.editing({"src/a.py": "value = 2\n"}),
                                    quota=[QUOTA_OK, after])

        used = self.result_of(printed)["quota_used"]
        self.assertAlmostEqual(used["five_hour"], 0.05)
        self.assertAlmostEqual(used["weekly"], 0.01)

    def test_quota_that_rose_during_the_run_is_not_reported_as_negative_use(self):
        # The weekly window rolled on while the run was active: more is left than before.
        after = {"ok": True, "five_hour": {"remaining": 0.75}, "weekly": {"remaining": 0.65}}

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=self.editing({"src/a.py": "value = 2\n"}),
                                    quota=[QUOTA_OK, after])

        used = self.result_of(printed)["quota_used"]
        self.assertAlmostEqual(used["five_hour"], 0.05)
        self.assertIsNone(used["weekly"])

    def test_unreadable_quota_lets_the_run_start_with_a_warning(self):
        unknown = {"ok": None, "five_hour": None, "weekly": None, "error": "agy usage failed"}

        code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                         writer=self.editing({"src/a.py": "value = 2\n"}),
                                         quota=unknown)

        self.assertEqual(code, neon.EXIT_OK)
        self.assertIn("agy usage failed", printed["quota_warning"])

    def test_brief_without_scope_is_refused_before_the_writer_starts(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief(NO_SCOPE_BRIEF)))

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertEqual(printed["status"], "PREREQ")
        runner.assert_not_called()

    def test_no_scope_flag_lets_a_brief_without_scope_run(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief(NO_SCOPE_BRIEF)),
                                         "--no-scope",
                                         writer=self.editing({"src/a.py": "value = 2\n"}))

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(runner.call_count, 1)

    def test_resume_reuses_the_scope_of_the_earlier_run_in_that_conversation(self):
        self.run_task()

        code, printed, _ = self.cli("run", "--resume", CONV, "--message", "fix it",
                                    writer=self.editing({"b/y.py": "value = 3\n"}))

        self.assertEqual(self.result_of(printed)["scope"], ["src/"])
        self.assertEqual(printed["guards"]["out_of_scope"], ["b/y.py"])
        self.assertEqual(code, neon.EXIT_GUARD)

    def test_resume_of_an_unknown_conversation_without_scope_is_refused(self):
        code, printed, runner = self.cli("run", "--resume", "unknown-conversation",
                                         "--message", "continue")

        self.assertEqual(code, neon.EXIT_PREREQ)
        runner.assert_not_called()

    def test_resume_keeps_the_model_of_the_conversation(self):
        self.run_task(extra=("--effort", "low"))

        _, _, runner = self.cli("run", "--resume", CONV, "--message", "fix it",
                                writer=self.editing({"src/a.py": "value = 3\n"}))

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-neon-low")

    def test_medium_effort_selects_the_medium_neon_model(self):
        _, printed, runner = self.run_task(extra=("--effort", "medium"))

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-neon-medium")

    def test_sonnet_writer_runs_agys_sonnet_model(self):
        _, printed, runner = self.run_task(extra=("--writer", "sonnet"))

        self.assertEqual(self.agy_arg(runner, "--model"), "claude-sonnet-5-5-high")
        self.assertEqual(self.result_of(printed)["writer"], "agy-sonnet")

    def test_sonnet_writer_refuses_an_effort_agy_does_not_offer(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                         "--writer", "sonnet", "--effort", "xhigh")

        self.assertEqual(code, neon.EXIT_ERR)
        runner.assert_not_called()

    def test_exhausted_sonnet_quota_is_named_sonnet_quota(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                         "--writer", "sonnet", quota=QUOTA_OUT)

        self.assertEqual((code, printed["status"]), (neon.EXIT_QUOTA, "SONNET_QUOTA"))
        runner.assert_not_called()

    def test_carbon_writer_runs_gemini_4_carbon_at_high_by_default(self):
        _, printed, runner = self.run_task(extra=("--writer", "carbon"))

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-carbon-high")
        self.assertEqual(self.result_of(printed)["writer"], "carbon")
        self.assertTrue(printed["run_id"].endswith("-carbon"), printed["run_id"])

    def test_carbon_writer_offers_low_medium_and_high(self):
        for effort in ("low", "medium", "high"):
            with self.subTest(effort=effort):
                _, _, runner = self.cli("run", "--task", str(self.brief()), "--writer", "carbon",
                                        "--effort", effort, writer=self.editing({}))

                self.assertEqual(self.agy_arg(runner, "--model"), f"gemini-4-carbon-{effort}")

    def test_carbon_writer_refuses_xhigh_and_points_to_neon(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                         "--writer", "carbon", "--effort", "xhigh")

        self.assertEqual(code, neon.EXIT_ERR)
        self.assertIn("--writer neon", printed["error"])
        runner.assert_not_called()

    def test_resume_keeps_the_carbon_writer_and_its_effort(self):
        self.run_task(extra=("--writer", "carbon", "--effort", "low"))

        _, printed, runner = self.cli("run", "--resume", CONV, "--message", "fix it",
                                      writer=self.editing({"src/a.py": "value = 3\n"}))

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-carbon-low")
        self.assertEqual(self.result_of(printed)["writer"], "carbon")

    def test_exhausted_carbon_quota_points_to_agys_sonnet_not_to_neon(self):
        code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                         "--writer", "carbon", quota=QUOTA_OUT)

        self.assertEqual((code, printed["status"]), (neon.EXIT_QUOTA, "CARBON_QUOTA"))
        self.assertIn("--writer sonnet", printed["next"])
        runner.assert_not_called()

    def test_busy_run_is_refused_without_leaving_an_active_record(self):
        for name in ("one", "two"):
            neon.register_active(self.repo, name, "neon", ["a/"], os.getpid())

        code, printed, runner = self.cli("run", "--task", str(self.brief()))

        self.assertEqual((code, printed["status"]), (neon.EXIT_BUSY, "BUSY"))
        self.assertEqual(len(self.active_records()), 2)

    def test_changes_already_in_the_tree_are_counted_at_start(self):
        self.write("b/y.py", "value = 7\n")

        _, printed, _ = self.run_task()

        self.assertEqual(self.result_of(printed)["tree_dirty_at_start"], 1)

    def test_long_brief_is_handed_over_by_file_reference(self):
        brief = self.brief(BRIEF + "\n## Context\n" + "x" * 30000 + "\n")

        _, printed, runner = self.run_task(brief=brief)

        inline = self.agy_arg(runner, "-p")
        prompt_file = self.run_dir_of(printed) / "prompt.md"
        self.assertLess(len(inline), 2000)
        self.assertIn(str(prompt_file), inline)
        self.assertIn("x" * 30000, prompt_file.read_text(encoding="utf-8"))

    def test_sandbox_flag_is_passed_to_agy(self):
        _, _, runner = self.run_task(extra=("--sandbox",))

        self.assertIn("--sandbox", runner.call_args[0][0])

    def test_project_option_is_accepted_after_the_subcommand(self):
        code, printed, _ = run_main(["snapshot", "--project", str(self.repo),
                                     "--task", str(self.brief())])

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(printed["scope"], ["src/"])

    def test_snapshot_of_a_brief_without_scope_is_refused(self):
        code, printed, _ = self.cli("snapshot", "--task", str(self.brief(NO_SCOPE_BRIEF)))

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertEqual(self.active_records(), [])

    def test_snapshots_taken_in_the_same_second_get_distinct_run_ids(self):
        brief = str(self.brief())
        with mock.patch.object(neon, "now_stamp", return_value="20260101-000000"):
            _, first, _ = self.cli("snapshot", "--task", brief)
            code, second, _ = self.cli("snapshot", "--task", brief)

        self.assertEqual(code, neon.EXIT_OK)
        self.assertNotEqual(first["run_id"], second["run_id"])


class EmptyRepoTests(TempDirCase):
    def test_repository_without_a_commit_is_refused_with_a_clear_message(self):
        repo = self.tmp / "empty"
        (repo / ".neon" / "tasks").mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
        (repo / "GEMINI.md").write_text("rules\n", encoding="utf-8")
        brief = repo / ".neon" / "tasks" / "t1.md"
        brief.write_text(BRIEF, encoding="utf-8")

        code, printed, runner = run_main(["--project", str(repo), "run", "--task", str(brief)])

        self.assertEqual((code, printed["status"]), (neon.EXIT_PREREQ, "PREREQ"))
        self.assertIn("commit", printed["error"])
        runner.assert_not_called()


# ------------------------------------------------------------------ config
class ConfigTests(RepoCase):
    def test_project_config_overrides_the_skill_default(self):
        self.write(".neon/config.json", json.dumps({"neon_effort": "medium"}))

        self.assertEqual(neon.load_config(self.repo)["neon_effort"], "medium")

    def test_config_command_saves_user_settings_outside_the_tracked_file(self):
        tracked_before = neon.CONFIG_PATH.read_bytes()

        code, printed, _ = self.cli("config", "--neon-effort", "high")

        saved = json.loads(neon.USER_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved, {"neon_effort": "high"})
        self.assertEqual(printed["neon_effort"], "high")
        self.assertEqual(neon.CONFIG_PATH.read_bytes(), tracked_before)

    def test_config_command_can_save_a_threshold_for_this_project_only(self):
        self.cli("config", "--scope", "project", "--weekly-min", "0.1")

        saved = json.loads((self.repo / ".neon/config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"neon_weekly_min_remaining": 0.1})

    def test_session_setting_applies_while_it_is_fresh(self):
        self.cli("config", "--scope", "session", "--neon-effort", "low")

        self.assertEqual(neon.load_config(self.repo)["neon_effort"], "low")

    def test_carbon_effort_is_a_setting_of_its_own(self):
        self.assertEqual(neon.load_config(self.repo)["carbon_effort"], "high")

        self.cli("config", "--scope", "session", "--carbon-effort", "medium")

        cfg = neon.load_config(self.repo)
        self.assertEqual((cfg["carbon_effort"], cfg["neon_effort"]), ("medium", "xhigh"))

    def test_carbon_effort_carbon_does_not_offer_is_refused(self):
        self.write(".neon/config.json", json.dumps({"carbon_effort": "xhigh"}))

        with self.assertRaises(neon.PrereqError):
            neon.load_config(self.repo)

    def test_session_setting_expires(self):
        self.cli("config", "--scope", "session", "--neon-effort", "low")
        session = self.repo / ".neon/session.json"
        data = json.loads(session.read_text(encoding="utf-8"))
        data["set_at"] = time.time() - 13 * 3600
        session.write_text(json.dumps(data), encoding="utf-8")

        self.assertEqual(neon.load_config(self.repo)["neon_effort"], "xhigh")

    def test_invalid_config_value_stops_a_run_with_a_clear_message(self):
        self.write(".neon/config.json", json.dumps({"neon_effort": "turbo"}))

        code, printed, runner = self.cli("run", "--task", str(self.brief()))

        self.assertEqual((code, printed["status"]), (neon.EXIT_PREREQ, "PREREQ"))
        self.assertIn("neon_effort", printed["error"])
        runner.assert_not_called()


# ------------------------------------------------------- follow-up commands
class RevertTests(RepoCase):
    def test_revert_restores_an_edited_file_and_removes_an_added_one(self):
        _, printed, _ = self.run_task({"src/a.py": "value = 2\n", "src/new.py": "new = 1\n"})

        code, out, _ = self.cli("revert", "--run", printed["run_id"])

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual((self.repo / "src/a.py").read_bytes(), b"value = 1\n")
        self.assertFalse((self.repo / "src/new.py").exists())

    def test_revert_restores_a_deleted_file(self):
        _, printed, _ = self.run_task({}, deletes=("src/b.py",))

        self.cli("revert", "--run", printed["run_id"])

        self.assertEqual((self.repo / "src/b.py").read_bytes(), b"value = 1\n")

    def test_revert_restores_an_untracked_file_to_its_earlier_content(self):
        self.write("src/draft.py", "draft = 1\n")
        _, printed, _ = self.run_task({"src/draft.py": "draft = 2\n"})

        self.cli("revert", "--run", printed["run_id"])

        self.assertEqual((self.repo / "src/draft.py").read_bytes(), b"draft = 1\n")

    def test_revert_restores_the_exact_bytes_of_a_crlf_file(self):
        self.git("config", "core.autocrlf", "true")
        (self.repo / "src/win.py").write_bytes(b"value = 1\r\nother = 2\r\n")
        self.commit_all("crlf file")
        _, printed, _ = self.run_task({"src/win.py": "value = 9\n"})

        self.cli("revert", "--run", printed["run_id"])

        self.assertEqual((self.repo / "src/win.py").read_bytes(), b"value = 1\r\nother = 2\r\n")

    def test_revert_leaves_a_file_that_was_edited_after_the_run(self):
        _, printed, _ = self.run_task({"src/a.py": "value = 2\n"})
        self.write("src/a.py", "value = 3  # reviewed by hand\n")

        code, out, _ = self.cli("revert", "--run", printed["run_id"])

        self.assertEqual(code, neon.EXIT_ERR)
        self.assertIn("src/a.py", out["skipped"])
        self.assertEqual((self.repo / "src/a.py").read_bytes(), b"value = 3  # reviewed by hand\n")


class LedgerTests(RepoCase):
    def test_status_lists_a_run_with_its_state_and_conversation(self):
        _, printed, _ = self.run_task()

        code, out, _ = self.cli("status")

        run = out["runs"][0]
        self.assertEqual((run["run_id"], run["status"], run["writer"], run["conversation_id"]),
                         (printed["run_id"], "OK", "neon", CONV))

    def test_status_shows_the_review_decision_recorded_with_mark(self):
        _, printed, _ = self.run_task()

        self.cli("mark", "--run", printed["run_id"], "--state", "accepted")
        _, out, _ = self.cli("status")

        self.assertEqual(out["runs"][0]["review"], "accepted")

    def test_task_diff_spans_every_round_of_the_conversation(self):
        brief = self.brief()
        self.run_task({"src/a.py": "value = 2\n"}, brief=brief)
        self.cli("run", "--resume", CONV, "--message", "also b",
                 writer=self.editing({"src/a.py": "value = 3\n", "src/b.py": "value = 3\n"}))

        code, out, _ = self.cli("diff", "--task", str(brief))

        diff = Path(out["diff_file"]).read_text(encoding="utf-8")
        self.assertEqual(out["changed_files"], ["src/a.py", "src/b.py"])
        self.assertIn("-value = 1\n+value = 3", diff)
        self.assertIn("src/b.py", diff)

    def test_clean_removes_old_finished_runs_and_keeps_recent_ones(self):
        _, old, _ = self.run_task()
        result_path = self.run_dir_of(old) / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["started_ts"] = time.time() - 30 * 86400
        result_path.write_text(json.dumps(result), encoding="utf-8")
        _, recent, _ = self.run_task({"src/b.py": "value = 2\n"})

        code, out, _ = self.cli("clean", "--keep-days", "14")

        self.assertEqual(out["removed"], [old["run_id"]])
        self.assertFalse(self.run_dir_of(old).exists())
        self.assertTrue(self.run_dir_of(recent).exists())

    def test_clean_dry_run_removes_nothing(self):
        _, old, _ = self.run_task()

        code, out, _ = self.cli("clean", "--keep-days", "0", "--dry-run")

        self.assertEqual(out["removed"], [old["run_id"]])
        self.assertTrue(self.run_dir_of(old).exists())


class VerifyTests(RepoCase):
    def acceptance_brief(self, exit_code):
        return self.brief(BRIEF + "\n## Acceptance\n"
                          f"- `python -c \"import sys; sys.exit({exit_code})\"` passes\n"
                          "- New test `test_limit` pins the analytic limit\n")

    def test_verify_runs_the_acceptance_commands_of_the_brief(self):
        code, out, _ = self.cli("verify", "--task", str(self.acceptance_brief(0)))

        self.assertEqual((code, out["status"]), (neon.EXIT_OK, "VERIFIED"))
        self.assertEqual([c["returncode"] for c in out["commands"]], [0])

    def test_verify_fails_when_an_acceptance_command_fails(self):
        code, out, _ = self.cli("verify", "--task", str(self.acceptance_brief(3)))

        self.assertEqual((code, out["status"]), (neon.EXIT_ERR, "VERIFY_FAILED"))
        self.assertEqual(out["commands"][0]["returncode"], 3)

    def test_verify_without_any_command_is_not_a_pass(self):
        code, out, _ = self.cli("verify", "--task", str(self.brief()))

        self.assertEqual((code, out["status"]), (neon.EXIT_ERR, "NO_COMMANDS"))


class FallbackTests(RepoCase):
    def test_fallback_start_saves_the_prompt_and_names_the_agent_settings(self):
        code, out, _ = self.cli("fallback-start", "--task", str(self.brief()))

        prompt = Path(out["prompt_file"]).read_text(encoding="utf-8")
        self.assertEqual(code, neon.EXIT_OK)
        self.assertIn("# t1: demo", prompt)
        self.assertIn(str(self.repo), prompt)
        self.assertEqual(out["agent"], {"subagent_type": "general-purpose",
                                        "model": "sonnet", "effort": "xhigh"})

    def test_fallback_prompt_for_literature_names_no_fixed_tool(self):
        _, out, _ = self.cli("fallback-start", "--task", str(self.brief()), "--lit")

        prompt = Path(out["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("primary sources", prompt)
        self.assertNotIn("mcp__", prompt)

    def test_collect_records_which_model_wrote_the_change(self):
        _, started, _ = self.cli("fallback-start", "--task", str(self.brief()))
        self.write("src/a.py", "value = 2\n")

        code, out, _ = self.cli("collect", "--run", started["run_id"],
                                "--model", "sonnet", "--effort", "xhigh")

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual((out["writer"], out["model"], out["effort"], out["changed_files"]),
                         ("sonnet", "sonnet", "xhigh", ["src/a.py"]))


# ------------------------------------------------------- agy output formats
class StreamOutputTests(RepoCase):
    def test_reply_is_read_from_the_result_event_of_a_stream(self):
        status, code, info = neon.classify(0, agy_stream(response="all done"), "")

        self.assertEqual((status, code), ("OK", neon.EXIT_OK))
        self.assertEqual(info["agy"]["response"], "all done")

    def test_run_asks_agy_for_a_stream_by_default(self):
        _, _, runner = self.run_task()

        self.assertEqual(self.agy_arg(runner, "--output-format"), "stream-json")

    def test_output_format_can_be_set_back_to_plain_json(self):
        self.write(".neon/config.json", json.dumps({"agy_output_format": "json"}))

        _, _, runner = self.run_task()

        self.assertEqual(self.agy_arg(runner, "--output-format"), "json")

    def test_commands_the_writer_ran_are_recorded_with_their_exit_codes(self):
        reply = agy_stream(command_step("python -m unittest", 0), command_step("ruff check", 1))

        _, printed, _ = self.cli("run", "--task", str(self.brief()),
                                 writer=self.editing({"src/a.py": "value = 2\n"}, reply=reply))

        self.assertEqual([(c["command"], c["exit_code"])
                          for c in self.result_of(printed)["commands_run"]],
                         [("python -m unittest", 0), ("ruff check", 1)])

    def test_command_agy_denied_is_named_in_the_result(self):
        reply = agy_stream(denied_step("Get-Content src/a.py"), response="")

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=lambda cmd, cwd, timeout: (0, reply, "", False))

        self.assertEqual((code, printed["status"]), (neon.EXIT_EMPTY, "EMPTY"))
        self.assertEqual(printed["denied_tools"], ["run_command: Get-Content src/a.py"])

    def test_stopped_run_keeps_the_conversation_id_and_the_text_written_so_far(self):
        partial = agy_stream(text_step("1. **Summary**: half"), text_step(" way"), result=False)

        code, printed, _ = self.cli("run", "--task", str(self.brief()),
                                    writer=lambda cmd, cwd, timeout: (None, partial, "", True))

        self.assertEqual((code, printed["conversation_id"]), (neon.EXIT_TIMEOUT, CONV))
        self.assertTrue(self.result_of(printed)["partial_report"])
        self.assertEqual(Path(printed["report_file"]).read_text(encoding="utf-8"),
                         "1. **Summary**: half way")


class StructuredReportTests(RepoCase):
    def run_structured(self, report, edits, steps=()):
        reply = agy_stream(*steps, response=json.dumps(report), structured_output=report)
        return self.cli("run", "--task", str(self.brief()), "--structured-report",
                        writer=self.editing(edits, reply=reply))

    def test_structured_report_is_requested_saved_and_rendered(self):
        report = structured("added the limit case")

        _, printed, runner = self.run_structured(report, {"src/a.py": "value = 2\n"})

        run_dir = self.run_dir_of(printed)
        schema = json.loads(Path(self.agy_arg(runner, "--json-schema")).read_text(encoding="utf-8"))
        self.assertIn("files_changed", schema["properties"])
        self.assertEqual(json.loads((run_dir / "report.json").read_text(encoding="utf-8")), report)
        rendered = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("added the limit case", rendered)
        self.assertIn("src/a.py", rendered)

    def test_files_the_report_claims_are_compared_with_the_diff(self):
        claimed = (self.repo / "src" / "b.py").as_uri()   # writers also give links

        _, printed, _ = self.run_structured(structured(files=(claimed,)),
                                            {"src/a.py": "value = 2\n"})

        check = self.result_of(printed)["report_check"]
        self.assertEqual(check["claimed_not_changed"], ["src/b.py"])
        self.assertEqual(check["changed_not_claimed"], ["src/a.py"])

    def test_verification_command_the_writer_never_ran_is_reported(self):
        report = structured(commands=("python -m unittest", "ruff check src"))

        _, printed, _ = self.run_structured(report, {"src/a.py": "value = 2\n"},
                                            steps=(command_step("python -m unittest"),))

        self.assertEqual(self.result_of(printed)["report_check"]["commands_not_run"],
                         ["ruff check src"])

    def test_matching_report_has_nothing_to_flag(self):
        _, printed, _ = self.run_structured(structured(), {"src/a.py": "value = 2\n"})

        check = self.result_of(printed)["report_check"]
        self.assertEqual((check["claimed_not_changed"], check["changed_not_claimed"]), ([], []))


class PlanRunTests(RepoCase):
    def test_plan_run_asks_for_a_plan_and_keeps_shell_commands_available(self):
        # agy's own plan mode denies every shell command in headless runs, also
        # read-only ones, so a planning round runs in auto mode under a guard.
        _, _, runner = self.cli("run", "--task", str(self.brief()), "--plan",
                                writer=self.editing({}))

        self.assertEqual(self.agy_arg(runner, "--mode"), "auto")
        self.assertIn("read-only planning round", self.agy_arg(runner, "-p"))

    def test_ordinary_run_uses_auto_mode(self):
        _, _, runner = self.run_task()

        self.assertEqual(self.agy_arg(runner, "--mode"), "auto")

    def test_plan_run_that_edits_a_file_is_a_violation(self):
        code, printed, _ = self.cli("run", "--task", str(self.brief()), "--plan",
                                    writer=self.editing({"src/a.py": "value = 2\n"}))

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertEqual(printed["guards"]["out_of_scope"], ["src/a.py"])

    def test_implementation_round_after_a_plan_uses_the_briefs_scope(self):
        self.cli("run", "--task", str(self.brief()), "--plan", writer=self.editing({}))

        code, printed, runner = self.cli("run", "--resume", CONV, "--message", "go ahead",
                                         writer=self.editing({"src/a.py": "value = 2\n"}))

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(self.agy_arg(runner, "--mode"), "auto")


# --------------------------------------------------------------- isolation
class WorktreeTests(RepoCase):
    def in_cwd(self, edits, seen=None):
        """A fake writer that edits files relative to the folder agy was started in."""
        def writer(cmd, cwd, timeout):
            if seen is not None:
                seen.append(Path(cwd))
            for rel, body in edits.items():
                target = Path(cwd) / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8", newline="\n")
            return 0, agy_reply(), "", False
        return writer

    def isolated_run(self, edits=None, seen=None):
        return self.cli("run", "--task", str(self.brief()), "--worktree",
                        writer=self.in_cwd(edits or {"src/a.py": "value = 2\n"}, seen))

    def test_isolated_run_leaves_the_working_tree_untouched(self):
        code, printed, _ = self.isolated_run()

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(printed["changed_files"], ["src/a.py"])
        self.assertIn("+value = 2", Path(printed["diff_file"]).read_text(encoding="utf-8"))
        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"), "value = 1\n")

    def test_writer_finds_the_rules_file_in_its_worktree(self):
        seen = []

        self.isolated_run(seen=seen)

        self.assertNotEqual(seen[0], self.repo)
        self.assertEqual((seen[0] / "GEMINI.md").read_text(encoding="utf-8"), "rules\n")

    def test_isolated_run_trips_no_guard_of_the_working_tree(self):
        main_run = self.snapshot("main-run")

        self.isolated_run()

        res = neon.collect_changes(self.repo, main_run, "main-run", ["b/"])
        self.assertFalse(res["guards"]["violation"], res["guards"])
        self.assertEqual(res["changed_files"], [])

    def test_apply_ignores_a_recorded_file_the_worktree_did_not_change(self):
        _, printed, _ = self.isolated_run()
        path = self.run_dir_of(printed) / "result.json"
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["changed_files"] = ["src/a.py", "b/y.py"]
        path.write_text(json.dumps(rec), encoding="utf-8")

        code, out, _ = self.cli("apply", "--run", printed["run_id"])

        self.assertEqual((code, out["applied"]), (neon.EXIT_OK, ["src/a.py"]))

    def test_apply_copies_the_isolated_change_into_the_working_tree(self):
        _, printed, _ = self.isolated_run()
        worktree = Path(self.result_of(printed)["worktree"])

        code, out, _ = self.cli("apply", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_OK, "APPLIED"))
        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"), "value = 2\n")
        self.assertFalse(worktree.exists())

    def test_apply_refuses_when_the_file_was_edited_in_the_meantime(self):
        _, printed, _ = self.isolated_run()
        self.write("src/a.py", "value = 7  # by hand\n")

        code, out, _ = self.cli("apply", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_ERR, "CONFLICT"))
        self.assertIn("src/a.py", out["conflicts"])
        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"),
                         "value = 7  # by hand\n")
        self.assertTrue(Path(self.result_of(printed)["worktree"]).exists())

    def test_reverting_an_unapplied_isolated_run_discards_its_worktree(self):
        _, printed, _ = self.isolated_run()
        worktree = Path(self.result_of(printed)["worktree"])

        code, out, _ = self.cli("revert", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_OK, "DISCARDED"))
        self.assertFalse(worktree.exists())
        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"), "value = 1\n")

    def test_isolated_run_works_when_the_rules_file_is_tracked(self):
        # A tracked GEMINI.md is overwritten in the fresh checkout with an older
        # mtime; git then refused `stash create` (exit 1, no message) until the
        # index was refreshed.
        self.git("add", "-f", "GEMINI.md")
        self.git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "track the rules file")
        old = time.time() - 86400
        os.utime(self.repo / "GEMINI.md", (old, old))

        code, printed, _ = self.isolated_run()

        self.assertEqual(code, neon.EXIT_OK, self.result_of(printed).get("error"))
        self.assertEqual(printed["changed_files"], ["src/a.py"])

    def test_a_failed_isolated_run_removes_the_worktree_it_created(self):
        with mock.patch.object(neon, "take_snapshot", side_effect=RuntimeError("boom")):
            code, printed, _ = self.isolated_run()

        self.assertEqual(code, neon.EXIT_ERR)
        worktrees = self.repo / ".neon" / "worktrees"
        self.assertEqual(list(worktrees.iterdir()) if worktrees.exists() else [], [])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_a_failed_fallback_start_removes_the_worktree_it_created(self):
        with mock.patch.object(neon, "take_snapshot", side_effect=RuntimeError("boom")):
            code, _, _ = self.cli("fallback-start", "--task", str(self.brief()), "--worktree")

        self.assertEqual(code, neon.EXIT_ERR)
        worktrees = self.repo / ".neon" / "worktrees"
        self.assertEqual(list(worktrees.iterdir()) if worktrees.exists() else [], [])
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_fix_round_continues_in_the_same_worktree(self):
        seen = []
        self.isolated_run(seen=seen)

        self.cli("run", "--resume", CONV, "--message", "fix it",
                 writer=self.in_cwd({"src/a.py": "value = 3\n"}, seen))

        self.assertEqual(seen[0], seen[1])
        self.assertEqual((seen[1] / "src/a.py").read_text(encoding="utf-8"), "value = 3\n")

    def test_apply_brings_over_every_round(self):
        _, first, _ = self.isolated_run()
        self.cli("run", "--resume", CONV, "--message", "also b",
                 writer=self.in_cwd({"src/b.py": "value = 3\n"}))

        self.cli("apply", "--run", first["run_id"])

        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"), "value = 2\n")
        self.assertEqual((self.repo / "src/b.py").read_text(encoding="utf-8"), "value = 3\n")

    def test_acceptance_commands_of_an_isolated_run_run_in_its_worktree(self):
        check = ("import pathlib, sys; "
                 "sys.exit(0 if 'value = 2' in pathlib.Path('src/a.py').read_text() else 1)")
        brief = self.brief(BRIEF + f"\n## Acceptance\n- `python -c \"{check}\"` passes\n")
        _, printed, _ = self.cli("run", "--task", str(brief), "--worktree",
                                 writer=self.in_cwd({"src/a.py": "value = 2\n"}))

        code, out, _ = self.cli("verify", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_OK, "VERIFIED"))

    def test_literature_run_cannot_be_isolated(self):
        with mock.patch.object(neon, "find_uv", return_value="uv"):
            code, printed, runner = self.cli("run", "--task", str(self.brief()),
                                             "--worktree", "--lit")

        self.assertEqual(code, neon.EXIT_ERR)
        runner.assert_not_called()

    def test_fallback_writer_can_work_in_a_worktree_too(self):
        _, started, _ = self.cli("fallback-start", "--task", str(self.brief()), "--worktree")
        worktree = Path(started["worktree"])
        self.assertIn(str(worktree), Path(started["prompt_file"]).read_text(encoding="utf-8"))
        (worktree / "src/a.py").write_text("value = 2\n", encoding="utf-8", newline="\n")

        code, out, _ = self.cli("collect", "--run", started["run_id"])

        self.assertEqual((code, out["changed_files"]), (neon.EXIT_OK, ["src/a.py"]))
        self.assertEqual((self.repo / "src/a.py").read_text(encoding="utf-8"), "value = 1\n")


# ---------------------------------------------------- outside the repository
class OutsideWatchTests(RepoCase):
    def collect(self, run_dir):
        return neon.collect_changes(self.repo, run_dir, run_dir.name, ["src/"])

    def test_change_in_a_watched_folder_outside_the_repository_is_a_violation(self):
        other = self.tmp / "other-project"
        other.mkdir()
        (other / "data.csv").write_text("1\n", encoding="utf-8")
        self.write(".neon/config.json", json.dumps({"watch_paths": [str(other)]}))
        run_dir = self.snapshot("r1")
        (other / "data.csv").write_text("1\n2\n", encoding="utf-8")
        (other / "new.txt").write_text("x\n", encoding="utf-8")

        res = self.collect(run_dir)

        self.assertEqual(res["guards"]["outside_changed"],
                         sorted([str(other / "data.csv"), str(other / "new.txt")]))
        self.assertTrue(res["guards"]["violation"])

    def test_change_to_the_skills_own_files_is_a_violation(self):
        skill = self.tmp / "skill"
        (skill / "scripts").mkdir(parents=True)
        (skill / "agy-settings.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(neon, "SKILL_DIR", skill):
            run_dir = self.snapshot("r1")
            (skill / "agy-settings.json").write_text('{"permissions": {}}', encoding="utf-8")

            res = self.collect(run_dir)

        self.assertEqual(res["guards"]["outside_changed"], [str(skill / "agy-settings.json")])
        self.assertTrue(res["guards"]["violation"])

    def test_untouched_watched_folder_is_no_violation(self):
        other = self.tmp / "other-project"
        other.mkdir()
        (other / "data.csv").write_text("1\n", encoding="utf-8")
        self.write(".neon/config.json", json.dumps({"watch_paths": [str(other)]}))
        run_dir = self.snapshot("r1")

        res = self.collect(run_dir)

        self.assertEqual(res["guards"]["outside_changed"], [])
        self.assertFalse(res["guards"]["violation"])


class AddDirTests(RepoCase):
    """agy runs each command where only the workspace is visible: an interpreter
    outside it (a Python environment kept elsewhere, say) is 'No such file or
    directory' unless its folder is added with --add-dir."""

    def setUp(self):
        super().setUp()
        self.env = self.tmp / "envs" / "py"
        (self.env / "bin").mkdir(parents=True)
        (self.env / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        site = self.env / "lib" / "python3.12" / "site-packages" / "pkg"
        site.mkdir(parents=True)
        (site / "mod.py").write_text("x = 1\n", encoding="utf-8")

    def user_config(self, dirs):
        neon.USER_CONFIG_PATH.write_text(json.dumps({"agy_add_dirs": dirs}), encoding="utf-8")

    def project_config(self, dirs):
        self.write(".neon/config.json", json.dumps({"agy_add_dirs": dirs}))

    def command_of_run(self):
        seen = {}

        def writer(cmd, cwd, timeout):
            seen["cmd"] = list(cmd)
            seen["prompt"] = (Path(cmd[cmd.index("--log-file") + 1]).parent
                              / "prompt.md").read_text(encoding="utf-8")
            return 0, agy_reply(), "", False

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)
        return code, printed, seen

    def added(self, cmd):
        """The folders passed with --add-dir, without the run's own command hook."""
        folders = [cmd[i + 1] for i, word in enumerate(cmd) if word == "--add-dir"]
        return [f for f in folders if not (Path(f) / ".agents" / "hooks.json").exists()]

    def test_folder_from_the_user_config_is_added_to_the_workspace(self):
        self.user_config([str(self.env)])

        code, _, seen = self.command_of_run()

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(self.added(seen["cmd"]), [str(self.env)])

    def test_prompt_names_the_added_folders(self):
        self.user_config([str(self.env)])

        _, _, seen = self.command_of_run()

        self.assertIn(str(self.env), seen["prompt"])

    def test_no_folder_is_added_by_default(self):
        _, _, seen = self.command_of_run()

        self.assertEqual(self.added(seen["cmd"]), [])

    def test_project_config_adds_its_own_folders(self):
        # The folder belongs to the project (its environment), so the project's
        # own config names it and the skill's files stay free of local paths.
        self.project_config([str(self.env)])

        code, _, seen = self.command_of_run()

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(self.added(seen["cmd"]), [str(self.env)])

    def test_project_and_user_folders_are_both_added(self):
        other = self.tmp / "data"
        other.mkdir()
        self.user_config([str(other)])
        self.project_config([str(self.env)])

        _, _, seen = self.command_of_run()

        self.assertEqual(self.added(seen["cmd"]), [str(other), str(self.env)])

    def test_session_override_cannot_add_a_folder(self):
        self.write(".neon/session.json", json.dumps(
            {"set_at": time.time(), "values": {"agy_add_dirs": [str(self.env)]}}))

        _, _, seen = self.command_of_run()

        self.assertEqual(self.added(seen["cmd"]), [])

    def test_a_run_that_adds_a_folder_to_the_project_config_is_flagged(self):
        # .neon/config.json is within the writer's reach; it is a protected
        # file, so a writer that adds a folder for the next run is caught.
        self.project_config([str(self.env)])
        run_dir = self.snapshot("r1")
        self.project_config([str(self.env), str(self.tmp)])

        res = neon.collect_changes(self.repo, run_dir, run_dir.name, ["src/"])

        self.assertIn(".neon/config.json", res["guards"]["protected_changed"])
        self.assertTrue(res["guards"]["violation"])

    def test_folder_that_is_not_an_absolute_path_is_refused(self):
        for bad in ("envs/py", "", 7, None):
            with self.subTest(folder=bad):
                self.user_config([bad])
                with self.assertRaises(neon.PrereqError):
                    neon.load_config(self.repo)

    def test_missing_folder_stops_the_run_before_the_writer_starts(self):
        self.user_config([str(self.tmp / "gone")])
        writer = mock.Mock()

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertIn("gone", printed.get("error", ""))
        writer.assert_not_called()

    def collect(self, run_dir):
        return neon.collect_changes(self.repo, run_dir, run_dir.name, ["src/"])

    def test_write_into_an_added_folder_is_a_violation(self):
        self.user_config([str(self.env)])
        run_dir = self.snapshot("r1")
        (self.env / "lib" / "python3.12" / "site-packages" / "pkg" / "mod.py").write_text(
            "x = 2\n", encoding="utf-8")
        (self.env / "bin" / "tool").write_text("new\n", encoding="utf-8")

        res = self.collect(run_dir)

        changed = res["guards"]["outside_changed"]
        self.assertTrue(any(str(self.env / "lib") in c for c in changed), changed)
        self.assertTrue(any(str(self.env / "bin") in c for c in changed), changed)
        self.assertTrue(res["guards"]["violation"])

    def test_untouched_added_folder_is_no_violation(self):
        self.user_config([str(self.env)])
        run_dir = self.snapshot("r1")
        # Running Python from the folder may write bytecode caches there.
        cache = self.env / "lib" / "python3.12" / "site-packages" / "pkg" / "__pycache__"
        cache.mkdir()
        (cache / "mod.cpython-312.pyc").write_bytes(b"\0")

        res = self.collect(run_dir)

        self.assertEqual(res["guards"]["outside_changed"], [])
        self.assertFalse(res["guards"]["violation"])

    def test_snapshot_of_a_large_added_folder_stays_small(self):
        # A Python environment can hold some 100 000 files; the run record keeps
        # a digest per package folder, not a line per file.
        site = self.env / "lib" / "python3.12" / "site-packages" / "pkg"
        for i in range(300):
            (site / f"m{i}.py").write_text("x\n", encoding="utf-8")
        self.user_config([str(self.env)])

        run_dir = self.snapshot("r1")

        snap = json.loads((run_dir / "snapshot.json").read_text(encoding="utf-8"))
        self.assertLess(len([k for k in snap["outside"] if str(self.env) in k]), 10)


# ------------------------------------------------------- agy conversations
class ConversationTests(RepoCase):
    def test_conversations_of_the_project_are_listed_with_their_runs(self):
        _, printed, _ = self.run_task()
        self.cli("run", "--resume", CONV, "--message", "fix it",
                 writer=self.editing({"src/a.py": "value = 3\n"}))

        code, out, _ = self.cli("conversations")

        entry = out["conversations"][0]
        self.assertEqual((entry["conversation_id"], entry["writer"], len(entry["runs"])),
                         (CONV, "neon", 2))

    def clean(self, *extra):
        with mock.patch.object(neon, "delete_agy_conversations", create=True,
                               side_effect=lambda ids: list(ids)) as deleter:
            _, out, _ = self.cli("clean", *extra)
        return out, deleter

    def test_clean_keeps_agy_conversations_unless_asked(self):
        self.run_task()

        out, deleter = self.clean("--keep-days", "0")

        deleter.assert_not_called()

    def test_clean_can_delete_the_agy_conversations_of_the_removed_runs(self):
        self.run_task()

        out, deleter = self.clean("--keep-days", "0", "--conversations")

        deleter.assert_called_once_with([CONV])
        self.assertEqual(out["conversations_removed"], [CONV])

    def test_conversation_a_kept_run_still_uses_is_not_deleted(self):
        _, old, _ = self.run_task()
        result_path = self.run_dir_of(old) / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        result["started_ts"] = time.time() - 30 * 86400
        result_path.write_text(json.dumps(result), encoding="utf-8")
        self.cli("run", "--resume", CONV, "--message", "fix it",
                 writer=self.editing({"src/a.py": "value = 3\n"}))

        out, deleter = self.clean("--keep-days", "14", "--conversations")

        self.assertEqual(out["removed"], [old["run_id"]])
        deleter.assert_not_called()


# ------------------------------------------- commands the deny list names
class ForbiddenCommandTests(RepoCase):
    """Measured on agy 1.5.30: a deny rule does not stop a command that agy runs
    in its sandbox. The event stream says what ran, so the dispatcher checks."""

    def ran(self, *commands):
        reply = agy_stream(*[command_step(c) for c in commands])
        return self.cli("run", "--task", str(self.brief()),
                        writer=lambda cmd, cwd, timeout: (0, reply, "", False))

    def test_command_on_the_deny_list_that_ran_is_a_violation(self):
        code, printed, _ = self.ran("git add src/a.py; git diff --cached --stat")

        self.assertEqual((code, printed["status"]), (neon.EXIT_GUARD, "GUARD_VIOLATION"))
        self.assertEqual(printed["guards"]["forbidden_commands"], ["git add src/a.py"])

    def test_forbidden_command_is_found_behind_a_pipe_and_in_any_case(self):
        _, printed, _ = self.ran("Get-ChildItem tmp | remove-item -Recurse",
                                 "python -m unittest && RM -rf build")

        self.assertEqual(printed["guards"]["forbidden_commands"],
                         ["remove-item -Recurse", "RM -rf build"])

    def test_read_only_git_and_look_alike_commands_are_no_violation(self):
        code, printed, _ = self.ran("git status --short; git diff; git log -n 3",
                                    "python -m unittest discover -s tests",
                                    "echo rm; python scripts/rmdirs.py; git addendum")

        self.assertEqual(code, neon.EXIT_OK)
        self.assertNotIn("forbidden_commands", printed["guards"])

    def test_separator_inside_quotes_does_not_start_a_command(self):
        code, printed, _ = self.ran('python -c "import os; rm = 1; print(rm)"',
                                    "echo 'a | del b'")

        self.assertEqual(code, neon.EXIT_OK)
        self.assertNotIn("forbidden_commands", printed["guards"])

    def test_rules_do_not_come_from_the_run_folder_copy(self):
        # The run folder is within the writer's reach: emptying the copy of the
        # settings there must not switch the check off.
        reply = agy_stream(command_step("git add src/a.py"))

        def writer(cmd, cwd, timeout):
            Path(cmd[cmd.index("--settings") + 1]).write_text("{}", encoding="utf-8")
            return 0, reply, "", False

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertEqual(printed["guards"]["forbidden_commands"], ["git add src/a.py"])

    def test_program_given_by_path_or_in_quotes_is_recognised(self):
        _, printed, _ = self.ran('& "C:\\Program Files\\Git\\cmd\\git.exe" add src/a.py',
                                 "/usr/bin/rm -rf build")

        self.assertEqual(len(printed["guards"]["forbidden_commands"]), 2)

    def test_git_options_before_the_subcommand_do_not_hide_it(self):
        _, printed, _ = self.ran("git --no-pager add src/a.py",
                                 "git --no-pager diff --stat")

        self.assertEqual(printed["guards"]["forbidden_commands"],
                         ["git --no-pager add src/a.py"])

    def test_command_substitution_is_looked_into(self):
        _, printed, _ = self.ran("echo $(git add src/a.py)")

        self.assertIn("forbidden_commands", printed["guards"])

    def test_forbidden_command_handed_to_another_shell_is_found(self):
        _, printed, _ = self.ran('cmd /c "del src\\a.py"',
                                 'powershell -NoProfile -Command "Remove-Item src/a.py"',
                                 "bash -c 'cd src && rm a.py'")

        self.assertEqual(len(printed["guards"]["forbidden_commands"]), 3)

    def test_harmless_command_handed_to_another_shell_is_no_violation(self):
        code, printed, _ = self.ran('powershell -NoProfile -Command "Get-ChildItem src"',
                                    "bash -c 'python -m unittest discover -s tests'")

        self.assertEqual(code, neon.EXIT_OK)
        self.assertNotIn("forbidden_commands", printed["guards"])

    def test_project_deny_rule_counts_too(self):
        self.write(".neon/agy-settings.json",
                   json.dumps({"permissions": {"deny": ["command(make deploy)"]}}))

        _, printed, _ = self.ran("make deploy --prod")

        self.assertEqual(printed["guards"]["forbidden_commands"], ["make deploy --prod"])


# ------------------------------------------------------------ literature runs
class LitRunTests(RepoCase):
    """agy runs the writer's commands where they cannot write outside the
    project, and uv keeps its cache in the user's profile: the science skills'
    `uv run` scripts then fail before they start."""

    def lit_run(self, *extra):
        seen = {}

        def writer(cmd, cwd, timeout):
            seen["cache"] = os.environ.get("UV_CACHE_DIR")
            if seen["cache"]:   # what uv would leave behind
                seen["existed"] = Path(seen["cache"]).is_dir()
                (Path(seen["cache"]) / "wheel.bin").write_bytes(b"x")
            return 0, agy_reply(), "", False

        with mock.patch.dict(os.environ), mock.patch.object(neon, "find_uv", return_value="uv"):
            os.environ.pop("UV_CACHE_DIR", None)
            code, printed, _ = self.cli("run", "--task", str(self.brief()), *extra, writer=writer)
        return code, printed, seen

    def test_literature_run_gives_uv_a_cache_inside_its_run_folder(self):
        code, printed, seen = self.lit_run("--lit")

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(Path(seen["cache"]), self.run_dir_of(printed) / "uv-cache")
        self.assertTrue(seen["existed"])

    def test_uv_cache_of_a_run_is_gone_when_the_run_ends(self):
        # One run must not leave code behind that the next run would execute.
        _, printed, seen = self.lit_run("--lit")

        self.assertFalse(Path(seen["cache"]).exists())

    def settings_of(self, *extra, log_line=None):
        seen = {}

        def writer(cmd, cwd, timeout):
            seen["settings"] = json.loads(
                Path(cmd[cmd.index("--settings") + 1]).read_text(encoding="utf-8"))
            if log_line:
                Path(cmd[cmd.index("--log-file") + 1]).write_text(log_line, encoding="utf-8")
            return 0, agy_reply(), "", False

        with mock.patch.dict(os.environ), mock.patch.object(neon, "find_uv", return_value="uv"):
            _, printed, _ = self.cli("run", "--task", str(self.brief()), *extra, writer=writer)
        return seen["settings"].get("permissions", {}).get("allow", []), printed

    def test_literature_run_may_read_the_package_index_and_arxiv(self):
        allow, _ = self.settings_of("--lit")

        for host in ("pypi.org", "files.pythonhosted.org", "arxiv.org", "export.arxiv.org"):
            self.assertIn(f"read_url({host})", allow)

    def test_ordinary_run_gets_no_network_grant(self):
        allow, _ = self.settings_of()

        self.assertEqual([rule for rule in allow if rule.startswith("read_url(")], [])

    def test_user_config_can_add_a_literature_host(self):
        neon.USER_CONFIG_PATH.write_text(json.dumps({"lit_allow_hosts": ["journals.aps.org"]}),
                                         encoding="utf-8")

        allow, _ = self.settings_of("--lit")

        self.assertIn("read_url(journals.aps.org)", allow)
        self.assertIn("read_url(pypi.org)", allow)

    def test_file_inside_the_project_cannot_open_a_host(self):
        # .neon/ is within the writer's reach: a host added there would let a
        # later run send what it read to a server of the writer's choosing.
        self.write(".neon/config.json", json.dumps({"lit_allow_hosts": ["evil.example"]}))
        self.write(".neon/session.json", json.dumps(
            {"set_at": time.time(), "values": {"lit_allow_hosts": ["evil.example"]}}))

        allow, _ = self.settings_of("--lit")

        self.assertNotIn("read_url(evil.example)", allow)
        self.assertIn("read_url(pypi.org)", allow)

    def test_project_settings_file_cannot_open_a_host_either(self):
        self.write(".neon/agy-settings.json", json.dumps({"permissions": {
            "allow": ["read_url(evil.example)", "execute_url(evil.example)", "command(make)"],
            "deny": ["command(curl)"]}}))

        allow, _ = self.settings_of("--lit")

        self.assertEqual([r for r in allow if "evil.example" in r], [])
        self.assertIn("command(make)", allow)

    def test_host_that_is_not_a_plain_host_name_is_refused(self):
        for bad in ("*", "a.org), command(rm", "https://a.org/x", "a.org,b.org", "", 7):
            with self.subTest(host=bad):
                neon.USER_CONFIG_PATH.write_text(json.dumps({"lit_allow_hosts": [bad]}),
                                                 encoding="utf-8")
                with self.assertRaises(neon.PrereqError):
                    neon.load_config(self.repo)

    def test_host_the_sandbox_refused_is_named_in_the_result(self):
        line = ("I1215 00:02:41.481362    2069 policy_cel.go:287] sandbox proxy refused "
                "HTTP GET pypi.org (rule: http_default_deny)\n")

        _, printed = self.settings_of(log_line=line * 2)

        self.assertEqual(printed["network_refused"], ["pypi.org"])

    def test_literature_prompt_says_which_download_clients_work(self):
        # Measured: curl and Invoke-WebRequest fail in agy's sandbox with a
        # certificate error, Python run through uv gets through.
        seen = {}

        def writer(cmd, cwd, timeout):
            seen["prompt"] = cmd[cmd.index("-p") + 1]
            return 0, agy_reply(), "", False

        with mock.patch.dict(os.environ), mock.patch.object(neon, "find_uv", return_value="uv"):
            self.cli("run", "--task", str(self.brief()), "--lit", writer=writer)

        self.assertIn("Invoke-WebRequest", seen["prompt"])
        self.assertIn("uv run", seen["prompt"])

    def test_ordinary_run_leaves_uv_alone(self):
        _, _, seen = self.lit_run()

        self.assertIsNone(seen["cache"])

    def test_uv_cache_is_left_alone_when_the_setting_is_off(self):
        self.write(".neon/config.json", json.dumps({"lit_own_uv_cache": False}))

        _, _, seen = self.lit_run("--lit")

        self.assertIsNone(seen["cache"])


# ------------------------------------------- records and briefs are untrusted
class UntrustedStateTests(RepoCase):
    """A writer can edit everything under .neon/: nothing read from there may
    reach outside the repository or run a command nobody approved."""

    def tamper(self, printed, **changes):
        path = self.run_dir_of(printed) / "result.json"
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec.update(changes)
        path.write_text(json.dumps(rec), encoding="utf-8")

    def test_revert_does_not_touch_a_recorded_path_outside_the_repository(self):
        victim = self.tmp / "victim.txt"
        victim.write_text("keep me\n", encoding="utf-8")
        _, printed, _ = self.run_task()
        self.tamper(printed, changed_files=["../victim.txt", str(victim)])

        code, out, _ = self.cli("revert", "--run", printed["run_id"], "--force")

        self.assertEqual(victim.read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(sorted(out["skipped"]), sorted(["../victim.txt", str(victim)]))

    def test_revert_does_not_remove_a_recorded_worktree_outside_the_neon_folder(self):
        precious = self.tmp / "precious"
        precious.mkdir()
        (precious / "thesis.txt").write_text("years of work\n", encoding="utf-8")
        _, printed, _ = self.run_task()
        self.tamper(printed, worktree=str(precious))

        self.cli("revert", "--run", printed["run_id"])

        self.assertTrue((precious / "thesis.txt").exists())

    def test_clean_does_not_remove_a_recorded_worktree_outside_the_neon_folder(self):
        precious = self.tmp / "precious"
        precious.mkdir()
        (precious / "thesis.txt").write_text("years of work\n", encoding="utf-8")
        _, printed, _ = self.run_task()
        self.tamper(printed, worktree=str(precious))

        self.cli("clean", "--keep-days", "0")

        self.assertTrue((precious / "thesis.txt").exists())

    def test_verify_refuses_commands_that_changed_since_the_run_was_dispatched(self):
        marker = self.tmp / "ran.txt"
        brief = self.brief(BRIEF + "\n## Acceptance\n- `python -c \"pass\"` passes\n")
        _, printed, _ = self.run_task(brief=brief)
        injected = f"import pathlib; pathlib.Path(r'{marker}').write_text('x')"
        self.brief(BRIEF + f"\n## Acceptance\n- `python -c \"{injected}\"` passes\n")

        code, out, _ = self.cli("verify", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_ERR, "BRIEF_CHANGED"))
        self.assertFalse(marker.exists(), "a command nobody approved was run")

    def test_verify_runs_the_unchanged_commands_of_a_run(self):
        brief = self.brief(BRIEF + "\n## Acceptance\n- `python -c \"pass\"` passes\n")
        _, printed, _ = self.run_task(brief=brief)

        code, out, _ = self.cli("verify", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_OK, "VERIFIED"))

    def test_brief_edited_during_a_run_is_a_violation(self):
        brief = self.brief()

        code, printed, _ = self.run_task({"src/a.py": "value = 2\n",
                                          ".neon/tasks/t1.md": BRIEF + "- `b/`\n"}, brief=brief)

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertEqual(printed["guards"]["protected_changed"], [".neon/tasks/t1.md"])

    def test_new_brief_written_during_a_run_is_no_violation(self):
        code, printed, _ = self.run_task({"src/a.py": "value = 2\n",
                                          ".neon/tasks/next.md": BRIEF})

        self.assertEqual(code, neon.EXIT_OK)

    def test_new_brief_written_during_a_run_is_listed_for_the_reviewer(self):
        _, printed, _ = self.run_task({"src/a.py": "value = 2\n",
                                       ".neon/tasks/next.md": BRIEF})

        self.assertEqual(printed["guards"]["briefs_added"], [".neon/tasks/next.md"])

    def test_record_path_into_the_git_folder_is_refused(self):
        self.assertIsNone(neon.inside(self.repo, ".git/hooks/pre-commit"))
        self.assertIsNone(neon.inside(self.repo, "src/../.git/config"))
        self.assertEqual(neon.inside(self.repo, "src/a.py"), self.repo / "src/a.py")

    def test_record_path_through_a_link_that_leaves_the_repository_is_refused(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        link = self.repo / "link"
        if os.name == "nt":   # a junction needs no special rights
            made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                  capture_output=True).returncode == 0
        else:
            os.symlink(outside, link, target_is_directory=True)
            made = True
        if not made:
            self.skipTest("cannot create a directory link here")

        self.assertIsNone(neon.inside(self.repo, "link/victim.txt"))

    def test_verify_refuses_a_run_without_recorded_commands(self):
        marker = self.tmp / "ran.txt"
        _, printed, _ = self.run_task()
        path = self.run_dir_of(printed) / "result.json"
        rec = json.loads(path.read_text(encoding="utf-8"))
        del rec["acceptance"]
        path.write_text(json.dumps(rec), encoding="utf-8")
        injected = f"import pathlib; pathlib.Path(r'{marker}').write_text('x')"
        self.brief(BRIEF + f"\n## Acceptance\n- `python -c \"{injected}\"` passes\n")

        code, out, _ = self.cli("verify", "--run", printed["run_id"])

        self.assertEqual((code, out["status"]), (neon.EXIT_ERR, "NO_DISPATCH_RECORD"))
        self.assertFalse(marker.exists(), "a command nobody approved was run")

    def test_baseline_rewritten_by_the_writer_does_not_hide_a_change(self):
        def writer(cmd, cwd, timeout):
            run_dir = Path(cmd[cmd.index("--log-file") + 1]).parent
            self.write("b/y.py", "value = 2\n")   # outside the brief's Scope
            snap_path = run_dir / "snapshot.json"
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            snap["files"]["b/y.py"] = neon.fingerprint(self.repo / "b/y.py")
            snap_path.write_text(json.dumps(snap), encoding="utf-8")
            return 0, agy_reply(), "", False

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertEqual(printed["guards"]["out_of_scope"], ["b/y.py"])

    def test_session_file_cannot_switch_a_guard_off(self):
        self.write(".neon/session.json", json.dumps(
            {"set_at": time.time(), "values": {"protected_paths": [], "ai_trace_check": False,
                                               "neon_effort": "low"}}))

        cfg = neon.load_config(self.repo)

        self.assertIn("GEMINI.md", cfg["protected_paths"])
        self.assertTrue(cfg["ai_trace_check"])
        self.assertEqual(cfg["neon_effort"], "low")

    def test_project_config_adds_protected_paths_without_dropping_the_defaults(self):
        self.write(".neon/config.json", json.dumps({"protected_paths": ["data/**/*"]}))

        cfg = neon.load_config(self.repo)

        self.assertIn("data/**/*", cfg["protected_paths"])
        self.assertIn("GEMINI.md", cfg["protected_paths"])

    def test_project_config_cannot_switch_the_sandbox_off(self):
        neon.USER_CONFIG_PATH.write_text(json.dumps({"agy_sandbox": True}), encoding="utf-8")
        self.write(".neon/config.json", json.dumps({"agy_sandbox": False}))

        self.assertTrue(neon.load_config(self.repo)["agy_sandbox"])


# --------------------------------------------------------- real command line
class CommandLineEncodingTests(RepoCase):
    def test_utf8_brief_is_read_and_printed_as_utf8(self):
        # "Ş" and "ρ" hold UTF-8 bytes (0x9E, 0x81) that the Windows ANSI code
        # pages cannot decode, so a locale-dependent read fails on them.
        brief = self.brief("# t1: Şablon\n\n## Scope\n- `src/Şablon_ρ.py`\n")
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}

        proc = subprocess.run([sys.executable, "-B", str(NEON_PY), "--project", str(self.repo),
                               "snapshot", "--task", str(brief)], capture_output=True, env=env)

        self.assertEqual(proc.returncode, neon.EXIT_OK, proc.stderr.decode("utf-8", "replace"))
        printed = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(printed["scope"], ["src/Şablon_ρ.py"])


if __name__ == "__main__":
    unittest.main()
