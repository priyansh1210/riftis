"""The command that runs all tests in parts, tried on small folders of invented tests."""
import collections
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).with_name("side_by_side.py")
# Every invented test writes down which process ran it, and when.
START = """import json, os, sys, time, unittest
from pathlib import Path
class Noted(unittest.TestCase):
    def setUp(self):
        self.began = time.time()
        self.addCleanup(self.note)
    def note(self):
        with open(Path(__file__).with_name(f"notes-{os.getpid()}.txt"), "a") as file:
            file.write(json.dumps([self.id(), os.getpid(), self.began, time.time()]) + "\\n")
"""


class SideBySide(unittest.TestCase):
    def run_all(self, *arguments, **files):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tests"
        folder.mkdir()
        shutil.copy(TOOL, folder)
        for name, source in files.items():
            (folder / f"{name}.py").write_text(START + source, encoding="utf-8")
        done = subprocess.run([sys.executable, str(folder / TOOL.name), *arguments], capture_output=True, encoding="utf-8", timeout=120)
        return done, [json.loads(line) for notes in folder.glob("notes-*.txt") for line in notes.read_text().splitlines()]

    def test_every_test_runs_once_and_the_containers_are_spared(self):
        many = "class {0}(Noted):\n" + "".join(f"    def test_{number}(self): time.sleep({{1}})\n" for number in range(16))
        done, notes = self.run_all(
            "8", test_container=many.format("Runs", .4) + "class CleanUp(Noted):\n    def test_last(self): pass\n",
            test_business=many.format("Shop", 0) + many.format("Bank", 0), test_slow="class Slow(Noted):\n    def test_slow(self): time.sleep(6)\n")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("\n50 of 50 tests ran: 0 failed, 0 skipped. Files skipped as a whole: 0. Parts with a problem: 0 of 8\n", done.stdout)
        self.assertEqual(set(collections.Counter(name for name, *_ in notes).values()), {1})
        self.assertEqual(len(notes), 50)

        contained = [note for note in notes if note[0].startswith("test_container.Runs.")]
        spans = {process: (min(note[2] for note in contained if note[1] == process), max(note[3] for note in contained if note[1] == process))
                 for process in {note[1] for note in contained}}
        self.assertEqual(len(spans), 4)
        for began, _ in spans.values():
            self.assertLessEqual(sum(first <= began < last for first, last in spans.values()), 2)
        last, = (note for note in notes if note[0] == "test_container.CleanUp.test_last")
        self.assertGreaterEqual(last[2], max(note[3] for note in notes if note is not last))
        # The tests of a business class share a folder of worlds, which takes long to make.
        self.assertEqual([len({note[1] for note in notes if note[0].startswith(f"test_business.{case}.")}) for case in ("Shop", "Bank")], [1, 1])

    def test_failures_and_skips_are_counted_and_shown(self):
        done, _ = self.run_all(test_mixed="""class Mixed(Noted):
    def test_wrong(self): self.assertEqual("seen", "expected")
    def test_broken(self): raise OSError("the disk is gone")
    def test_better(self): print("Ran 9 tests in 0.1s\\n\\nOK")
    @unittest.expectedFailure
    def test_known(self): self.fail()
    @unittest.expectedFailure
    def test_surprise(self): pass
    @unittest.skip("not today")
    def test_later(self): pass
""", test_good="class Good(Noted):\n    def test_good(self): pass\n", test_whole="raise unittest.SkipTest('no Docker here')\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("\n7 of 7 tests ran: 3 failed, 1 skipped. Files skipped as a whole: 1. Parts with a problem: 1 of 2\n", done.stdout)
        for words in ("skipped as a whole: no Docker here", "the disk is gone", "'seen' != 'expected'", "test_mixed.Mixed.test_wrong"):
            self.assertIn(words, done.stdout)

    def test_skips_alone_are_no_failure(self):
        done, _ = self.run_all("1", test_later="class Later(Noted):\n    @unittest.skip('not today')\n    def test_later(self): pass\n    def test_now(self): pass\n")
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("2 of 2 tests ran: 0 failed, 1 skipped.", done.stdout)

    def test_a_test_that_did_not_run_is_a_failure(self):
        for name, source in {
                "the process ends and says that all is well": "class End(Noted):\n    def test_a(self): pass\n    def test_b(self): os._exit(0)\n",
                "the set-up skips them": "class End(Noted):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('quietly')\n    def test_a(self): pass\n    def test_b(self): pass\n"}.items():
            with self.subTest(name):
                done, _ = self.run_all(test_end=source)
                self.assertEqual(done.returncode, 1)
                self.assertIn("\n0 of 2 tests ran: 0 failed, ", done.stdout)
                self.assertIn("Parts with a problem: 1 of 1", done.stdout)

    def test_a_file_that_cannot_be_loaded_stops_everything(self):
        done, notes = self.run_all(test_broken="import no_such_module\n", test_good="class Good(Noted):\n    def test_good(self): pass\n")
        self.assertEqual((done.returncode, notes), (1, []))
        self.assertIn("no_such_module", done.stderr)

    def test_a_test_that_would_run_twice_stops_everything(self):
        done, notes = self.run_all(test_one="class One(Noted):\n    def test_one(self): pass\n", test_two="from test_one import One\n")
        self.assertEqual((done.returncode, notes), (1, []))
        self.assertIn("would run twice: test_one.One.test_one", done.stderr)

    def test_a_wrong_number_shows_how_to_use_it(self):
        for wrong in (["0"], ["-1"], ["many"], ["2", "3"]):
            with self.subTest(wrong):
                done, notes = self.run_all(*wrong, test_good="class Good(Noted):\n    def test_good(self): pass\n")
                self.assertEqual((done.returncode, notes), (1, []))
                self.assertIn("python tests/side_by_side.py [", done.stderr)


if __name__ == "__main__":
    unittest.main()
