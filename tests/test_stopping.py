"""SIGTERM (how the Toolkit app stops a command) ends a command as Ctrl-C does."""
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
PROGRAM = """
import time, types
from benchlm import cli
def work(args):
    print("working", flush=True)
    try:
        time.sleep(30)
    except KeyboardInterrupt:
        print("saved", flush=True)
        return 130
cli.build_parser = lambda: types.SimpleNamespace(parse_args=lambda argv: types.SimpleNamespace(fn=work))
raise SystemExit(cli.main([]))
"""


class Stopping(unittest.TestCase):
    def test_sigterm_is_a_clean_end(self):
        p = subprocess.Popen([sys.executable, "-c", PROGRAM], stdout=subprocess.PIPE, text=True,
                             env=os.environ | {"PYTHONPATH": str(SRC)})
        self.assertEqual(p.stdout.readline(), "working\n")
        p.send_signal(signal.SIGTERM)
        out, _ = p.communicate(timeout=10)
        self.assertEqual((p.returncode, out), (130, "saved\n"))
