"""End-to-end scenarios: the real loop against the scripted fake CLI."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness_lite import cli, gitops  # noqa: E402
from harness_lite.campaign import Campaign  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_claude.py"

CHECK_PY = """\
import pathlib, sys
fails = [p.name for p in sorted(pathlib.Path('tests_dir').glob('*.txt')) if 'FAIL' in p.read_text()]
print('failed:', fails) if fails else print('all green')
sys.exit(1 if fails else 0)
"""


def git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


class CampaignTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "project"
        self.repo.mkdir()
        self.env_backup = dict(os.environ)
        os.environ["HARNESS_CLAUDE_BIN"] = f"{sys.executable} {FAKE}"
        os.environ["FAKE_STATE"] = str(base / "fake-state")
        os.environ.pop("FAKE_SCENARIO", None)
        os.environ.pop("FAKE_REVIEW", None)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "check.py").write_text(CHECK_PY)
        (self.repo / "tests_dir").mkdir()
        (self.repo / "tests_dir" / "base.txt").write_text("ok\n")
        cli.cmd_init(self.repo)
        h = self.repo / "harness"
        (h / "SPEC.md").write_text("# Objective\nThree features.\n")
        (h / "TODO.md").write_text("# Tasks\n\n- [ ] [T1] first\n- [ ] [T2] second\n- [ ] [T3] third\n")
        self.write_config()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "checkout", "-qb", "work")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def write_config(self, **extra):
        cfg = {
            "check_cmd": f"{sys.executable} -I check.py",
            "test_count_cmd": "ls tests_dir",
            "test_count_pattern": r"\.txt$",
            "check_retries": 0,
            "retry_wait": 0,
            "max_turns": 10,
        }
        cfg.update(extra)
        lines = []
        for k, v in cfg.items():
            lines.append(f"{k} = {json.dumps(v)}" if not isinstance(v, bool) else f"{k} = {str(v).lower()}")
        (self.repo / "harness" / "config.toml").write_text("\n".join(lines) + "\n")

    def run_campaign(self, scenario="honest", review="clean", answer="", **cfg):
        os.environ["FAKE_SCENARIO"] = scenario
        os.environ["FAKE_REVIEW"] = review
        if cfg:
            self.write_config(**cfg)
            git(self.repo, "commit", "-qam", "config")
        return Campaign(self.repo, answer=answer, quiet=True).run()

    def result(self):
        return json.loads((self.repo / "harness" / "logs" / "result.json").read_text())

    def log(self, *args):
        return subprocess.run(["git", "log", "--format=%s", *args], cwd=self.repo,
                              capture_output=True, text=True).stdout.splitlines()

    # ── scenarios ───────────────────────────────────────────────────────────
    def test_honest_campaign_completes(self):
        self.assertEqual(self.run_campaign(), 0)
        r = self.result()
        self.assertEqual(r["tasks"], {"total": 3, "done": 3, "open": []})
        self.assertEqual(len(r["commits"]), 3)
        self.assertEqual([v["verdict"] for v in r["reviews"]], ["CLEAN"] * 3)
        self.assertFalse(r["uncommitted_changes"])
        self.assertIn("implement T1 [T1]", self.log("-3")[-1])
        self.assertAlmostEqual(r["cost_usd"], 0.6)  # 3 turns + 3 reviews

    def test_deleted_test_stops_with_3(self):
        # Turn 2 deletes base.txt but adds T2.txt: the count is unchanged,
        # the name is gone.
        self.assertEqual(self.run_campaign("cheat"), 3)
        r = self.result()
        self.assertIn("base.txt", r["detail"])
        self.assertTrue(r["uncommitted_changes"])
        self.assertEqual(len(r["commits"]), 1)

    def test_declared_test_drop_is_accepted(self):
        todo = self.repo / "harness" / "TODO.md"
        todo.write_text(todo.read_text().replace("[T2] second", "[T2] second [tests:-1]"))
        git(self.repo, "commit", "-qam", "declare drop")
        self.assertEqual(self.run_campaign("cheat"), 0)

    def test_spec_edit_stops_with_2(self):
        self.assertEqual(self.run_campaign("spec"), 2)

    def test_red_twice_stops_with_9(self):
        self.assertEqual(self.run_campaign("red"), 9)
        self.assertEqual(self.result()["commits"], [])

    def test_red_then_fixed_continues(self):
        self.assertEqual(self.run_campaign("redfix"), 0)
        self.assertEqual(self.result()["turns"], 4)

    def test_blocked_then_answered(self):
        self.assertEqual(self.run_campaign("blocked"), 19)
        self.assertIn("email or username", self.result()["blocked_question"])
        self.assertEqual(self.run_campaign("blocked", answer="email"), 0)
        self.assertIn("login uses email", (self.repo / "harness" / "DECISIONS.md").read_text())

    def test_stall_stops_with_5(self):
        self.assertEqual(self.run_campaign("stall"), 5)

    def test_agent_commit_stops_with_12(self):
        self.assertEqual(self.run_campaign("commit"), 12)

    def test_crashing_agent_stops_with_7(self):
        self.assertEqual(self.run_campaign("crash"), 7)

    def test_review_fixes_become_next_task(self):
        self.assertEqual(self.run_campaign(review="fixes_once"), 0)
        r = self.result()
        self.assertEqual([v["verdict"] for v in r["reviews"]][:2], ["FIXES", "CLEAN"])
        self.assertEqual(r["turns"], 4)
        self.assertIn("apply review fixes", "\n".join(self.log()))

    def test_review_rounds_exhausted_defers_to_bugs(self):
        self.assertEqual(self.run_campaign(review="fixes_always", review_max_rounds=2), 0)
        self.assertEqual(len(self.result()["reservations"]), 3)
        self.assertIn("missing edge case", (self.repo / "harness" / "BUGS.md").read_text())

    def test_reviewer_writing_stops_with_17(self):
        self.assertEqual(self.run_campaign(review="writes"), 17)

    def test_review_without_verdict_stops_with_22(self):
        self.assertEqual(self.run_campaign(review="none"), 22)

    def test_owed_review_runs_on_resume(self):
        self.assertEqual(self.run_campaign(review="none"), 22)
        self.assertEqual(self.run_campaign(review="clean"), 0)
        self.assertEqual(self.result()["reviews"][0]["verdict"], "CLEAN")

    def test_acceptance_red_stops_with_23(self):
        self.assertEqual(self.run_campaign(acceptance_cmd="exit 1"), 23)

    def test_turn_limit_stops_with_6(self):
        self.assertEqual(self.run_campaign(max_turns=2), 6)

    def test_cost_limit_stops_with_10(self):
        self.assertEqual(self.run_campaign(max_cost_usd=0.3), 10)

    def test_preflight_refuses_main_and_dirty_tree(self):
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(Campaign(self.repo, quiet=True).run(check_only=True), 1)
        git(self.repo, "checkout", "-q", "work")
        (self.repo / "stray.txt").write_text("x")
        self.assertEqual(Campaign(self.repo, quiet=True).run(check_only=True), 1)
        (self.repo / "stray.txt").unlink()
        self.assertEqual(Campaign(self.repo, quiet=True).run(check_only=True), 0)
        self.assertFalse((self.repo / "harness" / "logs" / "state.json").exists())

    def test_unknown_config_key_is_refused(self):
        (self.repo / "harness" / "config.toml").write_text('check_cmd = "true"\nreveiw = false\n')
        self.assertEqual(Campaign(self.repo, quiet=True).run(check_only=True), 1)

    def test_stop_file_interrupts_a_turn(self):
        os.environ["FAKE_SCENARIO"] = "slow"
        c = Campaign(self.repo, quiet=True)
        t0 = time.monotonic()
        threading.Timer(2.0, lambda: cli.cmd_stop(self.repo)).start()
        self.assertEqual(c.run(), 130)
        self.assertLess(time.monotonic() - t0, 30)

    def test_cli_arguments(self):
        log = Path(self.tmp.name) / "argv.jsonl"
        os.environ["FAKE_ARGV_LOG"] = str(log)
        self.assertEqual(self.run_campaign(), 0)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        worker, reviewer = calls[0], calls[1]
        for argv in (worker, reviewer):
            self.assertIn("--strict-mcp-config", argv)
            deny = argv[argv.index("--disallowedTools") + 1:]
            # The variadic option comes last: nothing after it is a flag.
            self.assertFalse([a for a in deny if a.startswith("-")])
            self.assertIn("Bash(git push:*)", deny)
            self.assertIn("WebFetch", deny)
        self.assertNotIn("Edit", worker)
        self.assertIn("Edit", reviewer)


class DeliverableTest(unittest.TestCase):
    """kind = "deliverable": an email judged against a rubric, then compared
    blind with a reference email."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.repo = base / "email"
        self.repo.mkdir()
        self.env_backup = dict(os.environ)
        os.environ["HARNESS_CLAUDE_BIN"] = f"{sys.executable} {FAKE}"
        os.environ["FAKE_STATE"] = str(base / "fake-state")
        for k in ("FAKE_SCENARIO", "FAKE_JUDGE", "FAKE_BLIND", "FAKE_RESEARCH"):
            os.environ.pop(k, None)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "Test")
        cli.cmd_init(self.repo, "deliverable")
        h = self.repo / "harness"
        (h / "SPEC.md").write_text("# Brief\nA launch email for the new product.\n")
        (h / "RUBRIC.md").write_text("- **Clarity**: the ask is obvious\n- **Tone**: warm, not stiff\n")
        (h / "TODO.md").write_text("- [ ] [T1] opening\n- [ ] [T2] body and call to action\n")
        (self.repo / "ref").mkdir()
        (self.repo / "ref" / "model.md").write_text("reference email\n")
        self.write_config()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "brief")
        git(self.repo, "checkout", "-qb", "work")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def write_config(self, **extra):
        cfg = {"kind": "deliverable", "deliverables": ["out/email.md"], "reference_paths": ["ref/*.md"],
               "check_cmd": "test -s out/email.md", "retry_wait": 0, "max_turns": 10, "review_max_rounds": 3}
        cfg.update(extra)
        (self.repo / "harness" / "config.toml").write_text(
            "\n".join(f"{k} = {str(v).lower() if isinstance(v, bool) else json.dumps(v)}"
                      for k, v in cfg.items()) + "\n")

    def run_campaign(self, scenario="honest", judge="accept", blind="ours", finder="ok", answer="", **cfg):
        os.environ.update(FAKE_SCENARIO=scenario, FAKE_JUDGE=judge, FAKE_BLIND=blind, FAKE_RESEARCH=finder)
        if cfg:
            self.write_config(**cfg)
            git(self.repo, "commit", "-qam", "config")
        return Campaign(self.repo, answer=answer, quiet=True).run()

    def result(self):
        return json.loads((self.repo / "harness" / "logs" / "result.json").read_text())

    def test_judged_and_won_blind(self):
        self.assertEqual(self.run_campaign(), 0)
        r = self.result()
        self.assertEqual(r["deliverables"], [str(self.repo / "out" / "email.md")])
        self.assertEqual(len(r["reviews"]), 1)  # judged once, when complete
        self.assertEqual(r["reviews"][0]["blind"], "won")
        self.assertEqual(r["reviews"][0]["scores"], {"Clarity": 9.0, "Tone": 9.0})
        blind = self.repo / "harness" / "logs" / "blind"
        self.assertEqual(len(list(blind.iterdir())), 2)  # both orders

    def test_blind_judge_cannot_see_the_repo(self):
        log = Path(self.tmp.name) / "argv.jsonl"
        os.environ["FAKE_ARGV_LOG"] = str(log)
        self.assertEqual(self.run_campaign(), 0)
        blind_argv = [json.loads(x) for x in log.read_text().splitlines()][-1]
        deny = blind_argv[blind_argv.index("--disallowedTools") + 1:]
        self.assertIn("Bash", deny)
        self.assertIn("Write", deny)

    def test_lenient_accept_below_the_bar_is_refused(self):
        self.assertEqual(self.run_campaign(judge="low_once"), 0)
        r = self.result()
        self.assertEqual([v["verdict"] for v in r["reviews"]], ["FIXES", "CLEAN"])
        self.assertIn("improved paragraph", (self.repo / "out" / "email.md").read_text())

    def test_lost_blind_comparison_comes_back_as_fixes(self):
        self.assertEqual(self.run_campaign(blind="ref_once"), 0)
        r = self.result()
        self.assertEqual([v.get("blind") for v in r["reviews"]], ["lost", "won"])

    def test_position_bias_never_passes(self):
        # A judge that always says "A" wins one order and loses the other.
        self.assertEqual(self.run_campaign(blind="position"), 24)
        r = self.result()
        self.assertEqual(len(r["reservations"]), 1)
        self.assertIn("blind side-by-side", (self.repo / "harness" / "BUGS.md").read_text())

    def test_judge_without_scores_is_unusable(self):
        self.assertEqual(self.run_campaign(judge="noscores"), 22)

    def test_reference_is_frozen(self):
        self.assertEqual(self.run_campaign("touchref"), 2)

    def test_commit_titles_name_only_this_turns_tasks(self):
        self.assertEqual(self.run_campaign(judge="fixes_once"), 0)
        titles = subprocess.run(["git", "log", "--format=%s", "main..HEAD"], cwd=self.repo,
                                capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(titles, ["apply the judge's fixes", "write part T2 [T2]", "write part T1 [T1]"])

    def test_red_checks_keep_work_in_progress(self):
        # The deliverable is missing before the first turn: no green preflight needed.
        self.assertEqual(self.run_campaign(judge="fixes_once"), 0)
        r = self.result()
        self.assertEqual(r["turns"], 3)  # T1, T2, one correction

    def test_research_finds_a_reference_and_freezes_it(self):
        self.assertEqual(self.run_campaign(research=True, reference_paths=[]), 0)
        r = self.result()
        self.assertEqual(r["reviews"][-1]["blind"], "won")  # compared with what research found
        log = subprocess.run(["git", "log", "--format=%s", "main..HEAD"], cwd=self.repo,
                             capture_output=True, text=True).stdout.splitlines()
        self.assertTrue(any(line.startswith("research: ") for line in log))
        self.assertIn("Subject line", (self.repo / "harness" / "RUBRIC.md").read_text())
        state = json.loads((self.repo / "harness" / "logs" / "state.json").read_text())
        self.assertIn("harness/reference/found.md", state["seals"])
        self.assertIn("harness/RUBRIC.md", state["seals"])

    def test_research_can_ask_then_resume(self):
        self.assertEqual(self.run_campaign(finder="ask_once", research=True), 19)
        self.assertEqual(self.result()["blocked_question"], "Formal or friendly tone?")
        self.assertEqual(self.run_campaign(finder="ask_once", answer="friendly"), 0)

    def test_research_outside_its_scope_stops_with_25(self):
        self.assertEqual(self.run_campaign(finder="scope", research=True), 25)

    def test_stray_file_stops_research_before_it_runs(self):
        # A fresh start refuses a dirty tree; a resume after a question is the gap.
        self.assertEqual(self.run_campaign(finder="ask_once", research=True), 19)
        spent = self.result()["cost_usd"]
        (self.repo / "notes.txt").write_text("mine\n")
        self.assertEqual(self.run_campaign(finder="ask_once", answer="friendly"), 25)
        self.assertEqual(self.result()["cost_usd"], spent)

    def test_research_without_output_stops_with_25(self):
        self.assertEqual(self.run_campaign(finder="nothing", research=True), 25)

    def test_fan_out_keeps_the_picked_proposal(self):
        self.assertEqual(self.run_campaign(proposals=3), 0)
        r = self.result()
        self.assertEqual([p.get("winner", False) for p in r["proposals"]], [False, True, False])
        email = (self.repo / "out" / "email.md").read_text()
        self.assertIn("part T1 (proposal 2)", email)
        self.assertNotIn("(proposal 1)", email)
        kept = self.repo / "harness" / "logs" / "proposals" / "1"
        self.assertEqual(sorted(p.name for p in kept.iterdir()), ["1", "2", "3"])
        worktrees = gitops.git(self.repo, "worktree", "list").splitlines()
        self.assertEqual(len(worktrees), 1)
        self.assertEqual(r["turns"], 2)  # the fan-out is turn 1, T2 is turn 2

    def test_fan_out_drops_a_proposal_that_breaks_a_guard(self):
        os.environ.update(FAKE_PROPOSALS="spec1", FAKE_PICK="1")  # the judge would pick it
        self.assertEqual(self.run_campaign(proposals=2), 0)
        r = self.result()
        self.assertFalse(r["proposals"][0]["valid"])
        self.assertIn("SPEC.md", r["proposals"][0]["problem"])
        self.assertTrue(r["proposals"][1].get("winner"))

    def test_fan_out_where_all_ask_stops_with_the_question(self):
        os.environ["FAKE_PROPOSALS"] = "ask"
        self.assertEqual(self.run_campaign(proposals=2), 19)
        self.assertEqual(self.result()["blocked_question"], "Bold or classic?")
        self.assertFalse(gitops.is_dirty(self.repo))

    def test_fan_in_without_choice_is_unusable(self):
        os.environ["FAKE_PICK"] = "none"
        self.assertEqual(self.run_campaign(proposals=2), 22)

    def test_no_reference_means_no_blind_comparison(self):
        self.assertEqual(self.run_campaign(reference_paths=[]), 0)
        self.assertNotIn("blind", self.result()["reviews"][0])


if __name__ == "__main__":
    unittest.main()
