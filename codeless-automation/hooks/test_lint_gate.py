"""lint_gate's own checks: the file size, the line checks and the format of ruff's findings.

    python3 hooks/test_lint_gate.py
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lint_gate  # noqa: E402

# built in pieces: the gate scans this file too and would refuse the literals
DATED = "2026" + "-01-02"
NOQA = "no" + "qa"


class FileSize(unittest.TestCase):

    def test_the_limit_itself_passes(self):
        self.assertEqual(lint_gate._size_problem("a.py", lint_gate.MAX_FILE_LINES), "")

    def test_one_line_over_fails_and_names_file_length_and_limit(self):
        message = lint_gate._size_problem("base/a.py", lint_gate.MAX_FILE_LINES + 1)
        self.assertIn("base/a.py", message)
        self.assertIn(str(lint_gate.MAX_FILE_LINES + 1), message)
        self.assertIn(f"limit is {lint_gate.MAX_FILE_LINES}", message)


class LineChecks(unittest.TestCase):

    def problem(self, line):
        return lint_gate._line_problem(line)

    def test_codes_with_a_reason_are_accepted(self):
        self.assertEqual(self.problem(f"def dispatch(message):  # {NOQA}: C901, PLR0915 — one branch per message kind"), "")
        self.assertEqual(self.problem(f"except Exception:  # {NOQA}: BLE001 — journal write"), "")

    def test_a_size_limit_or_a_catch_all_without_a_reason_is_refused(self):
        for line in (f"def f():  # {NOQA}: C901", f"def f():  # {NOQA}: PLR0915,PLR0912", f"def f():  # {NOQA}: PLR1702 —",
                     f"def f(a):  # {NOQA}: PLR0913 -", f"except Exception:  # {NOQA}: BLE001", f"except:  # {NOQA}: E722 —"):
            with self.subTest(line=line):
                self.assertIn("needs a reason", self.problem(line))

    def test_another_code_needs_no_reason(self):
        self.assertEqual(self.problem(f"import journal  # {NOQA}: E402"), "")

    def test_a_noqa_with_no_code_is_refused(self):
        self.assertIn("no rule code", self.problem(f"x = 1  # {NOQA}"))
        self.assertIn("no rule code", self.problem(f"x = 1  # {NOQA.upper()}  trailing words"))

    def test_a_file_wide_noqa_is_refused_only_on_a_line_of_its_own(self):
        self.assertIn("file-wide", self.problem(f"# ruff: {NOQA}"))
        self.assertEqual(self.problem(f"x = 1  # ruff: {NOQA}: E402"), "")

    def test_a_date_is_refused_unless_it_is_data(self):
        self.assertIn("a date in the code", self.problem(f"x = 2   # since {DATED}"))
        self.assertEqual(self.problem(f'RELEASED = "{DATED}"   # date is data'), "")


class RuffFindings(unittest.TestCase):

    # skipped, never failed: the hook runs these tests for a commit of journals or specs alone, which needs no ruff;
    # the gate itself still refuses to run without it
    @unittest.skipUnless(importlib.util.find_spec("ruff"), "ruff is not installed — run ./setup.sh")
    def test_findings_show_the_rule_code_and_a_project_relative_path(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(lint_gate, "REPO", Path(tmp).resolve()):
            probe = lint_gate.REPO / "base" / "probe.py"
            probe.parent.mkdir()
            probe.write_text("import os\n")
            (line,) = lint_gate.ruff_findings(probe)
        self.assertEqual(line.split(" ", 2)[1], "F401")
        self.assertTrue(line.startswith("base/"))
        self.assertIn(":1:8: ", line)

    def run_ruff_printing(self, stdout, returncode=1):
        done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")
        with mock.patch.object(lint_gate.subprocess, "run", return_value=done):
            return lint_gate.ruff_findings("base")

    def test_a_syntax_error_has_no_code_and_is_named_invalid_syntax(self):
        finding = ('[{"code": null, "message": "Expected an expression", "filename": "%s/base/a.py", '
                   '"location": {"row": 3, "column": 5}}]' % lint_gate.REPO)
        self.assertEqual(self.run_ruff_printing(finding), ["base/a.py:3:5: invalid-syntax Expected an expression"])

    def test_output_that_is_not_json_raises_tool_failed(self):
        for stdout in ("", "ruff exploded"):
            with self.subTest(stdout=stdout), self.assertRaises(lint_gate.ToolFailed):
                self.run_ruff_printing(stdout)

    def test_a_missing_tool_is_reported_as_such(self):
        done = subprocess.CompletedProcess([], 1, stdout="", stderr="No module named ruff")
        with mock.patch.object(lint_gate.subprocess, "run", return_value=done), \
                self.assertRaises(lint_gate.ToolFailed) as failed:
            lint_gate.ruff_findings("base")
        self.assertIn("setup.sh", str(failed.exception))


if __name__ == "__main__":
    unittest.main()
