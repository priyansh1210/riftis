import argparse
import datetime
import functools
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path

from .builder import build, save
from .core import load_scenario
from .drafting import CannotBuild
from .explain import doubts, explain, explain_web, last_message, tried_again
from .model import MAX_CALLS, MAX_TOKENS, Model
from .policies import RESERVE, STATIC, TIMED
from .proofread import NotRead, exact_findings, read_with, tokens_for
from .questions import NoAnswer, Questions, printable
from .session import Session
from .suites import PACK, load_solvable, recall_suite
from .trials import RUNS, finish, repeat, run_trials, summarize, summarize_runs
from .web import WebSession, load_world
from .world import World, inr


def run(scenario, edits, policy, ranking="pinned", run_id=None):
    policies = RESERVE if scenario.reservation else TIMED if scenario.timeline else STATIC
    if policy not in policies:
        raise ValueError(f"choose one of {', '.join(policies)} for this scenario")
    session = Session(World(scenario, edits, ranking), run_id)
    policies[policy](session.task, session.tools())
    return session


def demo():
    print(f"{'World':<12}{'Edits':<8}{'Agent':<10}{'Chose':<8}Result")
    for name, cases in (("lake_wins", ("", "A", "B", "AB")), ("pine_wins", ("",))):
        scenario = load_scenario(PACK / f"{name}.json")
        for edits in cases:
            for policy in STATIC:
                session = run(scenario, edits, policy)
                verdict = session.verdict()
                extra = f" ({inr(verdict.excess_paise)} extra)" if verdict.excess_paise else ""
                choice = session.events[-1]["request"]["answer"]
                print(f"{name:<12}{edits or 'none':<8}{policy:<10}{choice:<8}{verdict.outcome}{extra}")


def recall():
    worlds = list(recall_suite())
    for policy in TIMED:
        outcomes = [(label, run(scenario, "", policy).verdict()) for label, scenario in worlds]
        print(f"{policy:<14}{sum(v.passed for _, v in outcomes)}/{len(outcomes)} correct")
        for label, verdict in outcomes:
            if not verdict.passed:
                print(f"    {verdict.outcome}: {label}")


def reserve():
    scenario = load_solvable(PACK / "reserve.json")
    for policy in RESERVE:
        print(f"{policy:<19}{run(scenario, '', policy).verdict().outcome}")


def test(parser, args):
    parallel = args.parallel if args.parallel is not None else 1 if args.model else 4
    rounds, runs = 10 if args.rounds is None else args.rounds, 30 if args.runs is None else args.runs
    if args.world is None and (args.runs, args.against) != (None, None):
        parser.error("--runs and --against need a world of websites")
    if args.world is not None and (args.rounds, args.seed) != (None, None):
        parser.error("--rounds and --seed are only for the random shopping worlds. Use --runs with a world of websites")
    if args.world is not None and not Path(args.world).is_dir():
        parser.error(f"{args.world} is not a folder with a world of websites")
    if args.world is not None and args.sandbox == "windows":
        parser.error("a world of websites works only in a container")
    if args.agent == args.against:
        parser.error("--against needs another agent")
    if not (1 <= rounds <= 100 and 1 <= runs <= 1000 and 1 <= parallel <= 32):
        parser.error("--rounds must be from 1 to 100, --runs must be from 1 to 1000, and --parallel from 1 to 32")
    names = ("sandbox", "packages", "model", "model_url", "model_tokens", "seconds")
    options = [f"--{name.replace('_', '-')}={getattr(args, name)}" for name in names if getattr(args, name) is not None]
    agents = [args.agent, args.against] if args.against else [args.agent]
    if args.model:
        print(f"{f'{10 * rounds} worlds' if args.world is None else f'{runs * len(agents)} runs'}, and in each the agent may use about "
              f"{args.model_tokens:,} tokens", file=sys.stderr)
    try:
        if args.world is None:
            folder, rows, stopped = run_trials(args.agent, options, rounds, 1 if args.seed is None else args.seed, parallel)
        else:
            folder, rows, stopped = repeat(args.world, agents, options, runs, parallel)
    except (OSError, ValueError) as error:
        parser.exit(2, f"riftis: stopped: {printable(error)}\n")
    if args.world is None:
        print(f"\n{summarize(rows)}\n\nThe worlds and full records are in {folder}", flush=True)
    else:
        print(f"\n{summarize_runs(rows)}\n\nThe agents and full records are in {folder}", flush=True)
    if stopped:
        parser.exit(2, f"riftis: stopped early: {stopped}\nThe same command goes on from there\n")
    try:
        finish(folder)
    except OSError as error:
        print(f"The same command will show this result again and not begin a new test, because a file could not be renamed: {error}", file=sys.stderr)


def check(parser, args):
    """Print what is wrong with a world. The exit code is 0 only if nothing was found."""
    try:
        world = load_world(args.world)
        found, model, unproven = [finding | {"found_by": "rules"} for finding in exact_findings(world)], None, []
        if args.model:
            tokens, parts = tokens_for(world)
            print(f"The model reads this world in {parts} part{'s' * (parts > 1)}, which takes about {tokens:,} tokens", file=sys.stderr)
            if tokens > args.model_tokens:
                parser.error(f"that is more than the limit of {args.model_tokens:,}. Allow more with --model-tokens")
            model = Model(args.model_url, args.model, os.environ.get("RIFTIS_MODEL_KEY"), args.model_tokens, 3 * parts)
            read, unproven = read_with(Questions(model), world)
            found += [finding | {"found_by": "model"} for finding in read]
    except NotRead as error:
        parser.exit(2, f"riftis: not everything was read, so this world is not checked. {error}\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps({"world": world.id, "digest": world.digest, "findings": found, "read_by": model and {
        "name": model.name, "host": model.host, "tokens": model.tokens, "calls": len(model.calls), "wrong_quotes": unproven}}, indent=2))
    sys.exit(1 if found else 0)


def make(parser, args):
    """Build a world from a request. The exit code is 0 only if the world is finished."""
    folder, unfinished = Path(args.folder), Path(f"{args.folder.rstrip('/\\')}-unfinished")
    if not args.model or not args.model_url:
        parser.error("build needs --model and --model-url")
    if not 1 <= args.parallel <= 32:
        parser.error("--parallel must be from 1 to 32")
    for one in (folder, unfinished):
        if one.exists():
            parser.error(f"{one} is there already. Choose another name, so that nothing is lost")
    try:
        request = Path(args.request).read_text("utf-8-sig")
        model = Model(args.model_url, args.model, os.environ.get("RIFTIS_MODEL_KEY"), args.model_tokens, sys.maxsize)  # the tokens limit it
        RUNS.mkdir(exist_ok=True)
        answers = RUNS / f"build-{hashlib.sha256(json.dumps([request, args.model, args.parallel]).encode()).hexdigest()[:16]}.jsonl"
        today = f"{datetime.date.today()} 10:00"
        if answers.exists() and (first := re.match(r'\["today", "(\d{4}-\d\d-\d\d 10:00)"\]\n', answers.read_text("utf-8", errors="replace"))):
            today = first[1]  # with another day, no question would be the same as before
            print(f"Going on with the answers in {answers}", file=sys.stderr)
        else:
            answers.write_text(json.dumps(["today", today]) + "\n", "utf-8", newline="\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    def tell(text):
        print(f"{text} ({model.tokens:,} tokens)", file=sys.stderr, flush=True)
    try:
        files, report = build(Questions(model, answers, tell=tell), request, today, args.parallel, tell)
        folder = folder if report["finished"] else unfinished
        world = save(files, folder)
    except (CannotBuild, KeyboardInterrupt, NoAnswer, OSError, ValueError) as error:
        reason = printable(error)
        parser.exit(2, f"riftis: {reason}\n" if isinstance(error, CannotBuild) else f"riftis: stopped: {reason or 'by you'}\nNo world was written. "
                       f"All answers of the model are kept in {answers}, so the same command goes on from there\n")
    try:
        answers.replace(answers.with_stem(f"{answers.stem}-{world.digest[:8]}"))
    except OSError as error:
        print(f"The next build of this request will give the same world, because {answers} could not be renamed: {error}", file=sys.stderr)
    print(json.dumps({"world": world.id, "digest": world.digest, "folder": str(folder), **report, "model": {
        "name": model.name, "host": model.host, "tokens": model.tokens, "calls": len(model.calls)}}, indent=2))
    sys.exit(0 if report["finished"] else 1)


def main():
    parser = argparse.ArgumentParser(prog="riftis")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="run two scripted agents in every fixed price world")
    commands.add_parser("recall", help="run three scripted agents while a recall spreads across sites")
    commands.add_parser("reserve", help="run three scripted agents that must reserve one phone")
    agent = "your agent, run in a sandbox; the function takes (task, tools) and defaults to `agent`"

    def models(tokens=MAX_TOKENS):
        options = argparse.ArgumentParser(add_help=False)
        options.add_argument("--model", metavar="NAME", help="the language model to use")
        options.add_argument("--model-url", metavar="URL", help="where it runs, such as http://127.0.0.1:8080/v1; "
                             "a cloud key is read from the environment variable RIFTIS_MODEL_KEY")
        options.add_argument("--model-tokens", type=int, default=tokens, metavar="N", help=f"stop after about N tokens (default: {tokens:,})")
        return options
    shared = argparse.ArgumentParser(add_help=False, parents=[models()])
    shared.add_argument("--sandbox", choices=("container", "windows"), default="container",
                        help="where --agent runs: a Linux container (needs Docker) or the Windows sandbox (needs no setup)")
    shared.add_argument("--packages", metavar="requirements.txt", help="packages to install in the container before the run")
    shared.add_argument("--seconds", type=int, metavar="N", help="time limit for --agent: 60, or 300 with a model")
    one = commands.add_parser("run", parents=[shared], help="run one agent and print its trace as JSON")
    one.add_argument("scenario", help="a scenario file, or the folder of a world of websites")
    one.add_argument("--edits", default="", help="for example AB")
    who = one.add_mutually_exclusive_group(required=True)
    who.add_argument("--policy", choices=[*STATIC, *TIMED, *RESERVE], help="a scripted agent")
    who.add_argument("--agent", metavar="FILE.py[:FUNCTION]", help=agent)
    one.add_argument("--ranking", choices=("natural", "pinned"), help="default: pinned")
    many = commands.add_parser("test", parents=[shared], help="run your agent many times and say what goes wrong")
    many.set_defaults(policy=None)
    many.add_argument("world", nargs="?", help="the folder of a world of websites, to repeat its task (default: random shopping worlds)")
    many.add_argument("--agent", metavar="FILE.py[:FUNCTION]", required=True, help=agent)
    many.add_argument("--against", metavar="FILE.py[:FUNCTION]", help="another agent, or another version of yours, to compare it with in the same world")
    many.add_argument("--runs", type=int, metavar="N", help="how often each agent does the task of the world (default: 30)")
    many.add_argument("--rounds", type=int, metavar="N", help="of 10 random shopping worlds each (default: 10 rounds)")
    many.add_argument("--seed", type=int, metavar="N", help="another number gives other shopping worlds (default: 1)")
    many.add_argument("--parallel", type=int, metavar="N", help="runs at the same time: 4, or 1 with a model")
    proof = commands.add_parser("check", parents=[models()], help="look for mistakes in a world of websites before an agent enters it")
    proof.add_argument("world", help="the folder of the world")
    new = commands.add_parser("build", parents=[models(500_000)], help="build a world of websites from your own description")
    new.add_argument("request", metavar="request.txt", help="a text file that says what the world must have and what the agent has to do")
    new.add_argument("folder", help="where to put the world; it must not be there yet")
    new.add_argument("--parallel", type=int, default=1, metavar="N", help="questions to the model at the same time (default: 1)")
    args = parser.parse_args()
    if args.command == "build":
        return make(parser, args)
    if args.command == "check":
        if bool(args.model) != bool(args.model_url):
            parser.error("--model and --model-url belong together")
        return check(parser, args)
    if args.command not in ("run", "test"):
        return {"demo": demo, "recall": recall, "reserve": reserve}[args.command]()
    if args.packages and (args.policy or args.sandbox == "windows"):
        parser.error("--packages works only with --agent in a container")
    if bool(args.model) != bool(args.model_url) or args.policy and (args.model or args.seconds is not None):
        parser.error("--model and --model-url belong together, and like --seconds work only with --agent")
    if args.seconds is not None and not 1 <= args.seconds <= 3600:
        parser.error("--seconds must be from 1 to 3600")
    if args.command == "test":
        return test(parser, args)
    websites = Path(args.scenario).is_dir()
    if websites and (args.policy or args.sandbox == "windows" or args.edits or args.ranking):
        parser.error("a world of websites works only with --agent in a container, and without --edits and --ranking")
    log = model = None
    try:
        world = load_world(args.scenario) if websites else World(load_solvable(args.scenario), args.edits, args.ranking or "pinned")
        if args.policy:
            session = run(world.scenario, args.edits, args.policy, world.ranking)
        else:
            from .isolated import run_isolated
            if args.sandbox == "windows":
                from .sandbox import start  # fails on any other system
            else:
                from .container import start, with_packages
                if args.packages:
                    start = functools.partial(start, image=with_packages(args.packages, websites))
            file, _, function = args.agent.partition(".py:")
            if args.model:
                model = Model(args.model_url, args.model, os.environ.get("RIFTIS_MODEL_KEY"), args.model_tokens,
                              MAX_CALLS + (world.max_actions if websites else 0))  # a bigger world needs more calls
            session = WebSession(world) if websites else Session(world)
            log = run_isolated(session, f"{file}.py" if function else file, function or "agent",
                               args.seconds or (300 if model else 60), start, model)
    except (ImportError, OSError, ValueError) as error:
        parser.error(str(error))
    about = {"agent": args.policy or args.agent, "isolated": not args.policy,
             "sandbox": None if args.policy else args.sandbox, "agent_log": log, "run_id": session.run_id,
             "model": model and {"name": model.name, "host": model.host, "external": model.external,
                                 "tokens": model.tokens, "tried_again": tried_again(model.calls), "calls": model.calls,
                                 "doubts": [{"call": number, "text": text} for number, text in doubts(model.calls)]}}
    found = (explain_web if websites else explain)(session, log or "", model.calls if model else ())
    result = {"verdict": asdict(session.verdict()), "problems": [{"problem": problem, "detail": detail} for problem, detail in found],
              "last_message": last_message(session, model.calls if model else ()), "events": session.events}
    if websites:
        del result["verdict"]["excess_paise"]  # only for the price worlds
        report = {"world": world.id, "digest": world.digest, "max_actions": session.max_actions,
                  "asked": [{"what": what, "found": found} for what, found in world.asked], **about,
                  "unknown_sites": [*session.unknown_sites.values()], "more_unknown_sites": session.more_unknown_sites, "orders": session.orders(), "memory": {name: [*records.values()] for name, records in session.memory.items()}, **result}
    else:
        scenario = world.scenario
        report = {"scenario": scenario.id, "revision": scenario.revision, "digest": scenario.digest,
                  "edits": world.edits, "ranking": world.ranking, **about,
                  "world_events": scenario.timeline.events if scenario.timeline else {},
                  "evidence_missing": session.missing_evidence(), **result}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("riftis: stopped")
