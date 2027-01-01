import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "auto-seller.bat"


class LauncherTests(unittest.TestCase):
    def test_launcher_looks_for_every_required_package(self):
        names = re.search(r"sys\.argv\[1:\]\)\)\" (.+)", LAUNCHER.read_text())[1].split()
        required = (ROOT / "requirements.txt").read_text().split()
        self.assertEqual(sorted(names), sorted(name.removesuffix(".py") for name in required))

    def test_launcher_keeps_windows_line_endings(self):
        self.assertIn("*.bat  text eol=crlf", (ROOT / ".gitattributes").read_text())

    @unittest.skipUnless(os.name == "nt", "The launcher is for Windows")
    def test_launcher_runs_the_program_in_its_folder_and_waits_after_an_error(self):
        for program, paused in (("import os; print(os.path.basename(os.getcwd()))", False),
                                ("raise SystemExit('Broken settings')", True)):
            with self.subTest(program=program), tempfile.TemporaryDirectory() as folder:
                home = Path(folder) / "Auto Seller (1) & co"
                home.mkdir()
                shutil.copy(LAUNCHER, home)
                (home / "main.py").write_text(program)
                done = subprocess.run(f'cmd /c ""{home / LAUNCHER.name}" here"', cwd=ROOT, input="\n", text=True,
                                      capture_output=True, timeout=25)
                output = done.stdout + done.stderr
                self.assertIn("Broken settings" if paused else home.name, output)
                # Waiting consumes the line sent above, whatever the language of Windows is.
                self.assertEqual(len(done.stdout.strip().splitlines()), 1, output)


if __name__ == "__main__":
    unittest.main()
