"""Failure handling for the optional prose service and the Lean rechecker."""
import io
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from frontend import Tools
from prose import formalize


class ToolingTest(unittest.TestCase):
    def test_checker_retries_a_signal_and_requires_success(self):
        stopped = subprocess.CompletedProcess([], -signal.SIGSEGV, "interrupted")
        success = subprocess.CompletedProcess([], 0, "replayed")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            tools = Tools(work, 3)
            with patch("subprocess.run", side_effect=[stopped, success]) as runner:
                tools.run(["leanchecker", "Certificate"], log="recheck.log")
                self.assertEqual(runner.call_args.args[0], ["leanchecker", "--verbose", "Certificate"])
            self.assertEqual((work / "recheck.log").read_text(), "replayed")
            self.assertIn("interrupted", (work / "checker-retries.log").read_text())
            with patch("subprocess.run", side_effect=[stopped, stopped]):
                with self.assertRaisesRegex(RuntimeError, "leanchecker exited"):
                    tools.run(["leanchecker", "Certificate"], log="recheck.log")

    def test_local_prose_response_and_clarification(self):
        def stream(data):
            return io.BytesIO(json.dumps(data).encode())
        ports = {"a": {"direction": "input", "bits": [2]}, "y": {"direction": "output", "bits": [3]}}
        draft = {"assumptions": [], "ambiguities": [], "contract": {"outputs": {"y": "a"}}}
        with patch("urllib.request.build_opener") as build:
            open_local = build.return_value.open
            open_local.side_effect = [stream({"models": [{"name": "test"}]}),
                                      stream({"message": {"content": json.dumps(draft)}})]
            contract, origin = formalize("Forward the input directly to the output.", ports, None, 3)
            self.assertEqual(contract, draft["contract"])
            self.assertIn("test", origin)
        draft["ambiguities"] = ["What should the output be during reset?"]
        with patch("urllib.request.build_opener") as build:
            build.return_value.open.side_effect = [stream({"message": {"content": json.dumps(draft)}})]
            with self.assertRaisesRegex(ValueError, "clarification"):
                formalize("Drive the required output after reset.", ports, "test", 3)
