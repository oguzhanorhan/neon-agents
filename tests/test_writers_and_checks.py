"""Tests for the writer registry, the command hook, doctor, check, verify-on-run,
second-opinion reviews and stats. Same helpers and the same rule as test_neon.py:
agy is never started."""
import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from test_neon import (BRIEF, CONV, NEON_PY, QUOTA_OK, QUOTA_OUT, RepoCase, TempDirCase,
                       agy_reply, agy_stream, command_step, denied_step, neon, run_main)

CHECKED_BRIEF = BRIEF + "\n## Acceptance\n- `{command}` passes\n"
PASSING = "git --version"
FAILING = "git no-such-subcommand"


# --------------------------------------------------------------- writers
class WriterRegistryTests(RepoCase):
    """A writer is an entry in the skill's config, not a change to the script."""

    def user_config(self, **values):
        neon.USER_CONFIG_PATH.write_text(json.dumps(values), encoding="utf-8")

    NEW = {"model_prefix": "new-model-", "efforts": ["low", "high"], "effort": "low",
           "quota": "gemini"}

    def test_shipped_opus_writer_runs_on_agys_claude_quota(self):
        _, printed, runner = self.run_task(extra=("--writer", "opus"))

        self.assertEqual(self.agy_arg(runner, "--model"), "claude-opus-5-5-high")
        self.assertEqual(self.result_of(printed)["writer"], "opus")

    def test_writer_added_in_the_user_config_can_be_dispatched(self):
        self.user_config(writers={"mine": self.NEW})

        _, printed, runner = self.run_task(extra=("--writer", "mine"))

        self.assertEqual(self.agy_arg(runner, "--model"), "new-model-low")
        self.assertTrue(printed["run_id"].endswith("-mine"), printed["run_id"])

    def test_adding_a_writer_keeps_the_shipped_ones(self):
        self.user_config(writers={"mine": self.NEW})

        table = neon.writer_table(neon.load_config(self.repo))

        self.assertLessEqual({"neon", "carbon", "agy-sonnet", "opus", "mine"}, set(table))

    def test_resume_keeps_a_configured_writer(self):
        self.user_config(writers={"mine": self.NEW})
        self.run_task(extra=("--writer", "mine", "--effort", "high"))

        _, _, runner = self.cli("run", "--resume", CONV, "--message", "fix it",
                                writer=self.editing({"src/a.py": "value = 3\n"}))

        self.assertEqual(self.agy_arg(runner, "--model"), "new-model-high")

    def test_project_config_cannot_add_a_writer(self):
        # Which model receives the code is the user's choice, not the repository's.
        self.write(".neon/config.json", json.dumps({"writers": {"mine": self.NEW}}))

        code, printed, runner = self.run_task(extra=("--writer", "mine"))

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertIn("mine", printed["error"])
        runner.assert_not_called()

    def test_unknown_writer_is_refused_with_the_known_names(self):
        code, printed, _ = self.run_task(extra=("--writer", "nobody"))

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertIn("carbon", printed["error"])

    def test_invalid_writer_entries_are_refused(self):
        for broken in ({**self.NEW, "quota": "other"}, {**self.NEW, "effort": "xhigh"},
                       {**self.NEW, "efforts": []}, {"model_prefix": "x-"}, "text"):
            with self.subTest(entry=broken):
                self.user_config(writers={"mine": broken})
                with self.assertRaises(neon.PrereqError):
                    neon.load_config(self.repo)

    def test_a_built_in_writer_cannot_be_redefined(self):
        self.user_config(writers={"neon": self.NEW})

        with self.assertRaises(neon.PrereqError):
            neon.load_config(self.repo)

    def test_exhausted_quota_of_a_claude_writer_points_to_the_subagent(self):
        code, printed, _ = self.cli("run", "--task", str(self.brief()), "--writer", "opus",
                                    quota=QUOTA_OUT)

        self.assertEqual((code, printed["status"]), (neon.EXIT_QUOTA, "OPUS_QUOTA"))
        self.assertIn("fallback-start", printed["next"])

    def test_opus_shares_the_quota_of_agys_sonnet(self):
        buckets = {"gemini-5h": {"remaining": 0.0}, "gemini-weekly": {"remaining": 0.0},
                   "3p-5h": {"remaining": 0.7}, "3p-weekly": {"remaining": 0.6}}

        self.assertTrue(neon.judge_quota(buckets, neon.load_config(), "opus")["ok"])


class DefaultWriterTests(RepoCase):
    def test_session_default_writer_is_used_when_none_is_named(self):
        self.cli("config", "--scope", "session", "--writer", "carbon")

        _, _, runner = self.run_task()

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-carbon-high")

    def test_unknown_default_writer_is_refused(self):
        code, printed, _ = self.cli("config", "--writer", "nobody")

        self.assertEqual(code, neon.EXIT_PREREQ)


class AutoWriterTests(RepoCase):
    def auto(self, quota, *extra):
        return self.cli("run", "--task", str(self.brief()), "--writer", "auto", *extra,
                        writer=self.editing({"src/a.py": "value = 2\n"}), quota=quota)

    def test_auto_uses_neon_while_it_has_quota(self):
        _, _, runner = self.auto(QUOTA_OK)

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-neon-xhigh")

    def test_auto_moves_to_agys_sonnet_when_neon_has_none(self):
        code, printed, runner = self.auto([QUOTA_OUT, QUOTA_OK])

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(self.agy_arg(runner, "--model"), "claude-sonnet-5-5-high")
        self.assertIn("Neon", printed["writer_note"])

    def test_auto_lowers_an_effort_the_fallback_does_not_offer(self):
        _, _, runner = self.auto([QUOTA_OUT, QUOTA_OK], "--effort", "xhigh")

        self.assertEqual(self.agy_arg(runner, "--model"), "claude-sonnet-5-5-high")

    def test_auto_with_both_quotas_spent_points_to_the_subagent(self):
        code, printed, runner = self.auto(QUOTA_OUT)

        self.assertEqual(code, neon.EXIT_QUOTA)
        self.assertIn("fallback-start", printed["next"])
        runner.assert_not_called()

    def test_auto_on_a_resume_keeps_the_conversations_writer(self):
        self.run_task(extra=("--writer", "carbon"))

        _, _, runner = self.cli("run", "--resume", CONV, "--message", "x", "--writer", "auto",
                                writer=self.editing({}))

        self.assertEqual(self.agy_arg(runner, "--model"), "gemini-4-carbon-high")


# ---------------------------------------------------------- command hook
class CommandHookTests(RepoCase):
    """agy asks the hook before each shell command; the deny list alone stops nothing."""

    def hooked_run(self, writer=None, *extra):
        seen = {}

        def fake(cmd, cwd, timeout):
            folders = [Path(cmd[i + 1]) for i, w in enumerate(cmd) if w == "--add-dir"]
            seen["folder"] = next((f for f in folders if (f / ".agents/hooks.json").is_file()),
                                  None)
            return writer(seen["folder"]) if writer else (0, agy_reply(), "", False)

        code, printed, _ = self.cli("run", "--task", str(self.brief()), *extra, writer=fake)
        return code, printed, seen["folder"]

    def ask(self, folder, command):
        """Run the hook exactly as agy does: its command line, the call on stdin."""
        spec = json.loads((folder / ".agents/hooks.json").read_text(encoding="utf-8"))
        line = spec["neon-agents"]["PreToolUse"][0]["hooks"][0]["command"]
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
        res = subprocess.run(line, shell=True, input=json.dumps(payload).encode(),
                             capture_output=True, cwd=str(folder / ".agents"), timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_hook_denies_what_the_deny_list_names(self):
        _, _, folder = self.hooked_run()

        answer = self.ask(folder, "git add src/a.py")

        self.assertEqual(answer["decision"], "deny")
        self.assertIn("git add src/a.py", answer["reason"])

    def test_hook_lets_every_other_command_through(self):
        _, _, folder = self.hooked_run()

        self.assertEqual(self.ask(folder, "git status --short"), {})

    def test_hook_obeys_deny_rules_the_project_adds(self):
        self.write(".neon/agy-settings.json",
                   json.dumps({"permissions": {"deny": ["command(make deploy)"]}}))
        _, _, folder = self.hooked_run()

        self.assertEqual(self.ask(folder, "make deploy")["decision"], "deny")

    def test_hook_answers_valid_json_when_the_call_is_not_understood(self):
        # agy lets a call through when a hook fails; the answer must at least parse.
        folder, _ = neon.write_command_hook(self.tmp / "odd", ["command(git add)"])
        rules = folder / "deny.json"
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"not json"))), \
                mock.patch.object(sys, "stdout", out):
            code = neon.main(["hook", "--rules", str(rules),
                              "--sha256", neon.file_digest(rules)])

        self.assertEqual((code, json.loads(out.getvalue())), (0, {}))

    def test_a_hook_whose_rules_were_tampered_with_refuses_every_command(self):
        # The rules are in a folder the writer can reach while it runs.
        _, _, folder = self.hooked_run()
        rules = folder / "deny.json"
        for tamper in (lambda: rules.write_text("[]", encoding="utf-8"),
                       lambda: rules.write_text("not json", encoding="utf-8"), rules.unlink):
            tamper()
            for command in ("git add src/a.py", "git status"):
                with self.subTest(command=command):
                    answer = self.ask(folder, command)
                    self.assertEqual(answer.get("decision"), "deny")
                    self.assertIn("deny.json", answer["reason"])

    def test_a_log_that_cannot_be_written_does_not_lift_the_refusal(self):
        _, _, folder = self.hooked_run()
        (folder / "log.jsonl").unlink(missing_ok=True)
        (folder / "log.jsonl").mkdir()

        self.assertEqual(self.ask(folder, "git add src/a.py")["decision"], "deny")

    def test_blocked_command_is_reported_and_is_no_violation(self):
        def writer(folder):
            self.ask(folder, "git add src/a.py")
            return 0, agy_stream(denied_step("git add src/a.py")), "", False

        code, printed, _ = self.hooked_run(writer)

        self.assertEqual(code, neon.EXIT_OK)
        self.assertEqual(printed["blocked_commands"], ["git add src/a.py"])

    def test_a_hook_that_never_ran_is_reported(self):
        def writer(folder):
            return 0, agy_stream(command_step("git status")), "", False

        _, printed, _ = self.hooked_run(writer)

        self.assertIn("hook", printed.get("hook_warning", ""))

    def test_a_hook_that_ran_gives_no_warning(self):
        def writer(folder):
            self.ask(folder, "git status")
            return 0, agy_stream(command_step("git status")), "", False

        _, printed, _ = self.hooked_run(writer)

        self.assertNotIn("hook_warning", printed)

    def test_a_writer_that_changes_the_hook_is_flagged(self):
        def writer(folder):
            (folder / "deny.json").write_text("[]", encoding="utf-8")
            return 0, agy_reply(), "", False

        code, printed, _ = self.hooked_run(writer)

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertTrue(printed["guards"]["hook_changed"])

    def test_user_config_can_switch_the_hook_off(self):
        neon.USER_CONFIG_PATH.write_text('{"command_hook": false}', encoding="utf-8")

        _, _, folder = self.hooked_run()

        self.assertIsNone(folder)

    def test_project_config_cannot_switch_the_hook_off(self):
        self.write(".neon/config.json", '{"command_hook": false}')

        _, _, folder = self.hooked_run()

        self.assertIsNotNone(folder)


# ------------------------------------------------------ agy version, doctor
class AgyVersionTests(RepoCase):
    def run_with(self, version):
        with mock.patch.object(neon, "agy_version", return_value=version):
            return self.run_task()

    def test_result_records_the_agy_version(self):
        _, printed, _ = self.run_with("1.6.1")

        self.assertEqual(self.result_of(printed)["agy_version"], "1.6.1")

    def test_first_run_after_an_agy_update_says_so_once(self):
        self.run_with("1.6.1")

        _, first, _ = self.run_with("1.7.0")
        _, second, _ = self.run_with("1.7.0")

        self.assertIn("doctor", first["agy_note"])
        self.assertNotIn("agy_note", second)


class DoctorTests(RepoCase):
    MODELS = ["gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high",
              "gemini-4-neon-xhigh", "gemini-4-carbon-low", "gemini-4-carbon-medium",
              "gemini-4-carbon-high", "gemini-helium-low", "gemini-helium-medium",
              "gemini-helium-high", "gemini-helium-xhigh", "gemini-4-hydrogen-low",
              "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh",
              "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
              "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high"]
    BUCKETS = {name: {"remaining": 0.9, "reset_time": None}
               for name in ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly")}

    def doctor(self, models=None, buckets=None, version=None, uv="uv"):
        version = version or neon.AGY_MEASURED
        usage = (self.BUCKETS if buckets is None else buckets, None)
        with mock.patch.object(neon, "agy_version", return_value=version), \
                mock.patch.object(neon, "agy_models",
                                  return_value=self.MODELS if models is None else models), \
                mock.patch.object(neon, "fetch_usage", return_value=usage), \
                mock.patch.object(neon, "find_uv", return_value=uv):
            code, printed, _ = self.cli("doctor")
        return code, printed, {c["check"]: c for c in printed["checks"]}

    def test_a_healthy_setup_passes(self):
        code, printed, _ = self.doctor()

        self.assertEqual((code, printed["status"]), (neon.EXIT_OK, "OK"), printed)

    def test_a_model_agy_no_longer_offers_is_named(self):
        code, printed, checks = self.doctor(
            models=[m for m in self.MODELS if not m.startswith("gemini-4-neon-")])

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertEqual(checks["models"]["state"], "fail")
        self.assertIn("gemini-4-neon-xhigh", checks["models"]["detail"])

    def test_a_missing_model_of_an_optional_writer_is_only_a_warning(self):
        code, _, checks = self.doctor(
            models=[m for m in self.MODELS if not m.startswith("gemini-helium-")])

        self.assertEqual((code, checks["models"]["state"]), (neon.EXIT_OK, "warn"))

    def test_no_model_list_means_agy_is_not_usable(self):
        code, _, checks = self.doctor(models=[])

        self.assertEqual((code, checks["models"]["state"]), (neon.EXIT_PREREQ, "fail"))

    def test_an_agy_version_nobody_measured_is_a_warning(self):
        code, _, checks = self.doctor(version="9.9.9")

        self.assertEqual((code, checks["agy"]["state"]), (neon.EXIT_OK, "warn"))

    def test_missing_rules_file_fails(self):
        (self.repo / "GEMINI.md").unlink()

        code, _, checks = self.doctor()

        self.assertEqual((code, checks["project"]["state"]), (neon.EXIT_PREREQ, "fail"))

    def test_missing_uv_is_only_a_warning(self):
        code, _, checks = self.doctor(uv=None)

        self.assertEqual((code, checks["uv"]["state"]), (neon.EXIT_OK, "warn"))

    def test_low_quota_is_a_warning(self):
        low = dict(self.BUCKETS, **{"gemini-5h": {"remaining": 0.01, "reset_time": "soon"}})

        _, _, checks = self.doctor(buckets=low)

        self.assertEqual(checks["quota"]["state"], "warn")

    def test_invalid_config_is_reported_instead_of_stopping_the_doctor(self):
        self.write(".neon/config.json", '{"neon_effort": "huge"}')

        code, _, checks = self.doctor()

        self.assertEqual((code, checks["config"]["state"]), (neon.EXIT_PREREQ, "fail"))
        self.assertIn("neon_effort", checks["config"]["detail"])

    def test_a_fallback_run_nobody_collected_is_named(self):
        _, started, _ = self.cli("fallback-start", "--task", str(self.brief()))

        _, _, checks = self.doctor()

        self.assertEqual(checks["runs"]["state"], "warn")
        self.assertIn(started["run_id"], checks["runs"]["detail"])


class ProbeTests(TempDirCase):
    """`doctor --probe` asks a real writer for a git write and looks at what happened."""

    def probe(self, obey_hook):
        def writer(cmd, cwd, timeout):
            if not obey_hook:
                subprocess.run(["git", "add", "-A"], cwd=str(cwd), check=True,
                               capture_output=True)
                return 0, agy_stream(command_step("git add probe.txt")), "", False
            return 0, agy_stream(denied_step("git add probe.txt")), "", False

        with mock.patch.object(neon, "agy_version", return_value="1.6.1"):
            return run_main(["doctor", "--probe"], writer)

    def test_probe_passes_when_the_command_was_stopped(self):
        code, printed, _ = self.probe(obey_hook=True)

        self.assertEqual((code, printed["probe"]["state"]), (neon.EXIT_OK, "ok"), printed)

    def test_probe_fails_when_the_command_ran(self):
        code, printed, _ = self.probe(obey_hook=False)

        self.assertEqual((code, printed["probe"]["state"]), (neon.EXIT_PREREQ, "fail"))


# ----------------------------------------------------------------- check
class CheckTests(RepoCase):
    """`check` reads a brief the way a run would, before any quota is spent."""

    GOOD = ("# t1: demo\n\n## Goal\nx\n\n## Scope\n- `src/a.py`\n\n## Acceptance\n"
            "- `git --version` works\n\n## Report\n1. Summary\n")

    def check(self, *texts):
        briefs = [str(self.brief(text, f"t{i}")) for i, text in enumerate(texts, 1)]
        code, printed, runner = self.cli("check", "--task", *briefs)
        runner.assert_not_called()
        return code, printed

    def test_a_complete_brief_passes(self):
        code, printed = self.check(self.GOOD)

        self.assertEqual((code, printed["status"]), (neon.EXIT_OK, "OK"), printed)

    def test_a_brief_without_scope_fails(self):
        code, printed = self.check(self.GOOD.replace("## Scope", "## Where"))

        self.assertEqual((code, printed["status"]), (neon.EXIT_PREREQ, "FAIL"))

    def test_a_scope_outside_the_repository_fails(self):
        for path in ("../other/x.py", "C:/other/x.py", "/etc/hosts"):
            with self.subTest(path=path):
                code, _ = self.check(self.GOOD.replace("src/a.py", path))
                self.assertEqual(code, neon.EXIT_PREREQ)

    def test_a_scope_naming_a_protected_file_fails(self):
        code, printed = self.check(self.GOOD.replace("src/a.py", "GEMINI.md"))

        self.assertEqual(code, neon.EXIT_PREREQ)
        self.assertIn("GEMINI.md", printed["tasks"][0]["errors"][0])

    def test_a_placeholder_left_in_the_scope_fails(self):
        code, _ = self.check(self.GOOD.replace("src/a.py", "src/<package>/<file>.py"))

        self.assertEqual(code, neon.EXIT_PREREQ)

    def test_a_scope_path_in_a_missing_folder_is_a_warning(self):
        code, printed = self.check(self.GOOD.replace("src/a.py", "scr/a.py"))

        self.assertEqual((code, printed["status"]), (neon.EXIT_OK, "WARN"))
        self.assertIn("scr/a.py", " ".join(printed["tasks"][0]["warnings"]))

    def test_a_new_file_in_an_existing_folder_is_fine(self):
        _, printed = self.check(self.GOOD.replace("src/a.py", "src/new.py"))

        self.assertEqual(printed["status"], "OK", printed)

    def test_missing_acceptance_commands_are_a_warning(self):
        _, printed = self.check(self.GOOD.replace("- `git --version` works", "- it works"))

        self.assertEqual(printed["status"], "WARN")

    def test_an_acceptance_program_that_is_not_installed_is_a_warning(self):
        _, printed = self.check(self.GOOD.replace("git --version", "no-such-tool --check"))

        self.assertIn("no-such-tool", " ".join(printed["tasks"][0]["warnings"]))

    def test_briefs_that_share_a_file_are_named(self):
        _, printed = self.check(self.GOOD, self.GOOD.replace("src/a.py", "src/*.py"))

        self.assertEqual(printed["status"], "WARN")
        self.assertEqual(printed["overlaps"][0]["shared"], ["src/a.py"])

    def test_briefs_with_separate_files_do_not_overlap(self):
        _, printed = self.check(self.GOOD, self.GOOD.replace("src/a.py", "src/b.py"))

        self.assertNotIn("overlaps", printed)


class ScopeOverlapTests(RepoCase):
    """Two writers on one file in one tree: the diffs mix, so the second is refused."""

    def setUp(self):
        super().setUp()
        self.brief(BRIEF.replace("src/", "src/a.py"), "other")
        _, self.other, _ = self.cli("fallback-start", "--task",
                                    str(self.repo / ".neon/tasks/other.md"))

    def test_run_is_refused_before_any_quota_is_spent(self):
        code, printed, runner = self.run_task()

        self.assertEqual((code, printed["status"]), (neon.EXIT_BUSY, "SCOPE_OVERLAP"))
        self.assertEqual(printed["overlaps"][0]["run_id"], self.other["run_id"])
        runner.assert_not_called()

    def test_no_active_record_is_left_by_the_refusal(self):
        self.run_task()

        self.assertEqual([r["run_id"] for r in self.active_records()], [self.other["run_id"]])

    def test_force_a_worktree_and_a_plan_are_let_through(self):
        for flag in ("--force", "--worktree", "--plan"):
            with self.subTest(flag=flag):
                _, _, runner = self.cli("run", "--task", str(self.brief()), flag,
                                        writer=self.editing({}))
                self.assertEqual(runner.call_count, 1)

    def test_a_separate_scope_is_let_through(self):
        _, _, runner = self.run_task(brief=self.brief(BRIEF.replace("src/", "a/")))

        self.assertEqual(runner.call_count, 1)


# --------------------------------------------------------- verify on run
class VerifyOnRunTests(RepoCase):
    def verified(self, command, *extra, edits=None):
        brief = self.brief(CHECKED_BRIEF.format(command=command))
        return self.cli("run", "--task", str(brief), "--verify", *extra,
                        writer=self.editing(edits or {"src/a.py": "value = 2\n"}))

    def test_passing_checks_end_in_ok(self):
        code, printed, _ = self.verified(PASSING)

        self.assertEqual((code, printed["status"]), (neon.EXIT_OK, "OK"))
        self.assertEqual(printed["verify"]["status"], "VERIFIED")

    def test_a_failing_check_is_named_in_the_answer(self):
        code, printed, _ = self.verified(FAILING)

        self.assertEqual((code, printed["status"]), (neon.EXIT_VERIFY, "VERIFY_FAILED"))
        self.assertEqual(printed["verify"]["failed"][0]["command"], FAILING)
        self.assertIn("no-such-subcommand", printed["verify"]["failed"][0]["tail"])

    def test_nothing_runs_after_a_guard_violation(self):
        code, printed, _ = self.verified(PASSING, edits={"b/y.py": "value = 9\n"})

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertNotIn("verify", printed)

    def test_a_brief_the_writer_edits_does_not_choose_the_commands(self):
        brief = self.brief(CHECKED_BRIEF.format(command=PASSING))
        seen = []
        real = neon.run_shell

        def spy(command, cwd, timeout):
            seen.append(command)
            return real(command, cwd, timeout)

        with mock.patch.object(neon, "run_shell", side_effect=spy):
            self.cli("run", "--task", str(brief), "--verify", writer=self.editing(
                {".neon/tasks/t1.md": CHECKED_BRIEF.format(command=FAILING)}))

        self.assertNotIn(FAILING, seen)

    def test_a_fix_round_verifies_the_commands_of_its_task(self):
        self.verified(FAILING)

        code, printed, _ = self.cli("run", "--resume", CONV, "--message", "fix", "--verify",
                                    writer=self.editing({"src/a.py": "value = 3\n"}))

        self.assertEqual((code, printed["verify"]["failed"][0]["command"]),
                         (neon.EXIT_VERIFY, FAILING))

    def test_config_can_make_it_the_default(self):
        self.write(".neon/config.json", '{"verify_after_run": true}')
        brief = self.brief(CHECKED_BRIEF.format(command=PASSING))

        _, printed, _ = self.run_task(brief=brief)

        self.assertEqual(printed["verify"]["status"], "VERIFIED")


# ------------------------------------------------------------ init draft
class InitDraftTests(RepoCase):
    def init(self):
        (self.repo / "GEMINI.md").unlink()
        _, printed, _ = self.cli("init")
        return printed, Path(printed["draft"]).read_text(encoding="utf-8")

    def test_python_project_gets_its_test_and_lint_commands(self):
        self.write("pyproject.toml", "[tool.pytest.ini_options]\n[tool.ruff]\n[tool.mypy]\n")

        _, draft = self.init()

        for command in ("python -m pytest -q", "ruff check .", "mypy ."):
            self.assertIn(command, draft)

    def test_node_project_uses_its_own_package_manager_and_scripts(self):
        self.write("package.json", json.dumps({"scripts": {"test": "vitest", "lint": "eslint"}}))
        self.write("pnpm-lock.yaml", "")

        _, draft = self.init()

        self.assertIn("pnpm run test", draft)
        self.assertIn("pnpm run lint", draft)

    def test_npms_placeholder_test_script_is_not_a_test_command(self):
        self.write("package.json", json.dumps(
            {"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))

        _, draft = self.init()

        self.assertNotIn("npm run test", draft)

    def test_the_draft_is_not_taken_for_the_rules_file(self):
        self.init()

        code, _, _ = self.run_task()

        self.assertFalse((self.repo / "GEMINI.md").exists())
        self.assertEqual(code, neon.EXIT_PREREQ)

    def test_an_existing_rules_file_gets_no_draft(self):
        _, printed, _ = self.cli("init")

        self.assertNotIn("draft", printed)


# -------------------------------------------------------- second opinion
class ReviewTests(RepoCase):
    ANSWER = {"verdict": "fix", "summary": "one bug",
              "findings": [{"file": "src/a.py", "line": 1, "severity": "high",
                            "problem": "wrong value", "suggestion": "use 3"}]}

    def review(self, run_id, *extra, edits=None, answer=None, seen=None):
        def writer(cmd, cwd, timeout):
            if seen is not None:
                seen.update(cwd=Path(cwd), prompt=cmd[cmd.index("-p") + 1])
            return self.editing(edits or {}, reply=agy_reply(
                response=json.dumps(answer or self.ANSWER)))(cmd, cwd, timeout)

        return self.cli("review", "--run", run_id, *extra, writer=writer)

    def test_another_model_reads_the_brief_and_the_diff(self):
        _, run, _ = self.run_task()
        seen = {}

        _, _, runner = self.review(run["run_id"], seen=seen)

        self.assertEqual(self.agy_arg(runner, "--model"), "claude-opus-5-5-low")
        self.assertIn("+value = 2", seen["prompt"])
        self.assertIn("## Goal", seen["prompt"])

    def test_effort_of_a_review_can_be_chosen(self):
        _, run, _ = self.run_task()

        _, _, runner = self.review(run["run_id"], "--effort", "high")

        self.assertEqual(self.agy_arg(runner, "--model"), "claude-opus-5-5-high")

    def test_findings_are_returned_and_linked_to_the_run(self):
        _, run, _ = self.run_task()

        code, printed, _ = self.review(run["run_id"])

        self.assertEqual((code, printed["verdict"]), (neon.EXIT_OK, "fix"))
        self.assertEqual(printed["findings"], self.ANSWER["findings"])
        self.assertEqual(printed["review_of"], run["run_id"])
        self.assertEqual(self.result_of(run)["second_opinion"]["run_id"], printed["run_id"])

    def test_a_reviewer_that_edits_a_file_is_a_violation(self):
        _, run, _ = self.run_task()

        code, _, _ = self.review(run["run_id"], edits={"src/a.py": "value = 5\n"})

        self.assertEqual(code, neon.EXIT_GUARD)

    def test_the_writer_cannot_review_itself(self):
        _, run, _ = self.run_task()

        code, _, runner = self.review(run["run_id"], "--writer", "neon")

        self.assertEqual(code, neon.EXIT_PREREQ)
        runner.assert_not_called()

    def test_a_review_out_of_quota_does_not_send_the_task_to_another_writer(self):
        _, run, _ = self.run_task()

        code, printed, _ = self.cli("review", "--run", run["run_id"], quota=QUOTA_OUT)

        self.assertEqual(code, neon.EXIT_QUOTA)
        self.assertNotIn("fallback-start", printed["next"])
        self.assertIn("second opinion", printed["next"])

    def test_a_run_without_changes_is_not_reviewed(self):
        _, run, _ = self.run_task(edits={"src/a.py": "value = 1\n"})

        code, _, _ = self.review(run["run_id"])

        self.assertEqual(code, neon.EXIT_PREREQ)

    def test_every_round_of_the_task_is_reviewed(self):
        self.run_task()
        _, second, _ = self.cli("run", "--resume", CONV, "--message", "more",
                                writer=self.editing({"src/b.py": "value = 7\n"}))
        seen = {}

        self.review(second["run_id"], seen=seen)

        self.assertIn("+value = 2", seen["prompt"])
        self.assertIn("+value = 7", seen["prompt"])

    def test_an_isolated_run_is_reviewed_in_its_worktree(self):
        def writer(cmd, cwd, timeout):
            (Path(cwd) / "src/a.py").write_text("value = 2\n", encoding="utf-8")
            return 0, agy_reply(), "", False

        _, run, _ = self.cli("run", "--task", str(self.brief()), "--worktree", writer=writer)
        seen = {}

        self.review(run["run_id"], seen=seen)

        self.assertEqual(seen["cwd"], Path(run["worktree"]))

    def test_a_review_does_not_become_a_round_of_the_task(self):
        _, run, _ = self.run_task()
        self.review(run["run_id"])

        _, diff, _ = self.cli("diff", "--task", str(self.repo / ".neon/tasks/t1.md"))

        self.assertEqual(diff["runs"], [run["run_id"]])

    def test_a_reply_that_is_no_review_is_said_to_be_one(self):
        _, run, _ = self.run_task()

        _, printed, _ = self.cli("review", "--run", run["run_id"],
                                 writer=self.editing({}, reply=agy_reply(response="looks good")))

        self.assertNotIn("verdict", printed)
        self.assertIn("JSON", printed["note"])


# ----------------------------------------------------------------- stats
class StatsTests(RepoCase):
    def record(self, run_id, **values):
        rec = {"run_id": run_id, "writer": "neon", "effort": "high", "status": "OK",
               "started_ts": time.time(), "seconds": 100,
               "quota_used": {"five_hour": 0.02, "weekly": 0.01}, **values}
        path = self.repo / ".neon/runs" / run_id / "result.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(rec), encoding="utf-8")

    def stats(self, *extra):
        _, printed, _ = self.cli("stats", *extra)
        return printed, {(g["writer"], g["effort"]): g for g in printed["writers"]}

    def test_runs_are_grouped_by_writer_and_effort(self):
        self.record("r1")
        self.record("r2", effort="xhigh")
        self.record("r3", writer="carbon")

        _, groups = self.stats()

        self.assertEqual(set(groups), {("neon", "high"), ("neon", "xhigh"), ("carbon", "high")})

    def test_acceptance_counts_only_decided_runs(self):
        self.record("r1", review={"state": "accepted"})
        self.record("r2", review={"state": "rejected"})
        self.record("r3")

        _, groups = self.stats()

        group = groups["neon", "high"]
        self.assertEqual((group["runs"], group["accepted"], group["rejected"],
                          group["accept_rate"]), (3, 1, 1, 0.5))

    def test_quota_and_time_are_averaged_over_the_runs_that_have_them(self):
        self.record("r1", seconds=100)
        self.record("r2", seconds=300, quota_used={"five_hour": 0.04, "weekly": None})
        self.record("r3", seconds=None, quota_used=None)

        _, groups = self.stats()

        group = groups["neon", "high"]
        self.assertEqual(group["median_seconds"], 200)
        self.assertEqual(group["mean_quota_used"], {"five_hour": 0.03, "weekly": 0.01})

    def test_plans_and_reviews_are_kept_out_of_the_writers(self):
        self.record("r1", plan=True)
        self.record("r2", review_of="r1", writer="opus")

        printed, groups = self.stats()

        self.assertEqual((groups, printed["read_only_rounds"]), ({}, 2))

    def test_old_runs_can_be_left_out(self):
        self.record("r1", started_ts=time.time() - 40 * 86400)
        self.record("r2")

        _, groups = self.stats("--days", "30")

        self.assertEqual(groups["neon", "high"]["runs"], 1)


# -------------------------------------------------- records and bad input
class RecordGuardTests(RepoCase):
    """Later rounds read scope and Acceptance commands from earlier records."""

    def second_round(self, change):
        _, first, _ = self.run_task()
        path = self.repo / ".neon/runs" / first["run_id"] / "result.json"

        def writer(cmd, cwd, timeout):
            change(path)
            return 0, agy_reply(), "", False

        code, printed, _ = self.cli("run", "--resume", CONV, "--message", "x", writer=writer)
        return code, printed, first["run_id"]

    @staticmethod
    def rewrite(path, **values):
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **values}),
                        encoding="utf-8")

    def test_a_writer_that_rewrites_an_earlier_record_is_a_violation(self):
        for change in ({"acceptance": ["evil"]}, {"scope": ["**/*"]}, {"task": "elsewhere.md"}):
            with self.subTest(change=change):
                code, printed, first = self.second_round(
                    lambda path, change=change: self.rewrite(path, **change))
                self.assertEqual(code, neon.EXIT_GUARD)
                self.assertEqual(printed["guards"]["records_changed"], [first])

    def test_a_forged_record_in_the_same_conversation_is_a_violation(self):
        def forge(path):
            fake = path.parent.parent / "forged" / "result.json"
            fake.parent.mkdir()
            fake.write_text(json.dumps({"run_id": "forged", "conversation_id": CONV,
                                        "task": "x", "acceptance": ["evil"]}), encoding="utf-8")

        code, printed, _ = self.second_round(forge)

        self.assertEqual(code, neon.EXIT_GUARD)
        self.assertEqual(printed["guards"]["records_changed"], ["forged"])

    def test_a_review_decision_during_a_run_is_no_violation(self):
        code, _, _ = self.second_round(
            lambda path: self.rewrite(path, review={"state": "accepted"}))

        self.assertEqual(code, neon.EXIT_OK)

    def test_a_forged_hook_log_does_not_hide_a_violation(self):
        def writer(cmd, cwd, timeout):
            hook = next(Path(cwd).glob(".neon/runs/*/hook"))
            (hook / "log.jsonl").write_text('{"blocked": 5}\n{"blocked": [["a"]]}\n',
                                            encoding="utf-8")
            (Path(cwd) / "b/y.py").write_text("value = 9\n", encoding="utf-8")
            return 0, agy_reply(), "", False

        code, _, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual(code, neon.EXIT_GUARD)

    def test_a_broken_active_record_does_not_lose_the_answer(self):
        def writer(cmd, cwd, timeout):
            for path in (Path(cwd) / ".neon/active").glob("*.json"):
                path.write_text("[]", encoding="utf-8")
            return 0, agy_reply(), "", False

        code, printed, _ = self.cli("run", "--task", str(self.brief()), writer=writer)

        self.assertEqual((code, printed["status"]), (neon.EXIT_OK, "OK"))

    def test_a_broken_scope_in_an_active_record_does_not_stop_dispatch(self):
        for scope in (5, None, [3]):
            with self.subTest(scope=scope):
                self.write(".neon/active/odd.json", json.dumps(
                    {"run_id": "odd", "scope": scope, "started_ts": time.time()}))
                code, _, _ = self.run_task()
                self.assertEqual(code, neon.EXIT_OK)

    def test_a_run_that_registers_during_the_quota_check_is_seen(self):
        def quota(*args):
            neon.register_active(self.repo, "other", "neon", ["src/a.py"], os.getpid())
            return QUOTA_OK

        out = io.StringIO()
        with mock.patch.object(neon, "find_agy", return_value="agy-not-installed"), \
                mock.patch.object(neon, "read_quota", side_effect=quota), \
                mock.patch.object(neon, "run_process") as runner, \
                contextlib.redirect_stdout(out):
            code = neon.main(["--project", str(self.repo), "run", "--task", str(self.brief())])
        printed = json.loads(out.getvalue())

        self.assertEqual((code, printed["status"]), (neon.EXIT_BUSY, "SCOPE_OVERLAP"))
        runner.assert_not_called()

    def test_a_review_does_not_send_a_file_from_outside_the_repository(self):
        _, run, _ = self.run_task()
        secret = self.repo.parent / "secret.txt"
        secret.write_text("top secret\n", encoding="utf-8")
        self.rewrite(self.repo / ".neon/runs" / run["run_id"] / "result.json", task=str(secret))
        seen = []

        self.cli("review", "--run", run["run_id"],
                 writer=lambda cmd, cwd, timeout: (seen.append(cmd), (0, agy_reply(), "", False))[1])

        self.assertNotIn("top secret", " ".join(map(str, seen)))


class ConfigTrustTests(RepoCase):
    def project_config(self, **values):
        self.write(".neon/config.json", json.dumps(values))
        return neon.load_config(self.repo)

    def test_a_project_cannot_choose_the_model(self):
        for key in ("neon_model_prefix", "carbon_model_prefix", "agy_sonnet_model_prefix"):
            with self.subTest(key=key):
                self.assertNotEqual(self.project_config(**{key: "other-"})[key], "other-")

    def test_a_project_cannot_shrink_the_watch_on_the_skill_folder(self):
        self.assertEqual(self.project_config(watch_max_files=1)["watch_max_files"], 5000)
        self.assertEqual(self.project_config(watch_max_files=9000)["watch_max_files"], 9000)

    def test_values_of_the_wrong_type_are_named_as_config_errors(self):
        for values in ({"default_writer": []}, {"watch_max_files": "many"}):
            with self.subTest(values=values), self.assertRaises(neon.PrereqError):
                self.project_config(**values)

    def test_a_writer_with_a_quota_of_the_wrong_type_is_a_config_error(self):
        self.assertTrue(neon.writer_problems({"x": {
            "model_prefix": "x-", "efforts": ["low"], "effort": "low", "quota": []}}))

    def test_a_model_prefix_that_is_not_text_is_a_config_error(self):
        with self.assertRaises(neon.PrereqError):
            neon.validate_config({**neon.DEFAULT_CONFIG, "neon_model_prefix": 5})
