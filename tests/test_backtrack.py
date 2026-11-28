import contextlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from puzzlebench import cli, evaluation, harnesses, runner, scoring
from puzzlebench.process import Result
from puzzlebench.sandbox import BenchmarkError, hash_tree


def board(n):
    return f"v=2&id={n}&x=1&y=1&board=.&sx=0&sy=0&plim=2&elim=10"


class DevelopmentScoringTests(unittest.TestCase):
    """The agent and solver processes are fixtures; real public/private level selection and verifier."""

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(tmp)
        self.public = self.state / "public"
        self.public.mkdir()
        for n in range(1, 201, 2):
            (self.public / f"{n}.level").write_text(board(n))
        self.archive = self.state / "even.enc"
        tar = self.state / "even.tar"
        with tarfile.open(tar, "w") as out:
            for n in range(2, 201, 2):
                data = board(n).encode()
                entry = tarfile.TarInfo(f"{n}.level")
                entry.size = len(data)
                out.addfile(entry, io.BytesIO(data))
        subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt", "-pass", "stdin",
                        "-in", str(tar), "-out", str(self.archive)], input=b"test-only\n", check=True)
        self.enterContext(mock.patch.dict(os.environ, {"OPENAI_API_KEY": "fixture", "PB_TEST_KEY": "test-only"}))
        for module in (cli, runner):
            self.enterContext(mock.patch.object(module, "STATE", self.state))
        self.docker = mock.MagicMock()
        self.docker.__enter__.return_value = self.docker
        self.docker.preflight.return_value = {"id": "fixture"}
        self.docker.call.return_value = "fixture-cli 1.0"
        self.docker.export.side_effect = self.export
        self.docker.evaluator.side_effect = self.select_workspace
        self.enterContext(mock.patch.object(runner, "Docker", return_value=self.docker))
        self.enterContext(mock.patch.object(runner, "run_process", side_effect=self.agent))
        self.enterContext(mock.patch.object(evaluation, "run_process", side_effect=self.solver))
        self.enterContext(mock.patch.object(runner.Harness, "authenticate"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.agents = 0
        self.calls = []
        self.fail_on = {}
        self.fail_agent = None
        self.reconnect_agent = None
        self.run = self.state / "runs" / "example"

    def agent(self, command, **kw):
        self.agents += 1
        event = ({"type": "turn.failed", "error": {"message": "model not found"}}
                 if self.agents == self.fail_agent else {"type": "turn.completed"})
        events = [event]
        if self.agents == self.reconnect_agent:
            events = [{"type": "turn.started"}, {"type": "error", "message": "Reconnecting... 2/5"},
                      {"type": "item.completed", "item": {"text": "Submitted solver."}}, event]
        kw["stdout"].write_text("".join(json.dumps(row) + "\n" for row in events))
        kw["stderr"].write_text("")
        return Result(0, .01)

    def export(self, container, dest):
        dest.mkdir()
        (dest / "run_solver").write_text("#!/bin/sh\necho F\n")
        (dest / "run_solver").chmod(0o700)
        (dest / "fixture-id").write_text(str(self.agents))
        return hash_tree(dest)

    def select_workspace(self, public, workspace):
        self.calls.append((int((workspace / "fixture-id").read_text()), []))
        return "test-evaluator"

    def solver(self, command, **kw):
        n = int(kw["input_text"].split("&id=")[1].split("&")[0])
        workspace, numbers = self.calls[-1]
        numbers.append(n)
        kw["stdout"].write_text("L\n" if n in self.fail_on.get(workspace, ()) else "F\n")
        kw["stderr"].write_text("")
        return Result(0, .01)

    def launch(self, failures, *flags, end=30, full=True, stale=3, rounds=5, fail_agent=None):
        self.fail_on = failures
        self.fail_agent = fail_agent
        args = cli.parser().parse_args(["run", "--model", "fixture", "--levels-dir", str(self.public),
                                        "--run-id", "example", "--end", str(end), "--max-rounds", str(rounds),
                                        "--stale-limit", str(stale), *self.private_flags(full), *flags])
        cli.validate(args)
        runner.run_experiment(args)
        return self.record()

    def private_flags(self, full=True):
        return ["--full", "--secret-archive", str(self.archive), "--password-env", "PB_TEST_KEY"] if full else []

    def record(self):
        return json.loads((self.run / "run.json").read_text())

    def starts(self):
        return [(workspace, numbers[0]) for workspace, numbers in self.calls]

    def test_high_water_window_and_final_test_of_best_not_latest(self):
        r = self.launch({1: {188}, 2: {3, 190}, 3: {170}, 4: {169}}, end=200, stale=2)
        self.assertEqual(self.starts(), [(1, 1), (2, 167), (3, 169), (4, 169), (2, 1)])
        self.assertEqual(r["stop_reason"], "no_progress")
        self.assertEqual((r["development_best_score"], r["best_score"]), (189, 187))
        first, candidate, _, last = r["rounds"]
        self.assertEqual((candidate["evaluation_start"], candidate["assumed_through"]), (167, 166))
        self.assertEqual(candidate["score_kind"], "provisional")
        self.assertEqual(candidate["verification"]["score"], 2)
        self.assertEqual(r["best_workspace"], first["workspace"])
        self.assertEqual(r["latest_workspace"], last["workspace"])
        self.assertEqual(r["best_workspace_sha256"], hash_tree(self.run / r["best_workspace"]))
        receipt = json.loads((self.run / candidate["verification"]["log"]).read_text())
        self.assertEqual((receipt["start"], receipt["highest_passed"]), (1, 2))
        self.assertIn("| 187 | 189 |", runner.summary_markdown())
        self.assertNotIn("Crashed", (self.run / "round-003/prompt.md").read_text())

    def test_clearing_window_only_completes_after_a_clean_prefix(self):
        r = self.launch({1: {25}})
        self.assertEqual(self.starts(), [(1, 1), (2, 4), (2, 1)])
        self.assertEqual(r["stop_reason"], "complete")
        self.assertEqual(r["best_score"], 30)
        self.assertTrue(r["rounds"][1]["verification"]["complete"])

    def test_prefix_regression_after_clearing_window_gets_a_recovery_round(self):
        r = self.launch({1: {25}, 2: {2}})
        self.assertEqual(self.starts(), [(1, 1), (2, 4), (2, 1), (3, 1)])
        self.assertFalse(r["rounds"][1]["complete"])
        self.assertEqual(r["best_workspace"], r["rounds"][2]["workspace"])
        self.assertEqual(r["stop_reason"], "complete")

    def test_public_window_rounds_up_to_odd_and_first_failure_credits_only_skipped_odds(self):
        r = self.launch({1: {31}, 2: {27}}, "--evaluation-backtrack-levels", "3",
                        end=41, full=False, rounds=2)
        self.assertEqual(self.starts(), [(1, 1), (2, 27)])
        self.assertTrue(all(n % 2 for _, numbers in self.calls for n in numbers))
        self.assertEqual(r["best_score"], 29)
        self.assertEqual(r["last_score"], 25)
        self.assertEqual(r["rounds"][-1]["evaluation"]["highest_passed"], 0)
        self.assertEqual(r["rounds"][-1]["evaluation"]["solved"], 0)

    def test_straight_through_mode_does_not_need_duplicate_final_verification(self):
        r = self.launch({1: {25}}, "--no-evaluation-resume-from-best")
        self.assertEqual(self.starts(), [(1, 1), (2, 1)])
        self.assertEqual(r["best_score"], 30)
        self.assertNotIn("verifications", r)

    def test_max_rounds_verifies_a_partial_candidate_and_promotes_only_real_score(self):
        r = self.launch({1: {25}, 2: {29}}, "--evaluation-backtrack-levels", "0", rounds=2)
        self.assertEqual(self.starts(), [(1, 1), (2, 24), (2, 1)])
        self.assertEqual((r["stop_reason"], r["best_score"]), ("max_rounds", 28))
        self.assertEqual(r["best_workspace"], r["rounds"][1]["workspace"])

    def test_interrupted_candidate_can_be_verified_without_a_model_or_relabeled_credentials(self):
        r = self.launch({1: {25}, 2: {28}}, fail_agent=3)
        self.assertEqual((r["stop_reason"], r["best_score"], r["development_best_score"]),
                         ("configuration_error", 24, 27))
        flag = ["verify", str(self.run)]
        self.assertEqual(cli.main(flag), 1)
        self.assertEqual(self.starts(), [(1, 1), (2, 4)])
        candidate = scoring.pending_candidate(r)
        wrapper = self.run / candidate["workspace"] / "run_solver"
        original = wrapper.read_bytes()
        wrapper.write_bytes(b"changed")
        self.assertEqual(cli.main(flag + self.private_flags()), 1)
        self.assertEqual(self.record()["best_score"], 24)
        wrapper.write_bytes(original)
        self.assertEqual(cli.main(flag + self.private_flags()), 0)
        self.assertEqual(cli.main(flag + self.private_flags()), 0)
        self.assertEqual(self.starts(), [(1, 1), (2, 4), (2, 1)])
        self.assertEqual(self.agents, 3)
        self.assertEqual(self.record()["best_score"], 27)
        self.assertEqual((self.state / "summary.md").read_text(), runner.summary_markdown())

    def test_short_overall_budget_does_not_consume_the_right_to_verify(self):
        r = self.launch({1: {25}, 2: {28}}, fail_agent=3)
        row = scoring.pending_candidate(r)
        with runner.saved_levels(self.run, r, self.archive, "test-only") as levels:
            with self.assertRaisesRegex(BenchmarkError, "original range"):
                runner.verify_development(self.run, r, row, levels[1:], budget=10)
            with mock.patch.object(evaluation, "run_process", return_value=Result(-9, .01, "timeout")):
                result = runner.verify_development(self.run, r, row, levels, budget=1)
        self.assertTrue(result["cut_short_by_run_budget"])
        self.assertIs(scoring.pending_candidate(r), row)
        self.assertEqual(r["best_score"], 24)

    def test_legacy_runs_keep_their_policy_unless_explicitly_changed(self):
        levels = [(n, None) for n in range(1, 201)]
        r = {"conditions": {}, "rounds": [{}], "best_score": 187}
        runner.apply_resume_scoring(r, None, None)
        self.assertEqual(r["conditions"], {})
        self.assertEqual(scoring.development_window(r, levels)[1], 0)
        runner.apply_resume_scoring(r, True, None)
        self.assertEqual(scoring.development_window(r, levels)[1], 166)
        self.assertEqual(r["condition_changes"][0]["previous"], False)
        runner.apply_resume_scoring(r, True, None)
        self.assertEqual(len(r["condition_changes"]), 1)
        runner.apply_resume_scoring(r, None, 0)
        self.assertEqual(scoring.development_window(r, levels)[1], 186)
        with self.assertRaises(BenchmarkError):
            runner.apply_resume_scoring(r, None, -1)
        with self.assertRaises(BenchmarkError):
            cli.validate(cli.parser().parse_args(["run", "--model", "fixture", "--evaluation-backtrack-levels", "-1"]))

    def test_no_assumed_score_if_no_board_was_attempted(self):
        record = {"rounds": [], "best_score": 187, "stale_count": 0}
        row = {"round": 1, "evaluation": {"highest_passed": 0, "complete": False,
               "first_failure": {"level": 167, "status": "evaluation_timeout"}}}
        scoring.record_round(record, row, 167, 166)
        self.assertEqual((row["score"], record["best_score"]), (0, 187))

    def test_resuming_old_record_applies_opt_in_only_to_new_rounds(self):
        r = self.launch({1: {25}, 3: {28}}, "--no-evaluation-resume-from-best", fail_agent=2, rounds=2)
        for key in ("evaluation_resume_from_best", "evaluation_backtrack_levels"):
            del r["conditions"][key]
        for key in ("development_best_round", "development_best_score"):
            del r[key]
        for key in ("evaluation_start", "assumed_through", "score_kind"):
            del r["rounds"][0][key]
        runner.write_json(self.run / "run.json", r)
        runner.resume_experiment(cli.parser().parse_args(
            ["resume", str(self.run), "--evaluation-resume-from-best", "--secret-archive", str(self.archive),
             "--password-env", "PB_TEST_KEY"]))
        resumed = self.record()
        self.assertEqual(resumed["rounds"][0], r["rounds"][0])
        self.assertEqual(self.starts(), [(1, 1), (3, 4), (3, 1)])
        self.assertEqual(resumed["condition_changes"][-1]["completed_rounds"], 1)
        self.assertEqual(resumed["best_score"], 27)

    def test_resume_grades_a_legacy_completed_turn_without_rerunning_the_agent(self):
        self.reconnect_agent = 2
        # Simulate the old parser, which treated every Codex error event as terminal.
        with mock.patch.object(runner, "failure_kind", side_effect=lambda a, b, c, **_: harnesses.failure_kind(a, b, c)):
            original = self.launch({1: {25}, 2: {28}}, "--no-evaluation-resume-from-best", rounds=2)
        self.assertEqual((original["stop_reason"], original["best_score"]), ("harness_error", 24))
        attempt = (self.run / original["latest_workspace"]).parent
        result = attempt / "result.json"
        saved = result.read_bytes()
        events = (attempt / "events.jsonl").read_bytes()
        for update in ({"stop": "output_limit"}, {"returncode": 1}, {"failure": "configuration_error"}):
            runner.write_json(result, {**json.loads(saved), **update})
            self.assertIsNone(runner.recoverable_codex_attempts(self.run, original))
        result.write_bytes(saved)
        self.assertIsNone(runner.recoverable_codex_attempts(self.run, dict(original, round=1)))
        self.assertIsNone(runner.recoverable_codex_attempts(self.run, dict(original, latest_workspace="seed")))

        args = ["resume", str(self.run), "--evaluation-resume-from-best",
                "--secret-archive", str(self.archive), "--password-env", "PB_TEST_KEY"]
        wrapper = attempt / "workspace/run_solver"
        before = wrapper.read_bytes()
        wrapper.write_bytes(b"modified")
        self.assertEqual(cli.main(args), 1)
        self.assertEqual(self.agents, 2)
        wrapper.write_bytes(before)

        def interrupt_grading(docker, *, logs, **_):
            logs.mkdir()
            (logs / "4.stdout").write_text("unfinished")
            raise KeyboardInterrupt

        with mock.patch.object(runner, "evaluate", side_effect=interrupt_grading):
            self.assertEqual(cli.main(args), 130)
        self.assertEqual((self.agents, self.record()["best_score"]), (2, 24))
        self.assertEqual(cli.main(args), 0)
        resumed = self.record()
        self.assertEqual(self.starts(), [(1, 1), (2, 4), (2, 1)])
        self.assertEqual((self.agents, resumed["stop_reason"], resumed["best_score"]), (2, "max_rounds", 27))
        self.assertEqual(resumed["rounds"][0], original["rounds"][0])
        accepted = resumed["rounds"][1]
        self.assertEqual(accepted["workspace"], original["latest_workspace"])
        self.assertEqual(accepted["attempts"][-1]["reclassified_from"], "harness_error")
        self.assertIsNone(accepted["attempts"][-1]["failure"])
        self.assertEqual(result.read_bytes(), saved)
        self.assertEqual((attempt / "events.jsonl").read_bytes(), events)
        partial, = attempt.parent.glob("interrupted-evaluation-*/4.stdout")
        self.assertEqual(partial.read_text(), "unfinished")
        self.assertFalse(list(self.run.glob("interrupted-*")))
        self.assertIsNone(runner.recoverable_codex_attempts(self.run, resumed))

    def test_live_completed_reconnect_is_scored_without_a_retry(self):
        self.reconnect_agent = 1
        r = self.launch({}, end=1, full=False)
        self.assertEqual((r["stop_reason"], r["best_score"], self.agents), ("complete", 1, 1))
        self.assertIsNone(r["rounds"][0]["attempts"][0]["failure"])
