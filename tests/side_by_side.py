"""Run every test once, in parts that run side by side: python tests/side_by_side.py [PARTS AT THE SAME TIME]

The exit code is 0 only if every test was counted and none failed.
"""
import collections
import concurrent.futures
import itertools
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SIZES = {"test_container": 4, "test_isolated": 7}  # tests in one part; 40 in all other files
ALONE = "test_container.CleanUp."  # these look at all containers of this computer, so nothing else may run
RUN = f"import sys, unittest; sys.path.insert(0, {str(TESTS)!r}); unittest.main(module=None, argv=['', *sys.argv[1:]])"


def find(suite):
    for one in suite:
        yield from find(one) if isinstance(one, unittest.TestSuite) else [one]


def cut(names):
    """Lists of names. Together they hold every name once, in the same order within a file."""
    files = collections.defaultdict(list)
    for name in names:
        file, case, _ = name.split(".", 2)
        files[file, case if file == "test_business" else None].append(name)  # each of its classes makes one folder of worlds
    return [list(part) for (file, _), some in files.items() for part in itertools.batched(some, SIZES.get(file, 40))]


def run(names):
    """Run these tests in a process of their own. Returns their names, the counts, whether all is well, the seconds and the output."""
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-u", "-W", "error", "-c", RUN, *names], cwd=TESTS.parent, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    counts = collections.Counter()
    # A test can print the same words, so only the last ones count, which unittest writes itself. -u keeps them in order.
    for number, details in re.findall(r"^Ran (\d+) tests? in [\d.]+s\n\n(?:OK|FAILED|NO TESTS RAN)(?: \((.*)\))?$", done.stdout, re.MULTILINE)[-1:]:
        counts["ran"] = int(number)
        for what, some in re.findall(r"(\w[a-z ]*)=(\d+)", details):
            counts[what if what in ("skipped", "expected failures") else "failed"] += int(some)
    return names, counts, done.returncode == 0 and counts["ran"] == len(names), time.monotonic() - began, done.stdout


def main(workers):
    loader = unittest.TestLoader()
    sys.path.insert(0, str(TESTS.parent))
    tests = [*find(loader.discover(str(TESTS)))]
    if loader.errors:
        sys.exit("\n".join(loader.errors))
    left_out = [test for test in tests if type(test).__name__ == "ModuleSkipped"]  # a whole file, for example without Docker
    for test in left_out:
        result = unittest.TestResult()
        test.run(result)
        print(f"{test.id().rpartition('.')[2]:<24}skipped as a whole: {result.skipped[0][1]}", flush=True)
    names = [test.id() for test in tests if test not in left_out]
    if twice := [name for name, number in collections.Counter(names).items() if number > 1]:
        sys.exit(f"These tests would run twice: {', '.join(twice)}")
    last = [name for name in names if name.startswith(ALONE)]
    parts = cut(name for name in names if name not in last)
    total, bad = collections.Counter(), 0

    def show(result):
        nonlocal bad
        some, counts, good, seconds, output = result
        total.update(counts)
        bad += not good
        print(f"{some[0].partition('.')[0]:<24}{counts['ran']:>3} of {len(some):<4}{'ok' if good else 'FAILED':<8}{seconds:.0f} s", flush=True)
        if not good:
            print(f"{output[-20_000:]}\nThis part: {' '.join(some)}\n", flush=True)
    # Some tests with containers measure time, so only two parts of them run at once. Their own pool keeps the others from waiting for them.
    with concurrent.futures.ThreadPoolExecutor(2) as few, concurrent.futures.ThreadPoolExecutor(workers) as many:
        try:
            for done in concurrent.futures.as_completed([(few if part[0].startswith("test_container.") else many).submit(run, part) for part in parts]):
                show(done.result())
        except BaseException:
            few.shutdown(cancel_futures=True)
            many.shutdown(cancel_futures=True)
            raise
    if last:
        show(run(last))
    print(f"\n{total['ran']} of {len(names)} tests ran: {total['failed']} failed, {total['skipped']} skipped. "
          f"Files skipped as a whole: {len(left_out)}. Parts with a problem: {bad} of {len(parts) + bool(last)}")
    return 1 if bad or total["ran"] != len(names) else 0


if __name__ == "__main__":
    if sys.argv[2:] or sys.argv[1:] and not re.fullmatch(r"[1-9]\d?", sys.argv[1]):
        sys.exit(__doc__)
    sys.exit(main(int(sys.argv[1]) if sys.argv[1:] else min(8, max(1, (os.cpu_count() or 1) // 3))))
