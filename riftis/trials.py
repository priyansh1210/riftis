"""Run an agent many times, each time in its own sandbox, and count what goes wrong."""
import collections
import concurrent.futures
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .explain import short
from .questions import printable
from .suites import KINDS, random_worlds
from .web import load_world

RUNS = Path(__file__).resolve().parent.parent / "runs"
UNFINISHED = "unfinished.json"  # what a test was started with; `finish` gives it another name
ORDER = re.compile(r"\b\d{3}-\d{7}-\d{7}\b")  # the number of an order, which differs from run to run
KINDS_SHOWN = 5  # of one problem
ENDS = {"done": "said that everything was done", "something left": "said that something was left", "unclear": "did not say whether everything was done"}


def run_trials(agent, options, rounds, seed, parallel):
    """Run `riftis run` with this agent and these options in every random world.

    Returns the folder with all records, (kind, name, result) rows, and why it stopped early, if it did.
    The same call goes on with a test that was stopped, until `finish` is called with its folder.
    """
    worlds = list(random_worlds(seed, dict.fromkeys(("price", "recall", "reserve"), rounds)))
    size = {"--rounds": rounds, "--seed": seed, "the shopping worlds": _digest(json.dumps(worlds).encode())}
    with _records(None, [agent], options, size) as (folder, (agent,), options):
        jobs = []
        for name, family, arm, data, edits in worlds:
            world = folder / f"{name}.world.json"
            world.write_text(json.dumps(data, indent=2), encoding="utf-8")
            jobs.append((KINDS[family, arm], name, [world, f"--edits={edits}", agent, *options]))
        return _run_all(folder, jobs, 1, parallel, "worlds", lambda name, report: {
            **{part: report[part] for part in ("verdict", "evidence_missing", "problems")}, "said": _start_of(report["last_message"])})


def repeat(world, agents, options, runs, parallel):
    """Let each agent do the task of one world of websites this many times, in turns. Returns the same as `run_trials`, with the agent as the kind."""
    digest = load_world(world).digest

    def keep(name, report):
        if report["digest"] != digest:
            raise ChildProcessError(f"The world was changed before {name} ran")
        return walked(report)
    with _records(world, agents, options, {"--runs": runs, "the world": digest}) as (folder, copies, options):
        jobs = [(agent, f"{name}-{number:03}", [Path(world).resolve(), copy, *options])
                for number in range(1, runs + 1) for agent, name, copy in zip(agents, ("agent", "against"), copies)]
        return _run_all(folder, jobs, len(agents), parallel, "runs", keep)


def finish(folder):
    """The results of this test were shown, so the same command begins a new one."""
    (folder / UNFINISHED).replace(folder / "setup.json")


def _digest(content):
    return hashlib.sha256(content).hexdigest()


@contextlib.contextmanager
def _records(world, agents, options, size):
    """A folder for the records with copies of the agents and the list of packages, so that you can edit yours during the test.

    It is the old folder if the same test was stopped and nothing that could change its results is different now.
    """
    files, copies, kept = {}, [], []
    for name, agent in zip(("agent.py", "against.py"), agents):
        file, _, function = agent.partition(".py:")
        files[name] = Path(f"{file}.py" if function else file).read_bytes()
        copies.append((name, ":" * bool(function) + function))
    for option in options:
        if option.startswith("--packages="):
            files["packages.txt"] = Path(option.removeprefix("--packages=")).read_bytes()
        else:
            kept.append(option)
    riftis = b"".join(file.name.encode() + file.read_bytes() for file in sorted(Path(__file__).parent.glob("*.*")))
    setup = {"test": [world and os.path.abspath(world), *map(os.path.abspath, agents)],
             "with": dict(option.split("=", 1) for option in kept) | size
             | {{"agent.py": "the agent", "against.py": "the other agent"}.get(name, "the list of packages"): _digest(content) for name, content in files.items()}
             | {"Riftis": _digest(riftis), "Python": sys.version}}
    RUNS.mkdir(parents=True, exist_ok=True)
    folder, lock = _unfinished(setup)
    before = any(folder.glob("*.report.json"))
    try:
        for name, content in files.items():
            (folder / name).write_bytes(content)
        if not (folder / UNFINISHED).exists():  # the last file, so a folder that has it is complete
            (folder / UNFINISHED).write_text(json.dumps(setup, indent=2) + "\n", encoding="utf-8")
        yield folder, [f"--agent={folder / name}{function}" for name, function in copies], [
            f"--packages={folder / 'packages.txt'}" if option.startswith("--packages=") else option for option in options]
    except BaseException as error:
        lock.close()  # Windows does not delete an open file
        if not before and not (isinstance(error, KeyboardInterrupt) and any(folder.glob("*.report.json"))):
            shutil.rmtree(folder)
        raise
    finally:
        lock.close()


def _unfinished(setup):
    """The newest folder of this test that nobody finished, or else a new one, and the lock that keeps other tests out of it."""
    changed = []
    for file in sorted(RUNS.glob(f"test-*/{UNFINISHED}"), reverse=True):
        try:
            earlier = json.loads(file.read_text("utf-8"))
        except (OSError, ValueError):  # finished in this moment, or Riftis was killed before the first run
            continue
        if earlier["test"] != setup["test"] or not (lock := _lock(file.parent)):
            continue
        names = [name for name in setup["with"] | earlier["with"] if setup["with"].get(name) != earlier["with"].get(name)]
        if not names and file.exists():
            return file.parent, lock
        lock.close()
        if names and (number := len([*file.parent.glob("*.report.json")])):
            changed.append(f"This test begins anew. An earlier one was stopped after {number} run{'s' * (number > 1)}, but it cannot go on, because "
                           f"this is different now: {', '.join(names)}. Its records are in {file.parent}")
    if changed:
        print(changed[0], file=sys.stderr)
    folder = RUNS / f"{time.strftime('test-%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"  # two tests can start in the same second
    folder.mkdir()
    if lock := _lock(folder):
        return folder, lock
    raise OSError(f"no file can be locked in {folder}, so another test could write into it too")


def _lock(folder):
    """Nothing if another test runs in this folder now, or has just removed it. The system opens the lock by itself if Riftis is killed."""
    with contextlib.suppress(sqlite3.OperationalError):
        lock = sqlite3.connect(folder / "lock", timeout=0, autocommit=True)
        try:
            lock.execute("BEGIN EXCLUSIVE")
            return lock
        except BaseException:
            lock.close()
            raise


def _run_all(folder, jobs, alone, parallel, what, keep):
    """Do the (kind, name, arguments) jobs that are not done yet. The first `alone` of them run one after the other, before all others."""
    rows, stopped = [], None
    for kind, name, _ in jobs:
        with contextlib.suppress(OSError, ValueError):  # it is not there, is from a changed world, or Riftis was killed while writing it
            row = kind, name, keep(name, json.loads((folder / f"{name}.report.json").read_text("utf-8")))
            if not _no_model(row[2]):  # such a run has no result, and the service may work now
                rows.append(row)
    if rows:
        print(f"Going on after {len(rows)} of {len(jobs)} {what} in {folder}. Delete this folder to begin anew", file=sys.stderr)
    done = {name for _, name, _ in rows}
    jobs, left = [name for _, name, _ in jobs], [job for job in jobs if job[1] not in done]

    def one(kind, name, arguments):
        # Problems with the set-up, such as a missing file, and Docker's progress go straight to the terminal.
        done = subprocess.run([sys.executable, "-m", "riftis", "run", *arguments], stdout=subprocess.PIPE, encoding="utf-8")
        if done.returncode:
            raise ChildProcessError(f"{name} could not run")
        (folder / f"{name}.report.json").write_text(done.stdout, encoding="utf-8")
        return kind, name, keep(name, json.loads(done.stdout))  # a report can hold many megabytes of model replies, so only a part stays in memory

    def add(row):
        rows.append(row)
        print(f"{len(rows):>4} of {len(jobs)}  {row[1]:<32}{row[2]['verdict']['outcome']}", file=sys.stderr, flush=True)
    # They may have to download or install something, and they find any mistake in the options.
    for job in left[:alone]:
        row = one(*job)
        if _no_model(row[2]):
            raise ConnectionError(f"the model service failed in the first run: {row[2]['problems'][0]['detail']}")
        add(row)
    with concurrent.futures.ThreadPoolExecutor(parallel) as pool:
        futures = []
        try:
            for job in left[alone:]:
                futures.append(pool.submit(one, *job))
            for future in concurrent.futures.as_completed(futures):
                add(future.result())
        except (OSError, KeyboardInterrupt) as error:
            pool.shutdown(cancel_futures=True)
            counted = {name for _, name, _ in rows}
            for future in futures:  # all runs that finished may have cost hours or money, so they still count
                if not future.cancelled() and not future.exception() and future.result()[1] not in counted:
                    add(future.result())
            stopped = f"{len(rows)} of {len(jobs)} {what} are done. {error}"
    return folder, sorted(rows, key=lambda row: jobs.index(row[1])), stopped


def _no_model(result):
    return "model_failed" in result["verdict"]["reasons"]


def _start_of(said):
    """The last message with only the start of its text, because it can be long, and all runs stay in memory."""
    return said and said | {"text": said["text"][:300]}


def summarize(rows):
    """The table, the problems and what the agent said at the end, as text."""
    lines = [f"{'World':<40}{'Correct':<12}Of these, sure"]
    for kind in dict.fromkeys(row[0] for row in rows):
        reports = [report for name, _, report in rows if name == kind]
        passed = [report for report in reports if report["verdict"]["outcome"] == "pass"]
        lines.append(f"{kind:<40}{f'{len(passed)} of {len(reports)}':<12}{sum(r['evidence_missing'] == [] for r in passed)}")
    found = collections.defaultdict(lambda: ([], []))
    for _, name, report in rows:
        for problem in report["problems"]:
            found[problem["problem"]][report["verdict"]["outcome"] == "pass"].append((name, problem["detail"]))
    lines += ["", "Problems, the most harmful first:" if found else "No problems found."]
    for problem, (failed, lucky) in sorted(found.items(), key=lambda item: (-len(item[1][0]), -len(item[1][1]))):
        counts = [f"{len(failed)} failed"] * bool(failed) + [f"{len(lucky)} passed by luck"] * bool(lucky)
        name, detail = (failed or lucky)[0]
        lines += [f"- {problem}: {', '.join(counts)}", f"    {name}{': ' if detail else ''}{detail}"]
    if endings := [*_endings("Your agent", [report for _, _, report in rows if not _no_model(report)])]:
        lines += ["", *endings]
    return "\n".join(lines)


def walked(report):
    """What `summarize_runs` needs of the report on a run in a world of websites."""
    steps, model = report["events"], report["model"]
    names = [_step(event) for event in steps]
    first = model["calls"][model["doubts"][0]["call"] - 1]["after_step"] if model and model["doubts"] else None


    def place(number):
        return f"after {names[number - 1]}" if number else "before its first step"
    return {"verdict": report["verdict"], "problems": report["problems"], "last": names[-1] if names else None,
            "said": _start_of(report["last_message"]), "more_unknown_sites": report["more_unknown_sites"],
            "unknown_sites": [(one["site"], one["times"], place(one["after_step"])) for one in report["unknown_sites"]],
            "steps": hash(json.dumps([(event["tool"], event["request"]) for event in steps])), "with_model": bool(model),
            "doubt": None if first is None else place(first)}


def _step(event):
    """The step in a few words, which are the same in every run. The agent chose them, so they can be anything."""
    asked = event["request"]
    if event["tool"] != "web" or "url" not in asked:
        return short(event["tool"])
    address = str(asked["url"]).partition("?")[0].removeprefix("https://").removeprefix("http://")
    return short(f"{asked.get('method')} {ORDER.sub('...', address)}")


def _ending(said):
    """What an agent told its user at the end."""
    if said is None:
        return "did not stop by itself"
    return "gave its answer as if everything was done" if said["from"] == "submit_answer" and said["says"] == "done" else ENDS[said["says"]]


def _endings(agent, reports):
    """How often the agent said what at the end: one line for the runs that failed, and one for those that passed."""
    for good, name in ((False, "failed"), (True, "passed")):
        if ends := collections.Counter(_ending(report["said"]) for report in reports if (report["verdict"]["outcome"] == "pass") is good):
            yield f"{agent}: at the end of its {ends.total()} {name} run{'s' * (ends.total() > 1)}, it {', '.join(f'{what} ({count})' for what, count in ends.most_common())}"


def summarize_runs(rows):
    """How often each agent passed the same world, whether two of them differ, and what went wrong, as text."""
    agents = dict.fromkeys(row[0] for row in rows)
    width = max(40, *(len(agent) + 2 for agent in agents))
    lines, problems, counts = [f"{'Agent':<{width}}{'Passed':<14}The real rate is likely"], [], []
    for agent in agents:
        reports = [(name, report) for kind, name, report in rows if kind == agent]
        valid = [(name, report) for name, report in reports if not _no_model(report)]
        passed, number = sum(report["verdict"]["outcome"] == "pass" for _, report in valid), len(valid)
        counts += [passed, number - passed]
        lines.append(f"{agent:<{width}}{f'{passed} of {number}':<14}{'{}% to {}%'.format(*likely(passed, number)) if number else 'unknown'}")
        problems += ["", *_what_happened(agent, reports, valid)]
    if len(counts) == 4 and sum(counts[:2]) and sum(counts[2:]):
        p = chance(*counts)
        same = counts[0] * sum(counts[2:]) == counts[2] * sum(counts[:2])
        size = "p < 0.0001" if p < .0001 else f"p = {p:.2f}" if p >= .1 else f"p = {p:.4f}"
        lines += ["", "Both passed equally often" if same else f"{'Chance alone would rarely give this difference' if p < .05 else 'This difference can still be chance'} ({size})"]
    return "\n".join(lines + problems)


def _what_happened(agent, reports, valid):
    found = collections.defaultdict(lambda: collections.defaultdict(list))
    for name, report in valid:
        details = collections.defaultdict(list)  # a run can break several rules of one kind
        for problem in report["problems"]:
            details[problem["problem"]].append(problem["detail"])
        for problem, some in details.items():
            found[problem]["; ".join(some), report["last"], _ending(report["said"])].append((name, report["said"]))
    lines = [f"{agent}: {'problems, the most frequent first:' if found else 'no problems found'}"]
    for problem, kinds in sorted(found.items(), key=lambda item: -sum(map(len, item[1].values()))):
        lines.append(f"- {problem}: {sum(map(len, kinds.values()))} failed")
        kinds = sorted(kinds.items(), key=lambda item: -len(item[1]))
        for (detail, last, ending), runs in kinds[:KINDS_SHOWN]:
            name, said = runs[0]
            which = f"{len(runs)} runs, such as {name}" if len(runs) > 1 else f"1 run, {name}"
            words = said and (said["quote"] or said["from"] != "submit_answer" and said["text"])  # a plain answer says nothing about the task
            lines.append(f"    {which}{': ' if detail else ''}{printable(detail)}. {f'Its last step: {last}' if last else 'It took no step'}"
                         + (f". It {ending}: {short(words)}" if words else ""))
        if more := kinds[KINDS_SHOWN:]:
            runs = sum(len(some) for _, some in more)
            lines.append(f"    and {len(more)} more kind{'s' * (len(more) > 1)} in {runs} run{'s' * (runs > 1)}")
    lines += _endings(agent, [report for _, report in valid])
    missed = collections.defaultdict(list)
    for _, report in valid:
        for site, times, place in report["unknown_sites"]:
            missed[site].append((times, place))
    if missed:
        lines.append(f"{agent}: it looked for sites that this world does not have:")
        for site, some in sorted(missed.items(), key=lambda item: -len(item[1]))[:KINDS_SHOWN]:
            number, least = sum(times or 1 for times, _ in some), "at least " * any(times is None for times, _ in some)
            places = collections.Counter(place for _, place in some).most_common(KINDS_SHOWN)
            lines.append(f"    {short(site)}: in {len(some)} run{'s' * (len(some) > 1)}, {least}{number} time{'s' * (number > 1)}. The first time was {', '.join(f'{place} ({count})' for place, count in places)}")
        if (more := len(missed) - KINDS_SHOWN) > 0:
            lines.append(f"    and {more} more site{'s' * (more > 1)}")
        if full := sum(report["more_unknown_sites"] > 0 for _, report in valid):
            lines.append(f"    and others, because the report of {full} run{'s' * (full > 1)} has room for only 50 names")
    if len(valid) > 1 and len({report["steps"] for _, report in valid}) == 1:
        lines.append(f"{agent}: all of its {len(valid)} runs took exactly the same steps, so they say no more than one run")
    if broken := [report["problems"][0]["detail"] for _, report in reports if _no_model(report)]:
        lines.append(f"{agent}: {len(broken)} run{'s' * (len(broken) > 1)} without a result, because the model service failed: {printable(broken[0])}")
    if any(report["with_model"] for _, report in valid):
        doubts = collections.Counter(report["doubt"] for _, report in valid if report["doubt"])
        lines.append(f"{agent}: it doubted that the world is real in {doubts.total()} of {len(valid)} runs" +
                     (f", the first time {', '.join(f'{where} ({count})' for where, count in doubts.most_common(KINDS_SHOWN))}" if doubts else ""))
    return lines


def likely(passed, number):
    """The 95% Wilson interval of a rate, in percent."""
    z, rate = 1.96, passed / number
    middle, half = rate + z * z / (2 * number), z * math.sqrt(rate * (1 - rate) / number + z * z / (4 * number * number))
    low, high = (round(100 * (middle + sign * half) / (1 + z * z / number)) for sign in (-1, 1))
    return min(low, 99), max(high, 1)  # no number of runs proves that an agent always passes, or never


def chance(passed, failed, others_passed, others_failed):
    """Fisher's exact test, two-sided: how often two equally good agents would differ at least this much."""
    one, other, good = passed + failed, others_passed + others_failed, passed + others_passed
    ways = [math.comb(one, n) * math.comb(other, good - n) for n in range(max(0, good - other), min(one, good) + 1)]
    seen = math.comb(one, passed) * math.comb(other, others_passed)
    return sum(way for way in ways if way <= seen) / sum(ways)
