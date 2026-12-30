"""tools/nudge_eval.py --fake-ai: every scenario runs end to end on the real code paths, offline, and the
report shows each run's conversation, the reply AI's decision and text, the judge, the outcome and PASS/FAIL."""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import nudge_eval as tool
import text_model


class FakeAIRun(unittest.TestCase):
    def test_every_scenario_passes_offline_and_the_report_shows_the_messages(self):
        out = Path(tempfile.mkdtemp()) / "nudge-eval.md"
        with mock.patch.object(text_model, "key", side_effect=AssertionError("key read")) as key, \
                mock.patch.object(text_model, "complete", side_effect=AssertionError("model call")) as complete, \
                contextlib.redirect_stdout(io.StringIO()) as printed:
            code = tool.main(["--fake-ai", "--runs", "1", "--out", str(out)])
        key.assert_not_called()
        complete.assert_not_called()
        self.assertEqual(code, 0, printed.getvalue())
        report = out.read_text()
        self.assertIn("**14 PASS, 0 FAIL** of 14 runs.", report)
        for scenario in tool.scenarios(tool.dt.datetime.now(tool.dt.timezone.utc)):
            self.assertIn("(`%s`)" % scenario["id"], report)
        # The messages themselves: a conversation, a drafted nudge, the judge, the poor draft and its rewrite.
        self.assertIn("I'd be happy to refer you for the Senior Data Engineer role", report)
        self.assertIn("> " + tool.FAKE_TEXT[1], report)
        self.assertIn("> " + tool.FAKE_TEXT[2], report)
        self.assertIn("Judge: **BLOCKED** (about the MESSAGE)", report)
        self.assertIn("> " + tool.BAD_DRAFT, report)
        self.assertIn("Outcome: **sent**:\n\n> " + tool.FAKE_REWRITE, report)
        self.assertIn("Reply AI (round 1): **WAIT**", report)
        self.assertIn("Outcome: **not sent** (the rule: NUDGE_LIMIT).", report)

    def test_only_and_runs(self):
        out = Path(tempfile.mkdtemp()) / "one.md"
        with contextlib.redirect_stdout(io.StringIO()):
            tool.main(["--fake-ai", "--only", "good_luck", "--runs", "2", "--out", str(out)])
        report = out.read_text()
        self.assertEqual(report.count("### Run "), 2)
        self.assertIn("Reply AI (round 1): **END**", report)


if __name__ == "__main__":
    unittest.main()
