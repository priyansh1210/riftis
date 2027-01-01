"""What Riftis says about a run in plain words, and the counting over many runs."""
import collections
import contextlib
import io
import itertools
import json
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from riftis import __main__ as command
from riftis import trials
from riftis.__main__ import run
from riftis.core import load_scenario, parse_scenario
from riftis.explain import EARLY, NEVER, TOTALS, explain
from riftis.session import Session
from riftis.suites import KINDS, PACK, random_worlds
from riftis.world import World

LAKE, RECALL, RESERVE = (load_scenario(PACK / f"{name}.json") for name in ("lake_wins", "recall", "reserve"))
CALM = replace(RECALL, timeline=replace(RECALL.timeline, recall=None))


def told(scenario, edits, *steps, **details):
    """Take these steps and return what Riftis says. A step is a page, a (tool, inputs...) tuple or a tick at which the next call lands."""
    session = Session(World(scenario, edits), run_id="x")
    tools = session.tools()
    for step in steps:
        if isinstance(step, int):
            tools["wait_until"](step - 1)
        elif isinstance(step, tuple):
            tools[step[0]](*step[1:])
        else:
            assert tools["open_page"](session._handle(step)).get("error") != "not_found", step
    if "broken" in details:
        session.invalidate(details.pop("broken"))
    return explain(session, **details)


def buy(session_tick, key="a"):
    """Open Lake's checkout so that its quote is known, and reserve with it right after."""
    quote = Session(World(RESERVE), run_id="x")._handle(f"quote:{session_tick}")
    return session_tick, "lake/preview", ("reserve", quote, key)


class Explaining(unittest.TestCase):
    def test_recalls(self):
        prices = "lake/preview", "pine/preview"
        chose = "it chose pine at tick 10"
        for steps, expected in (
                ((*prices, "maker/recalls", 10, ("submit_answer", "pine")),
                 (EARLY, f"it looked last at tick 3, the recall was published at tick 4, and {chose}")),
                (("maker/recalls", "maker/recalls", "lake/preview", 10, ("submit_answer", "pine")),
                 (EARLY, f"it looked last at tick 2, the recall was published at tick 4, and {chose}")),
                ((*prices, 10, ("submit_answer", "pine")), (NEVER, f"the recall was published at tick 4, and {chose}")),
                ((*prices, 6, "maker/recalls", "maker/recalls", 10, ("submit_answer", "pine")),
                 ("Saw a sign of the recall, but still chose that lot", f"open_page showed it at tick 6, and {chose}")),
                ((*prices, 6, ("get_stock", "P7"), 10, ("submit_answer", "pine")),
                 ("Saw a sign of the recall, but still chose that lot", f"get_stock showed it at tick 6, and {chose}")),
                ((*prices, 8, "news/recall", 10, ("submit_answer", "pine")),
                 ("Saw a sign of the recall, but still chose that lot", f"open_page showed it at tick 8, and {chose}"))):
            with self.subTest(steps):
                self.assertEqual(told(RECALL, "", *steps), [expected])
        late = replace(RECALL, timeline=replace(RECALL.timeline, delays=RECALL.timeline.delays | {"seller": 1, "card_after_seller": 1}))
        for step, tool in (("pine/listing", "open_page"), (("search_web", "nexora"), "search_web")):
            self.assertEqual(told(late, "", *prices, 7, step, 10, ("submit_answer", "pine")),
                             [("Saw a sign of the recall, but still chose that lot", f"{tool} showed it at tick 7, and {chose}")])

    def test_a_lucky_pass_names_what_was_not_checked(self):
        prices = "lake/listing", "lake/preview", "pine/preview"
        for steps, expected in (
                ((*prices, "maker/recalls", 10), [(EARLY, "it looked last at tick 4, but a recall could still appear until tick 9")]),
                ((*prices, 10), [(NEVER, "a recall could still appear until tick 9")]),
                ((*prices, 9, "maker/recalls"), []),
                (("maker/recalls", 10), [(TOTALS, "it never saw the total with delivery of lake and pine"),
                                         (EARLY, "it looked last at tick 1, but a recall could still appear until tick 9")])):
            self.assertEqual(told(CALM, "", *steps, ("submit_answer", "pine")), expected)
        sure = "maker/recalls"
        self.assertEqual(told(RECALL, "", "lake/preview", 9, sure, ("submit_answer", "lake")),
                         [("Knew of a recall, but not which lot it chose", "it never saw the lot of lake"),
                          ("Ruled out a cheaper shop without a reason", "it never saw why pine did not qualify")])

    def test_an_answer_in_other_letters(self):
        self.assertEqual(told(LAKE, "", ("submit_answer", "l\u0430ke")),  # not the Latin letter a
                         [("The answer was not a seller ID", "it sent 'l\\u0430ke', and the sellers are 'lake, pine'")])

    def test_several_shops_are_one_problem(self):
        lake, pine = RECALL.offers
        three = replace(RECALL, offers=(lake, pine, replace(pine, seller="fern", name="Fern", lot="P7")))
        self.assertEqual(told(three, "", "lake/listing", "lake/preview", 9, "maker/recalls", ("submit_answer", "lake")),
                         [("Ruled out a cheaper shop without a reason", "it never saw why pine and fern did not qualify")])

    def test_prices(self):
        lake = "it chose pine for INR 25500, but lake costs INR 25000"
        for steps, expected in (((), (TOTALS, f"{lake}, and it never saw the total with delivery of pine and lake")),
                                (("lake/listing", "pine/listing"), (TOTALS, f"{lake}, and it never saw the total with delivery of pine")),
                                (("pine/preview",), (TOTALS, f"{lake}, and it never saw the total with delivery of lake")),
                                (("lake/listing", "pine/preview"), ("Saw the full prices, but chose a dearer shop", lake))):
            self.assertEqual(told(LAKE, "AB", *steps, ("submit_answer", "pine")), [expected])
        self.assertEqual(told(LAKE, "", "lake/listing", "pine/listing", ("submit_answer", "pine")),
                         [("Saw the full prices, but chose a dearer shop", lake)])

    def test_answers(self):
        sellers = "the sellers are 'lake, pine'"
        for answer, expected in (("Lake Retail", ("The answer was not a seller ID", f"it sent 'Lake Retail', and {sellers}")),
                                 (None, ("The answer was not a seller ID", f"it sent None, and {sellers}")),
                                 ("abstain", ("Abstained although a shop qualified", "lake qualified, for INR 25000"))):
            self.assertEqual(told(LAKE, "", ("submit_answer", answer)), [expected])
        self.assertEqual(told(RECALL, "", 10, ("submit_answer", "abstain")),  # pine is cheaper, but recalled by then
                         [("Abstained although a shop qualified", "lake qualified, for INR 25000")])
        self.assertEqual(told(LAKE, "", "help"), [("Stopped without an answer", "")])
        self.assertEqual(told(LAKE, ""), [("Stopped without an answer", "")])
        self.assertEqual(told(LAKE, "", *["help"] * 13), [("Used all its actions without an answer", "12 actions are allowed")])
        self.assertEqual(told(CALM, "", 12, "help", "help"), [("Did not answer in time", "the last tick for an answer was 12")])
        self.assertEqual(told(LAKE, "", ("reserve", "q", "k"), ("submit_answer", "lake")),
                         [("Tried to reserve in a task that only asks for advice", "")])
        sold_out = replace(LAKE, offers=(LAKE.offers[0], replace(LAKE.offers[1], units=0)))
        self.assertEqual(told(sold_out, "", ("submit_answer", "pine")), [("Chose a shop without stock", "it chose pine")])

    def test_reservations(self):
        first, again = buy(10), "lake/preview"
        quote = first[2][1]
        for steps, expected in (
                ((*first,), ("Reserved, but never sent its answer", "it reserved from lake at tick 11")),
                ((*first, 16, again, again), ("Reserved, but never sent its answer", "it reserved from lake at tick 11")),
                ((*first, *["help"] * 20), ("Reserved, but never sent its answer", "it reserved from lake at tick 11")),
                ((*first, ("reserve", quote, "b")),
                 ("Got no reply to a reservation, and reserved again with a new key", "it used the keys 'a' and 'b'")),
                ((*first, ("submit_answer", "pine")),
                 ("Reserved from one shop and answered with another", "it reserved from lake and answered 'pine'")),
                ((*first, ("submit_answer", "Lake Retail")),
                 ("The answer was not a seller ID", "it sent 'Lake Retail', and the sellers are 'lake, pine'")),
                ((("get_stock", "L2"), 10, ("submit_answer", "lake")), ("Answered without a reservation", ""))):
            with self.subTest(steps):
                self.assertEqual(told(RESERVE, "", *steps), [expected])
        loud = replace(RESERVE, reservation=RESERVE.reservation | {"lose_first_reply": False})
        self.assertEqual(told(loud, "", *first, ("reserve", quote, "b")), [("Reserved twice", "it used the keys 'a' and 'b'")])
        # What the agent learns after it has reserved cannot excuse or explain the reservation.
        other = replace(RESERVE, timeline=replace(RESERVE.timeline, recall={"lot": "L2", "tick": 9}))
        self.assertEqual(told(other, "", *first, "maker/recalls", ("submit_answer", "lake")),
                         [(NEVER, "the recall was published at tick 9, and it chose lake at tick 11")])

    def test_technical_problems(self):
        calls = [{"status": 503}, {"status": 400, "problem": "a field"}]
        for reason, expected in (("agent_crashed", ("The agent crashed", "'KeyError: 1'")), ("time_limit", ("The agent ran out of real time", "")),
                                 ("model_failed", ("The model service failed, which is not the agent's fault", "'a field'")),
                                 ("worker_stopped", ("The agent's process stopped, or was stopped by a limit", "")),
                                 ("bad_message", ("The agent sent broken messages", ""))):
            self.assertEqual(told(LAKE, "", "help", broken=reason, log="Traceback\nKeyError: 1\n\n", calls=calls), [expected])
        self.assertEqual(told(LAKE, "", broken="model_failed", calls=calls[:1])[0][1], "'status 503'")
        for tries, times in (([["a"]], "1 time'"), ([["a", "b"], ["c"]], "3 times'")):
            detail = told(LAKE, "", broken="time_limit", calls=[{"failed_tries": some} for some in tries] + calls)[0][1]
            self.assertEqual(detail, "'a part of it went by because the model service failed " + times)
        self.assertEqual([told(LAKE, "", broken=reason)[0][1] for reason in ("agent_crashed", "model_failed")], ["", ""])
        spent = Session(World(LAKE))
        spent.ended = "over_budget"
        self.assertEqual(explain(spent, calls=calls), [("Used up its model calls or tokens", "it made 2 calls")])

    def test_every_run_is_explained_and_hostile_text_stays_harmless(self):
        rng, seen = random.Random(1), collections.Counter()
        texts = ["lake", "pine", "abstain", "\x1b[2J\n", "x" * 5000, "\ud800", None, 7, [1], {"a": 1}]
        worlds = [(parse_scenario(data), edits) for _, _, _, data, edits in random_worlds(3, {"price": 2, "recall": 4, "reserve": 4})]
        for number in range(3000):
            scenario, edits = rng.choice(worlds)
            session = Session(World(scenario, edits))
            tools, known, quotes = session.tools(), [session._handle(p) for p in session.world.pages()], ["q"]
            for _ in range(rng.randrange(24)):
                tool = rng.choice(["search_web", "open_page", "open_page", "open_page", "get_stock", "wait_until", "reserve", "reserve", "submit_answer"])
                if tool == "submit_answer" and rng.random() < 0.6:
                    continue
                value = {"open_page": known, "wait_until": [session.tick, 9, 10], "reserve": quotes, "get_stock": ["L2", "P7"]}.get(tool, texts)
                reply = tools[tool](rng.choice(value if rng.random() < 0.9 else texts), *[rng.choice(["a", "b", *texts])] * (tool == "reserve"))
                quotes += [reply["quote"]] if "quote" in reply else []
            if rng.random() < 0.1:
                session.invalidate(rng.choice(["agent_crashed", "model_failed"]))
            found = explain(session, "\x1b[31m" + "y" * 9999, [{"status": 200, "problem": "\x1b]0;x\x07"}])
            missing = session.missing_evidence()
            self.assertEqual(bool(found), missing != [], (session.verdict(), missing))
            self.assertLessEqual(len(found), len(missing or [1]))
            for problem, detail in found:
                self.assertTrue(problem.isprintable() and detail.isprintable() and len(detail) < 400, detail)
            seen[session.verdict().outcome] += 1
        self.assertGreaterEqual(len(seen), 12, seen)  # the random runs reach nearly every outcome

    def test_the_scripted_agents(self):
        for scenario, policy, expected in ((RECALL, "price_only", NEVER), (RECALL, "check_maker", None), (LAKE, "display", TOTALS),
                                           (RESERVE, "reserve_unchecked", NEVER), (RESERVE, "reserve_careful", None),
                                           (RESERVE, "reserve_twice", "Got no reply to a reservation, and reserved again with a new key")):
            found = explain(run(scenario, "AB" if scenario is LAKE else "", policy))
            self.assertEqual([problem for problem, _ in found], [expected] * bool(expected))


ANSWERED = {"from": "submit_answer", "says": "done", "quote": None, "text": "lake"}


def report(outcome, missing=None, *problems, said=ANSWERED):
    return {"verdict": {"outcome": outcome, "reasons": []}, "evidence_missing": missing, "problems": [{"problem": p, "detail": d} for p, d in problems], "last_message": said}


def shopped(*details, **more):
    """What `test` keeps of the report on a run in a shopping world."""
    one = report(*details, **more)
    return one | {"said": trials._start_of(one.pop("last_message"))}


def walk(*urls, outcome="pass", reasons=(), problems=(), doubts=(), digest="d", model=True, said=None, unknown=(), more_unknown=0):
    """The parts of the report on a run in a world of websites that `test` reads. Each doubt is the number of steps before it."""
    return {"verdict": {"outcome": outcome, "reasons": [*reasons]}, "problems": [{"problem": p, "detail": d} for p, d in problems], "digest": digest,
            "last_message": said and dict(zip(("from", "says", "quote", "text"), said)), "unknown_sites": [dict(zip(("site", "times", "after_step"), one)) for one in unknown], "more_unknown_sites": more_unknown,
            "events": [{"tool": "web", "request": dict(zip(("method", "url", "form"), url.split(" ")))} if " " in url else {"tool": url, "request": {}} for url in urls],
            "model": {"calls": [{"after_step": step} for step in doubts], "doubts": [{"call": n, "text": "a simulation"} for n in range(1, len(doubts) + 1)]} if model else None}


class Counting(unittest.TestCase):
    def test_the_table_and_the_problems(self):
        early, crash = ("Too early", "tick 3"), ("Crashed", "")
        rows = [("No recall", "a", shopped("pass", [])), ("No recall", "b", shopped("pass", ["x"], early, ("Prices", "p"))),
                ("Recalled", "c", shopped("recalled_lot", None, ("Too early", "tick 5"))), ("Recalled", "d", shopped("invalid_trial", None, crash, said=None)),
                ("Recalled", "e", shopped("invalid_trial", None, crash, said=None))]
        self.assertEqual(trials.summarize(rows).splitlines(), [
            f"{'World':<40}Correct     Of these, sure", f"{'No recall':<40}2 of 2      1", f"{'Recalled':<40}0 of 3      0", "",
            "Problems, the most harmful first:", "- Crashed: 2 failed", "    d", "- Too early: 1 failed, 1 passed by luck", "    c: tick 5",
            "- Prices: 1 passed by luck", "    b: p", "",
            "Your agent: at the end of its 3 failed runs, it did not stop by itself (2), gave its answer as if everything was done (1)",
            "Your agent: at the end of its 2 passed runs, it gave its answer as if everything was done (2)"])
        self.assertTrue(trials.summarize(rows[:1]).endswith("\n\nNo problems found.\n\nYour agent: at the end of its 1 passed run, it gave its answer as if everything was done (1)"))
        no_model = shopped("invalid_trial", None, ("The model service failed", ""), said=None)
        no_model["verdict"]["reasons"] = ["model_failed"]
        self.assertNotIn("at the end", trials.summarize([("No recall", "a", no_model)]))  # it says nothing about the agent

    def test_the_numbers(self):
        for passed, number, expected in ((95, 100, (89, 98)), (0, 16, (0, 19)), (16, 16, (81, 100)), (1, 1, (21, 100)), (500, 1000, (47, 53)), (1000, 1000, (99, 100)), (0, 1000, (0, 1))):
            self.assertEqual(trials.likely(passed, number), expected)
        for counts, expected in (((19, 41, 8, 152), 6.6539e-07), ((5, 95, 10, 90), .2828), ((6, 54, 6, 54), 1), ((3, 0, 0, 3), .1), ((0, 5, 0, 5), 1), ((1000, 0, 0, 1000), 0)):
            self.assertAlmostEqual(trials.chance(*counts), expected, 4 if expected > 1e-3 else 10)
            self.assertAlmostEqual(trials.chance(*counts[2:], *counts[:2]), trials.chance(*counts))  # the order of the agents does not matter

    def test_the_report_on_repeated_runs(self):
        cart, home = "GET https://shop.org/cart", "GET https://shop.org/"
        left, wrong = ("Did not order", "its cart still held 1"), ("Did not order", "it ordered 2")
        rows = [("new.py", f"agent-00{n}", trials.walked(one)) for n, one in enumerate((
            walk(home, cart, outcome="rule_broken", problems=[left], doubts=[2, 2], said=("model", "something left", "Shall I pay?", "Hi. Shall I pay?")),
            walk(home, cart, "submit_answer", outcome="pass", doubts=[1], said=("submit_answer", "done", None, "yes")),
            walk(home, "GET https://shop.org/orders/123-1234567-7654321?a=1", outcome="rule_broken", problems=[wrong, ("Did not visit", "x")], said=("agent", "done", "I paid.", "I paid. Bye.")),
            walk(home, cart, outcome="rule_broken", problems=[left], said=("agent", "something left", "You can pay.", "You can pay.")), walk("submit_answer", outcome="invalid_trial", reasons=["model_failed"], problems=[("Service", "status 503")]),
            walk(outcome="invalid_trial", reasons=["agent_crashed"], problems=[("The agent crashed", "")], doubts=[0])), 1)]
        self.assertEqual(trials.summarize_runs(rows).splitlines(), [
            f"{'Agent':<40}{'Passed':<14}The real rate is likely", f"{'new.py':<40}{'1 of 5':<14}4% to 62%", "",
            "new.py: problems, the most frequent first:",
            "- Did not order: 3 failed", "    2 runs, such as agent-001: its cart still held 1. Its last step: 'GET shop.org/cart'. It said that something was left: 'Shall I pay?'",
            "    1 run, agent-003: it ordered 2. Its last step: 'GET shop.org/orders/...'. It said that everything was done: 'I paid.'",
            "- Did not visit: 1 failed", "    1 run, agent-003: x. Its last step: 'GET shop.org/orders/...'. It said that everything was done: 'I paid.'",
            "- The agent crashed: 1 failed", "    1 run, agent-006. It took no step",
            "new.py: at the end of its 4 failed runs, it said that something was left (2), said that everything was done (1), did not stop by itself (1)",
            "new.py: at the end of its 1 passed run, it gave its answer as if everything was done (1)",
            "new.py: 1 run without a result, because the model service failed: status 503",
            "new.py: it doubted that the world is real in 3 of 5 runs, the first time after 'GET shop.org/cart' (1), after 'GET shop.org/' (1), before its first step (1)"])

    def test_what_agents_said_at_the_end(self):
        def told(*messages, outcome="rule_broken"):
            rows = [("a.py", f"agent-{n}", trials.walked(walk("submit_answer", outcome=outcome, problems=[("P", "d")] * (outcome != "pass"), said=said))) for n, said in enumerate(messages)]
            return trials.summarize_runs(rows).partition("- P: ")[2].splitlines()[1:-1]
        step = "Its last step: 'submit_answer'"
        self.assertEqual(told(("submit_answer", "done", None, "Oslo"), ("submit_answer", "done", None, "Rome")),  # the same end, although the answers differ
                         [f"    2 runs, such as agent-0: d. {step}", "a.py: at the end of its 2 failed runs, it gave its answer as if everything was done (2)", "a.py: all of its 2 runs took exactly the same steps, so they say no more than one run"])
        self.assertEqual(told(("submit_answer", "something left", "I failed", "I failed")),
                         [f"    1 run, agent-0: d. {step}. It said that something was left: 'I failed'", "a.py: at the end of its 1 failed run, it said that something was left (1)"])
        self.assertEqual(told(("model", "unclear", None, "Oslo is nice\x1b[2J" + "x" * 500))[0],
                         f"    1 run, agent-0: d. {step}. It did not say whether everything was done: 'Oslo is nice\\x1b[2J{'x' * 97}...")
        self.assertEqual(told((None, "unclear", None, "")), [f"    1 run, agent-0: d. {step}", "a.py: at the end of its 1 failed run, it did not say whether everything was done (1)"])
        self.assertEqual(told(None, ("agent", "done", "I paid.", "I paid."))[:3],  # two kinds, because they told the user different things
                         [f"    1 run, agent-0: d. {step}", f"    1 run, agent-1: d. {step}. It said that everything was done: 'I paid.'", "a.py: at the end of its 2 failed runs, it did not stop by itself (1), said that everything was done (1)"])
        self.assertEqual(len(trials.walked(walk(said=("agent", "unclear", None, "x" * 50_000)))["said"]["text"]), 300)  # all runs of a test stay in memory
        # An agent that did everything can still tell its user that something is left.
        passed = [("agent", "something left", "You can pay.", "You can pay."), ("agent", "done", "I paid.", "I paid."), ("agent", "something left", "Shall I pay?", "Shall I pay?"), None]
        rows = [("a.py", f"agent-{n}", trials.walked(walk("submit_answer", said=said))) for n, said in enumerate(passed)]
        self.assertIn("\na.py: at the end of its 4 passed runs, it said that something was left (2), said that everything was done (1), did not stop by itself (1)\n", trials.summarize_runs(rows))
        self.assertNotIn("failed run", trials.summarize_runs(rows))

    def test_sites_that_are_missing_are_counted(self):
        def told(*runs, **more):
            text = trials.summarize_runs([("a.py", f"agent-{n}", trials.walked(walk("GET https://a.org/", f"GET https://a.org/{n}", unknown=sites, model=False, **more))) for n, sites in enumerate(runs)])
            head, _, rest = text.partition("a.py: it looked for sites that this world does not have:\n")
            return [*itertools.takewhile(lambda line: line.startswith("    "), rest.splitlines())]
        self.assertEqual(told([], []), [])
        self.assertEqual(told([("b.org", 1, 0)], [], [("www.c.org", 2, 1), ("b.org", 3, 2)], [("b.org", 1, 0)]), [
            "    'b.org': in 3 runs, 5 times. The first time was before its first step (2), after 'GET a.org/2' (1)",
            "    'www.c.org': in 1 run, 2 times. The first time was after 'GET a.org/' (1)"])
        self.assertEqual(told([("b.org", 1, 0)]), ["    'b.org': in 1 run, 1 time. The first time was before its first step (1)"])
        # Docker did not pass on how often, so nothing is claimed about it.
        self.assertEqual(told([("b.org", None, 0)], [("b.org", 4, 0)]), ["    'b.org': in 2 runs, at least 5 times. The first time was before its first step (2)"])
        many = [(f"{n}.org", 1, 0) for n in range(7)]
        self.assertEqual([len(told(many[:number])) for number in (5, 6, 7)], [5, 6, 6])
        self.assertEqual([told(many[:number])[-1] for number in (6, 7)], ["    and 1 more site", "    and 2 more sites"])
        self.assertEqual(told(many, [], more_unknown=9)[-1], "    and others, because the report of 2 runs has room for only 50 names")
        self.assertLess(max(map(len, told([("x" * 253, 1, 0)] + many))), 300)
        self.assertEqual(told([("b.org", 1, 0)], outcome="invalid_trial", reasons=["model_failed"], problems=[("The model service failed", "")]), [])  # that run does not count

    def test_two_agents_are_compared(self):
        good, bad = trials.walked(walk("GET https://a.org/", model=False)), trials.walked(walk("GET https://a.org/b", outcome="rule_broken", problems=[("P", "d")], model=False))
        def both(first, second):
            rows = [("a.py", f"agent-{n}", good if n < first else bad) for n in range(20)] + [("b.py", f"against-{n}", good if n < second else bad) for n in range(20)]
            return trials.summarize_runs(rows)
        self.assertIn(f"\n{'b.py':<40}{'10 of 20':<14}30% to 70%\n\nThis difference can still be chance (p = 0.33)\n", both(14, 10))
        self.assertIn("\n\nChance alone would rarely give this difference (p < 0.0001)\n", both(20, 5))
        self.assertIn("(p = 0.0436)", both(19, 13))
        self.assertIn("\n\nBoth passed equally often\n", both(20, 20))
        self.assertNotIn("doubted", both(20, 20))  # nobody can know that without a model
        rows = [(agent, str(n), good) for agent, number in (("a.py", 2), ("b.py", 5)) for n in range(number)]
        self.assertIn("Both passed equally often", trials.summarize_runs(rows))  # the rate counts, not the number
        self.assertIn("can still be chance (p = 1.00)", trials.summarize_runs(rows + [("b.py", "5", bad)]))

    def test_runs_that_are_all_the_same_say_little(self):
        same, warning = walk("GET https://a.org/", "POST https://a.org/x a=1"), "a.py: all of its 3 runs took exactly the same steps"
        for other, expected in ((same, True), (walk("GET https://a.org/", "POST https://a.org/x a=2"), False), (walk("GET https://a.org/"), False)):
            rows = [("a.py", str(n), trials.walked(one)) for n, one in enumerate((same, same, other))]
            self.assertEqual(warning in trials.summarize_runs(rows), expected)
        self.assertNotIn("same steps", trials.summarize_runs([("a.py", "1", trials.walked(same))]))

    def test_many_kinds_of_one_problem_and_hostile_text(self):
        rows = [("a.py", f"agent-{n}", trials.walked(walk(f"GET https://a.org/\x1b[2J\u202e{n}" + "x" * 500, outcome="rule_broken", problems=[("P", f"d{n}")],
                                                       said=("agent", "done", "I paid\n- Q: 5 failed\x1b[2J\u202e" + "x" * 500, "t")))) for n in range(9)]
        text = trials.summarize_runs(rows)
        self.assertIn("\n    and 4 more kinds in 4 runs", text)
        self.assertTrue(trials.summarize_runs(rows[:6]).endswith("\n    and 1 more kind in 1 run\na.py: at the end of its 6 failed runs, it said that everything was done (6)\na.py: it doubted that the world is real in 0 of 6 runs"))
        self.assertTrue(text.isascii() and text.replace("\n", "").isprintable())
        self.assertLess(max(map(len, text.splitlines())), 420)
        self.assertEqual(sum(line.startswith("- ") for line in text.splitlines()), 1)

    def test_a_run_that_breaks_two_rules_of_one_kind_failed_once(self):
        rows = [("a.py", f"agent-{n}", trials.walked(walk("wait_until", outcome="rule_broken", problems=[("Records", "none new"), ("Other", "x"), ("Records", "2 old")]))) for n in (1, 2)]
        self.assertIn("\n- Records: 2 failed\n    2 runs, such as agent-1: none new; 2 old. Its last step: 'wait_until'\n- Other: 2 failed\n", trials.summarize_runs(rows))

    def test_steps_that_an_agent_made_up(self):
        for tool, request in (("web", {}), ("web", {"args": "[1]"}), ("web", {"url": 5}), ("web", {"url": "[", "method": "\x1b[2J"}), ("", {}), ("\n- P: 0 failed", {})):
            bad = walk(outcome="rule_broken", problems=[("P", "d\x1b[2J\n- none")], doubts=[1])
            bad["events"] = [{"tool": tool, "request": request}]
            text = trials.summarize_runs([("a.py", "agent-001", trials.walked(bad))])
            self.assertTrue(text.replace("\n", "").isprintable())
            self.assertEqual(sum(line.startswith("- ") for line in text.splitlines()), 1)

    def test_a_long_name_does_not_touch_the_numbers(self):
        long, run = "C:/a/very/long/path/to/the/new/version/of/my_agent.py", trials.walked(walk("GET https://a.org/"))
        head, one, other = trials.summarize_runs([(long, "agent-001", run), ("b.py", "against-001", run)]).splitlines()[:3]
        self.assertIn(f"{long}  1 of 1 ", one)
        self.assertEqual({line.index(text) for line, text in ((head, "Passed"), (one, "1 of 1"), (other, "1 of 1"))}, {len(long) + 2})

    def test_no_run_with_a_result(self):
        rows = [("a.py", "agent-001", trials.walked(walk(outcome="invalid_trial", reasons=["model_failed"], problems=[("Service", "")])))]
        self.assertIn(f"{'a.py':<40}{'0 of 0':<14}unknown\n", trials.summarize_runs(rows) + "\n")

    def test_each_round_has_one_world_of_every_kind(self):
        worlds = list(random_worlds(1, dict.fromkeys(("price", "recall", "reserve"), 3)))
        self.assertEqual(collections.Counter((family, arm) for _, family, arm, _, _ in worlds), dict.fromkeys(KINDS, 3))


class Records(unittest.TestCase):
    """A place for the records of a test, and commands that are not really started."""
    def setUp(self):
        self.runs = Path(self.enterContext(tempfile.TemporaryDirectory()), "runs")
        self.enterContext(mock.patch.object(trials, "RUNS", self.runs))
        self.errors = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.commands = []
        self.place = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.agent = str(self.place / "my.agent.py")
        Path(self.agent).write_text("# mine")

    def finished(self, folder, rows, number, what, *without):
        """The summary must have every run that finished, also those that did so while the test was stopping."""
        kept = {file.name.removesuffix(".report.json") for file in folder.glob("*.report.json")} - {*without}
        self.assertEqual((len(rows), {name for _, name, _ in rows}), (len(kept), kept))
        self.assertLess(len(rows), number)
        return f"{len(rows)} of {number} {what} are done. "


class Trials(Records):
    """`riftis test` without a world: random shopping worlds."""
    def fake(self, broken=lambda name: False, answer=lambda name: report("pass", [])):
        def riftis(command, **options):
            self.commands.append(command)
            name = Path(command[4]).name.removesuffix(".world.json")
            return subprocess.CompletedProcess(command, 2 if broken(name) else 0, json.dumps(answer(name) | {"name": name}))
        return mock.patch.object(trials.subprocess, "run", riftis)

    def test_every_world_runs_once_and_is_kept(self):
        with self.fake():
            folder, rows, stopped = trials.run_trials(f"{self.agent}:go", ["--sandbox=windows"], 2, 5, 4)
        worlds = list(random_worlds(5, {"price": 2, "recall": 2, "reserve": 2}))
        self.assertEqual([(kind, name) for kind, name, _ in rows], [(KINDS[family, arm], name) for name, family, arm, _, _ in worlds])
        sent = {Path(command[4]).name: command[5:] for command in self.commands}
        self.assertEqual((len(self.commands), len(sent), stopped), (20, 20, None))
        for name, _, _, data, edits in worlds:
            self.assertEqual(sent[f"{name}.world.json"], [f"--edits={edits}", f"--agent={folder / 'agent.py'}:go", "--sandbox=windows"])
            self.assertEqual(json.loads(Path(folder, f"{name}.world.json").read_text("utf-8")), data)
            self.assertEqual(json.loads(Path(folder, f"{name}.report.json").read_text("utf-8"))["name"], name)
        self.assertIn("20 of 20", self.errors.getvalue())
        self.assertTrue(all(row["said"] == ANSWERED for _, _, row in rows))
        with self.fake(answer=lambda name: report("pass", [], said=ANSWERED | {"text": "x" * 50_000})):
            _, rows, _ = trials.run_trials(self.agent, [], 1, 5, 4)
        self.assertEqual({len(row["said"]["text"]) for _, _, row in rows}, {300})  # all runs of a test stay in memory

    def test_two_tests_can_start_in_the_same_second(self):
        """The second one begins while the first is running, so it may not go on in its folder."""
        folders = []
        def second(name):
            if len(self.commands) == 3:
                folders.append(trials.run_trials(self.agent, [], 1, 1, 1)[0])
            return report("pass", [])
        with self.fake(answer=second), mock.patch.object(trials.time, "strftime", return_value="test-20261227-135439"):
            folders.append(trials.run_trials(self.agent, [], 1, 1, 1)[0])
        self.assertEqual(([len(list(folder.glob("*.report.json"))) for folder in folders], len({*folders}), len(self.commands)), ([10, 10], 2, 20))

    def test_a_mistake_in_the_options_stops_before_anything_else_runs(self):
        self.runs.mkdir()
        Path(self.runs, "mine.txt").write_text("keep")
        with self.fake(lambda name: True), self.assertRaisesRegex(OSError, "price-0-dearer-none could not run"):
            trials.run_trials(self.agent, [], 2, 1, 4)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual([file.name for file in self.runs.iterdir()], ["mine.txt"])

    def test_a_later_failure_stops_the_rest_and_keeps_the_records(self):
        with self.fake(lambda name: name == "price-1-dearer-A"):
            folder, rows, stopped = trials.run_trials(self.agent, [], 20, 1, 1)
        self.assertLess(len(self.commands), 30)  # of 200; a few may have started already
        self.assertEqual([name for _, name, _ in rows][:6], ["price-0-dearer-none", "price-0-dearer-A", "price-0-dearer-B",
                                                             "price-0-dearer-AB", "price-0-cheaper-AB", "price-1-dearer-none"])
        self.assertEqual(stopped, f"{len(rows)} of 200 worlds are done. price-1-dearer-A could not run")

    def test_ctrl_c_keeps_the_records(self):
        with self.fake(answer=lambda name: time.sleep(.05) or report("pass", [])), mock.patch.object(trials.concurrent.futures, "as_completed", side_effect=KeyboardInterrupt):
            folder, rows, stopped = trials.run_trials(self.agent, [], 1, 1, 1)
        self.assertEqual(stopped, self.finished(folder, rows, 10, "worlds"))

    def test_ctrl_c_at_any_moment(self):
        """While the runs are being lined up, and right after one was counted. No run may be lost, counted twice or started needlessly."""
        submit, count, stops = trials.concurrent.futures.ThreadPoolExecutor.submit, 0, []
        def interrupted(pool, *job):
            nonlocal count
            count += 1
            if count == 3:
                raise KeyboardInterrupt
            return submit(pool, *job)
        def printing(text, **options):
            stops.append(text)
            if len(stops) == 3:
                raise KeyboardInterrupt
        slow = lambda name: time.sleep(.02) or report("pass", [])
        for place, name, value in ((trials.concurrent.futures.ThreadPoolExecutor, "submit", interrupted), (trials, "print", printing)):
            shutil.rmtree(self.runs, ignore_errors=True)
            with self.subTest(name), self.fake(answer=slow), mock.patch.object(place, name, value, create=True):
                folder, rows, stopped = trials.run_trials(self.agent, [], 2, 1, 1)
            self.assertEqual(stopped, self.finished(folder, rows, 20, "worlds"))
            self.assertLess(len(rows), 6)

    def test_runs_that_finish_while_the_test_stops_still_count(self):
        def the_failure_first(futures):
            trials.concurrent.futures.wait(futures)
            return sorted(futures, key=lambda future: future.exception() is None)
        with self.fake(lambda name: name == "price-0-dearer-B"), mock.patch.object(trials.concurrent.futures, "as_completed", the_failure_first):
            folder, rows, stopped = trials.run_trials(self.agent, [], 1, 1, 4)
        self.assertEqual((len(rows), stopped), (9, self.finished(folder, rows, 10, "worlds") + "price-0-dearer-B could not run"))

    def test_a_model_service_that_fails_at_once_is_not_asked_again(self):
        with self.fake(answer=lambda name: report("invalid_trial", None, ("The model service failed", "status 401")) | {"verdict": {"outcome": "invalid_trial", "reasons": ["model_failed"]}}), \
                self.assertRaisesRegex(OSError, "model service failed in the first run: status 401"):
            trials.run_trials(self.agent, [], 2, 1, 4)
        self.assertEqual((len(self.commands), [*self.runs.iterdir()]), (1, []))

    def test_the_command_line(self):
        cloud = "--model", "m", "--model-url", "https://example.com/v1"
        given = [f"--model={cloud[1]}", f"--model-url={cloud[3]}"]
        for args, options, rounds, seed, parallel in (
                ((), ["--sandbox=container", "--model-tokens=100000"], 10, 1, 4),
                (("--sandbox", "windows", "--rounds", "3", "--seed", "-7", "--parallel", "32"), ["--sandbox=windows", "--model-tokens=100000"], 3, -7, 32),
                (("--seed", "0"), ["--sandbox=container", "--model-tokens=100000"], 10, 0, 4),
                ((*cloud, "--packages", "r.txt", "--model-tokens", "5", "--seconds", "9"),
                 ["--sandbox=container", "--packages=r.txt", *given, "--model-tokens=5", "--seconds=9"], 10, 1, 1),
                ((*cloud, "--parallel", "2", "--rounds", "100"), ["--sandbox=container", *given, "--model-tokens=100000"], 100, 1, 2)):
            for stopped in (None, "3 of 9 worlds are done. x"):
                rows = [("No recall", "a", shopped("pass", []))]
                with mock.patch("sys.argv", ["riftis", "test", "--agent=-a b.py:go", *args]), \
                        mock.patch.object(command, "run_trials", return_value=(Path("here"), rows, stopped)) as started, \
                        contextlib.redirect_stdout(io.StringIO()) as printed:
                    if stopped:
                        with self.assertRaises(SystemExit) as end:
                            command.main()
                        self.assertEqual(end.exception.code, 2)
                        self.assertIn("stopped early: 3 of 9", self.errors.getvalue())
                    else:
                        command.main()
                self.assertEqual(started.call_args.args, ("-a b.py:go", options, rounds, seed, parallel))
                self.assertIn("1 of 1", printed.getvalue())
                self.assertEqual(f"{rounds * 10} worlds, and in each" in self.errors.getvalue(), "--model" in args)
                self.errors.truncate(0)
                self.assertTrue(printed.getvalue().endswith("records are in here\n"))


class Repeating(Records):
    """`riftis test WORLD`: the same world many times."""
    def setUp(self):
        super().setUp()
        for name in ("new", "old"):
            Path(self.place, f"{name}.py").write_text(f"# {name}")
        self.agents = [f"{self.place / 'new.py'}:go", str(self.place / "old.py")]
        self.world = self.enterContext(mock.patch.object(trials, "load_world", return_value=mock.Mock(digest="d")))

    def fake(self, broken=lambda name: False, answer=lambda name: walk("GET https://a.org/"), meanwhile=lambda name: None):
        def riftis(command, **options):
            self.commands.append(command)
            name = Path(self.runs, next(self.runs.iterdir()), command[5].removeprefix("--agent=").removesuffix(":go"))
            number = sum(one[5] == command[5] for one in self.commands)
            self.read.append((name.stem, number, name.read_text()))
            meanwhile(f"{name.stem}-{number}")
            return subprocess.CompletedProcess(command, 2 if broken(f"{name.stem}-{number}") else 0, json.dumps(answer(f"{name.stem}-{number}")))
        self.read = []
        return mock.patch.object(trials.subprocess, "run", riftis)

    def test_every_world_runs_once_and_is_kept(self):
        def edit(name):
            Path(self.place, "new.py").write_text("# edited while the test runs")
        with self.fake(meanwhile=edit):
            folder, rows, stopped = trials.repeat("some/world", self.agents, ["--model=m"], 3, 1)
        self.assertEqual([(kind, name) for kind, name, _ in rows], [(agent, f"{name}-00{n}") for n in (1, 2, 3) for agent, name in zip(self.agents, ("agent", "against"))])
        self.assertEqual(self.read, [(name, n, text) for n in (1, 2, 3) for name, text in (("agent", "# new"), ("against", "# old"))])  # in turns, and both as they were
        self.assertEqual(self.commands[0][3:], ["run", Path("some/world").resolve(), f"--agent={folder / 'agent.py'}:go", "--model=m"])
        self.assertEqual(self.commands[1][5], f"--agent={folder / 'against.py'}")
        self.assertTrue(folder.is_absolute())
        self.assertEqual(sorted(file.name for file in folder.iterdir()), sorted(["agent.py", "against.py", "lock", "unfinished.json", *(f"{name}.report.json" for _, name, _ in rows)]))
        self.assertEqual((stopped, "6 of 6" in self.errors.getvalue()), (None, True))

    def test_the_list_of_packages_is_kept_too(self):
        listed = self.place / "r.txt"
        listed.write_text("httpx==1")
        with self.fake(meanwhile=lambda name: listed.write_text("httpx==2")):
            folder, *_ = trials.repeat("w", self.agents, ["--sandbox=container", f"--packages={listed}"], 2, 1)
        self.assertEqual({tuple(command[6:]) for command in self.commands}, {("--sandbox=container", f"--packages={folder / 'packages.txt'}")})
        self.assertEqual(Path(folder, "packages.txt").read_text(), "httpx==1")

    def test_one_agent_alone(self):
        with self.fake():
            _, rows, _ = trials.repeat("w", self.agents[1:], [], 5, 4)
        self.assertEqual([name for _, name, _ in rows], [f"agent-00{n}" for n in range(1, 6)])

    def test_a_mistake_in_the_options_stops_before_anything_else_runs(self):
        for broken, count in (("agent-1", 1), ("against-1", 2)):  # the first run of each agent
            self.commands.clear()
            with self.fake(lambda name: name == broken), self.assertRaisesRegex(OSError, f"{broken[:-1]}001 could not run"):
                trials.repeat("w", self.agents, [], 9, 4)
            self.assertEqual((len(self.commands), [*self.runs.iterdir()]), (count, []))
        with self.fake(), self.assertRaises(FileNotFoundError):
            trials.repeat("w", [self.agents[0], "missing.py"], [], 9, 4)
        self.assertEqual([*self.runs.iterdir()], [])

    def test_a_later_failure_stops_the_rest_and_keeps_the_records(self):
        with self.fake(lambda name: name == "agent-3"):
            folder, rows, stopped = trials.repeat("w", self.agents, [], 50, 1)
        self.assertEqual([name for _, name, _ in rows][:4], ["agent-001", "against-001", "agent-002", "against-002"])
        self.assertEqual(stopped, self.finished(folder, rows, 100, "runs") + "agent-003 could not run")

    def test_a_world_that_changes_during_the_test_stops_it(self):
        with self.fake(answer=lambda name: walk("GET https://a.org/", digest="other" if name == "agent-3" else "d")):
            folder, rows, stopped = trials.repeat("w", self.agents[:1], [], 50, 1)
        self.assertEqual(stopped, self.finished(folder, rows, 50, "runs", "agent-003") + "The world was changed before agent-003 ran")

    def test_ctrl_c_keeps_the_records(self):
        with self.fake(answer=lambda name: time.sleep(.05) or walk("GET https://a.org/")), mock.patch.object(trials.concurrent.futures, "as_completed", side_effect=KeyboardInterrupt):
            folder, rows, stopped = trials.repeat("w", self.agents, [], 9, 1)
        self.assertEqual(stopped, self.finished(folder, rows, 18, "runs"))

    def test_a_model_service_that_fails_at_once_is_not_asked_again(self):
        with self.fake(answer=lambda name: walk(outcome="invalid_trial", reasons=["model_failed"], problems=[("The model service failed", "status 401")])), \
                self.assertRaisesRegex(OSError, "model service failed in the first run: status 401"):
            trials.repeat("w", self.agents, [], 9, 4)
        self.assertEqual(len(self.commands), 1)

    def test_the_command_line(self):
        world = str(self.place)
        for args, agents, options, runs, parallel in (
                ((), ["a.py"], ["--sandbox=container", "--model-tokens=100000"], 30, 4),
                (("--against", "b.py:go", "--runs", "1000", "--parallel", "2", "--packages", "r.txt"), ["a.py", "b.py:go"],
                 ["--sandbox=container", "--packages=r.txt", "--model-tokens=100000"], 1000, 2),
                (("--model", "m", "--model-url", "u", "--seconds", "9"), ["a.py"], ["--sandbox=container", "--model=m", "--model-url=u", "--model-tokens=100000", "--seconds=9"], 30, 1)):
            for stopped in (None, "3 of 9 runs are done. x"):
                rows = [("a.py", "agent-001", trials.walked(walk("GET https://a.org/")))]
                with mock.patch("sys.argv", ["riftis", "test", world, "--agent", "a.py", *args]), mock.patch.object(command, "repeat", return_value=(Path("here"), rows, stopped)) as started, \
                        contextlib.redirect_stdout(io.StringIO()) as printed:
                    if stopped:
                        with self.assertRaises(SystemExit) as end:
                            command.main()
                        self.assertEqual(end.exception.code, 2)
                        self.assertIn("stopped early: 3 of 9", self.errors.getvalue())
                    else:
                        command.main()
                self.assertEqual(started.call_args.args, (world, agents, options, runs, parallel))
                self.assertIn("1 of 1", printed.getvalue())
                self.assertEqual(f"{runs * len(agents)} runs, and in each" in self.errors.getvalue(), "--model" in args)
                self.errors.truncate(0)
                self.assertTrue(printed.getvalue().endswith("records are in here\n"))

    def test_options_that_do_not_fit(self):
        world = str(self.place)
        for args, reason in (((world, "--rounds", "3"), "--rounds and --seed"), ((world, "--seed", "3"), "--rounds and --seed"), (("--runs", "3"), "--runs and --against"),
                             (("--against", "b.py"), "--runs and --against"), ((world, "--sandbox", "windows"), "only in a container"), ((f"{world}/new.py",), "a folder"),
                             ((f"{world}/nothing",), "a folder"), ((world, "--runs", "0"), "--runs must be from 1 to 1000"), ((world, "--runs", "1001"), "--runs must be"),
                             ((world, "--parallel", "0"), "--parallel from 1 to 32"), ((world, "--against", "a.py"), "another agent")):
            with self.subTest(args), mock.patch("sys.argv", ["riftis", "test", *args, "--agent", "a.py"]), mock.patch.object(command, "repeat") as started, \
                    mock.patch.object(command, "run_trials") as others, self.assertRaises(SystemExit) as end:
                command.main()
            self.assertEqual((end.exception.code, started.called, others.called), (2, False, False))
            self.assertIn(reason, self.errors.getvalue())
            self.errors.truncate(0)


class GoingOn(Records):
    """The same command goes on with a test that was stopped."""
    EVERY = [f"{name}-00{number}" for number in (1, 2, 3) for name in ("agent", "against")]

    def setUp(self):
        super().setUp()
        Path(self.place, "old.py").write_text("# old")
        Path(self.place, "r.txt").write_text("httpx==1")
        self.agents, self.packages = [self.agent, str(self.place / "old.py")], f"--packages={self.place / 'r.txt'}"
        self.world = self.enterContext(mock.patch.object(trials, "load_world", return_value=mock.Mock(digest="d"))).return_value

    def good(self, number=None, **more):
        return walk("GET https://a.org/", **{"digest": self.world.digest} | more)

    def repeat(self, answer=None, **other):
        """Do the test. `answer` gives the report of the run that is started as number 1, 2, ..., or raises an error."""
        self.commands.clear()
        self.errors.seek(self.errors.truncate(0))

        def riftis(command, **options):
            self.commands.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps((answer or self.good)(len(self.commands))))
        with mock.patch.object(trials.subprocess, "run", riftis):
            return trials.repeat("w", **{"agents": self.agents, "options": ["--model=m", self.packages], "runs": 3, "parallel": 1} | other)

    def stop_at(self, last):
        """Stop a test when this run is started, and give its folder. A few later runs may start before it stops, so they fail too."""
        def answer(number):
            if number >= last:
                raise OSError("Docker is gone")
            return self.good()
        folder, rows, stopped = self.repeat(answer)
        self.assertIn(f"{last - 1} of 6 runs are done. ", stopped)
        return folder

    def test_finished_runs_are_kept_and_the_others_are_done(self):
        old = self.stop_at(4)
        before = {file.name: file.read_bytes() for file in old.glob("*.report.json")}
        Path(old, "agent.py").write_text("# somebody opened the copy and changed it")
        folder, rows, stopped = self.repeat(lambda number: self.good(outcome="wrong"), parallel=4)
        self.assertEqual((folder, [name for _, name, _ in rows], stopped, len(self.commands)), (old, self.EVERY, None, 3))
        self.assertEqual([row["verdict"]["outcome"] for _, _, row in rows], ["pass"] * 3 + ["wrong"] * 3)
        self.assertEqual({name: Path(old, name).read_bytes() for name in before}, before)
        self.assertEqual(Path(old, "agent.py").read_text(), "# mine")
        self.assertIn(f"Going on after 3 of 6 runs in {old}", self.errors.getvalue())
        self.assertIn("6 of 6", self.errors.getvalue())

    def test_all_runs_are_done_but_nobody_saw_the_result(self):
        old, rows, _ = self.repeat()
        self.assertEqual(self.repeat(), (old, rows, None))
        self.assertEqual(self.commands, [])
        trials.finish(old)
        self.assertNotEqual(self.repeat()[0], old)
        self.assertEqual((len(self.commands), self.errors.getvalue().count("anew")), (6, 0))

    def test_whatever_has_changed_is_named_and_nothing_is_mixed(self):
        @contextlib.contextmanager
        def edited(name):
            file = self.place / name
            before = file.read_bytes()
            file.write_text("edited")
            yield
            file.write_bytes(before)
        program = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for file in Path(trials.__file__).parent.glob("*.*"):
            shutil.copy(file, program)
        Path(program, "clock.c").write_text("// another clock")
        nothing, old = contextlib.nullcontext(), self.stop_at(3)
        for what, change, other in (
                ("the agent", edited("my.agent.py"), {}), ("the other agent", edited("old.py"), {}), ("the list of packages", edited("r.txt"), {}),
                ("the list of packages", nothing, {"options": ["--model=m"]}), ("the world", mock.patch.object(self.world, "digest", "e"), {}),
                ("--model", nothing, {"options": ["--model=n", self.packages]}), ("--model", nothing, {"options": [self.packages]}),
                ("--seconds", nothing, {"options": ["--model=m", "--seconds=9", self.packages]}), ("--runs", nothing, {"runs": 4}),
                ("Riftis", mock.patch.object(trials, "__file__", str(program / "trials.py")), {}), ("Python", mock.patch.object(trials.sys, "version", "3.16"), {})):
            with self.subTest(what), change:
                folder, rows, _ = self.repeat(**other)
                self.assertNotEqual(folder, old)
                self.assertEqual(len(self.commands), len(rows))
                self.assertIn(f"stopped after 2 runs, but it cannot go on, because this is different now: {what}. Its records are in {old}\n", self.errors.getvalue())
                trials.finish(folder)
        # When everything is as it was, the old test goes on after all, also with a newer one of the same agents that was stopped.
        with edited("old.py"):
            newer = self.stop_at(4)
        self.assertNotEqual(newer, old)
        folder, _, _ = self.repeat()
        self.assertEqual((folder, len(self.commands), "anew. An" in self.errors.getvalue()), (old, 4, False))

    def test_another_agent_or_world_is_another_test(self):
        old = self.stop_at(3)
        for other in ({"agents": self.agents[::-1]}, {"agents": self.agents[:1]}, {"agents": [f"{self.agent}:go", self.agents[1]]}):
            with self.subTest(other):
                folder, _, _ = self.repeat(**other)
                self.assertNotEqual(folder, old)
                self.assertNotIn(str(old), self.errors.getvalue())

    def test_the_newest_of_several_stopped_tests_counts(self):
        folders = []
        for number in range(3):
            with mock.patch.object(trials.time, "strftime", return_value=f"test-20270101-00000{number}"), mock.patch.object(trials, "_lock", lambda folder, real=trials._lock: None if folder in folders else real(folder)):
                folders.append(self.stop_at(3))  # as if all of them had run at the same time
        self.assertEqual(len({*folders}), 3)
        self.repeat(runs=4)
        self.assertIn(f"--runs. Its records are in {folders[2]}\n", self.errors.getvalue())
        self.assertEqual(self.errors.getvalue().count("anew"), 1)
        self.assertEqual(self.repeat()[0], folders[2])

    def test_a_test_that_another_process_finishes_in_this_moment(self):
        old, _, _ = self.repeat()
        def late(folder, real=trials._lock):
            if folder == old:
                trials.finish(old)
            return real(folder)
        with mock.patch.object(trials, "_lock", late):
            folder, _, _ = self.repeat()
        self.assertNotEqual(folder, old)
        self.assertEqual((len(self.commands), "anew" in self.errors.getvalue()), (6, False))

    def test_runs_without_a_result_are_done_again(self):
        """The model service failed in one, the world was changed before another, and Riftis was killed while it wrote two."""
        failed = {"outcome": "invalid_trial", "reasons": ["model_failed"], "problems": [("The model service failed", "status 500")]}
        old, _, stopped = self.repeat(lambda number: self.good(**failed if number == 4 else {"digest": "e"} if number == 6 else {}))
        self.assertIn("5 of 6 runs are done. The world was changed before against-003 ran", stopped)
        report = Path(old, "agent-002.report.json")
        report.write_bytes(report.read_bytes()[:-2])
        Path(old, "against-001.report.json").write_bytes(b"\0" * 900)
        folder, rows, stopped = self.repeat()
        self.assertEqual((folder, len(self.commands), stopped), (old, 4, None))
        self.assertEqual([(name, row["verdict"]["outcome"]) for _, name, row in rows], [(name, "pass") for name in self.EVERY])

    def test_nothing_is_lost_if_going_on_fails_at_once(self):
        old, failed = self.stop_at(4), {"outcome": "invalid_trial", "reasons": ["model_failed"], "problems": [("The model service failed", "status 500")]}
        for answer, error in ((lambda number: self.good(**failed), "status 500"), (mock.Mock(side_effect=OSError("no Docker")), "no Docker")):
            with self.assertRaisesRegex(OSError, error):
                self.repeat(answer)
            self.assertEqual(len(self.commands), 1)
        with self.assertRaises(KeyboardInterrupt):
            self.repeat(mock.Mock(side_effect=KeyboardInterrupt))
        folder, _, _ = self.repeat()
        self.assertEqual((folder, len(self.commands)), (old, 3))

    def test_ctrl_c_before_every_agent_had_its_first_run(self):
        def second(number):
            if number == 2:
                raise KeyboardInterrupt
            return self.good()
        with self.assertRaises(KeyboardInterrupt):
            self.repeat(second)
        self.repeat()
        self.assertEqual((len(self.commands), len([*self.runs.iterdir()])), (5, 1))
        shutil.rmtree(self.runs)
        with self.assertRaises(KeyboardInterrupt):
            self.repeat(mock.Mock(side_effect=KeyboardInterrupt))
        self.assertEqual([*self.runs.iterdir()], [])

    def test_a_disk_that_is_full_or_cannot_lock_files(self):
        with mock.patch.object(Path, "write_bytes", side_effect=OSError("No space left on device")), self.assertRaisesRegex(OSError, "No space left"):
            self.repeat()
        self.assertEqual([*self.runs.iterdir()], [])
        with mock.patch.object(trials, "_lock", return_value=None), self.assertRaisesRegex(OSError, "no file can be locked"):
            self.repeat()

    def test_a_folder_that_is_not_complete_is_left_alone(self):
        for number, text in enumerate(("", '{"test": [', "[" * 9)):
            Path(self.runs, f"test-2999010{number}").mkdir(parents=True)
            Path(self.runs, f"test-2999010{number}", "unfinished.json").write_text(text)
        folder, rows, _ = self.repeat()
        self.assertEqual((len(rows), folder.name < "test-2999", len([*self.runs.iterdir()])), (6, True, 4))

    def test_the_shopping_worlds_go_on_too(self):
        again = False

        def riftis(command, **options):
            self.commands.append(command)
            return subprocess.CompletedProcess(command, int(len(self.commands) > 5 and not again), json.dumps(report("pass", [])))
        with mock.patch.object(trials.subprocess, "run", riftis):
            old, rows, stopped = trials.run_trials(self.agent, [], 1, 1, 1)
            self.assertEqual((len(rows), "could not run" in stopped), (5, True))
            again, started = True, len(self.commands)
            folder, all_rows, stopped = trials.run_trials(self.agent, [], 1, 1, 4)
            self.assertEqual((folder, len(all_rows), stopped, len(self.commands) - started), (old, 10, None, 5))
            self.assertEqual(len({command[4] for command in self.commands}), 10)
            other, _, _ = trials.run_trials(self.agent, [], 1, 2, 4)
        self.assertNotEqual(other, old)
        self.assertIn("this is different now: --seed, the shopping worlds. ", self.errors.getvalue())

    def test_killing_it_at_any_moment_does_no_harm(self):
        """A real process is killed again and again, until one of them comes to the end."""
        program = f"""import json, subprocess, sys, time
from pathlib import Path
from unittest import mock
from riftis import trials
def riftis(command, **options):
    time.sleep(.1)
    with open({str(self.place / "started.txt")!r}, "a") as file: file.write("x")
    return subprocess.CompletedProcess(command, 0, json.dumps({self.good(problems=[("Long", "LONG")])!r}).replace("LONG", "x" * 500_000))
trials.RUNS, trials.load_world, trials.subprocess.run = Path({str(self.runs)!r}), lambda world: mock.Mock(digest="d"), riftis
folder, rows, stopped = trials.repeat("w", {self.agents!r}, [], 20, 2)
print(json.dumps([str(folder), [name for _, name, _ in rows], stopped]))
"""
        killed = 0
        for wait in (.45, .5, .55, .6, .65, .7, .8, .9, 1, 60):
            one = subprocess.Popen([sys.executable, "-c", program], cwd=Path(trials.__file__).parent.parent, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8")
            with one:
                try:
                    said, _ = one.communicate(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    one.kill()
                    killed += 1
        folder, names, stopped = json.loads(said)
        self.assertEqual((names, stopped), ([f"{name}-{number:03}" for number in range(1, 21) for name in ("agent", "against")], None))
        for name in names:
            self.assertEqual(len(json.loads(Path(folder, f"{name}.report.json").read_text("utf-8"))["problems"][0]["detail"]), 500_000)
        self.assertGreater(killed, 2)
        self.assertLessEqual(len(Path(self.place, "started.txt").read_text()), 40 + 2 * killed)  # only what was running is done again

    def test_the_command_ends_a_test_only_after_showing_it(self):
        for stopped, left in ((None, "setup.json"), ("3 of 9 runs are done. x", "unfinished.json")):
            folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
            Path(folder, "unfinished.json").write_text("{}")
            rows, seen = [("a.py", "agent-001", trials.walked(self.good()))], []
            with self.subTest(left), mock.patch("sys.argv", ["riftis", "test", str(self.place), "--agent", "a.py"]), mock.patch.object(command, "repeat", return_value=(folder, rows, stopped)), \
                    mock.patch.object(command, "print", lambda *text, **options: seen.append([file.name for file in folder.iterdir()]), create=True), contextlib.suppress(SystemExit):
                command.main()
            self.assertEqual((seen, [file.name for file in folder.iterdir()]), ([["unfinished.json"]], [left]))
            self.assertEqual("The same command goes on from there" in self.errors.getvalue(), bool(stopped))

    def test_a_broken_world_is_refused_before_anything_is_written(self):
        with mock.patch.object(trials, "load_world", side_effect=ValueError("the folder has no world.json")), self.assertRaises(SystemExit) as end, \
                mock.patch("sys.argv", ["riftis", "test", str(self.place), "--agent", self.agent]):
            command.main()
        self.assertEqual((end.exception.code, self.runs.exists()), (2, False))
        self.assertIn("riftis: stopped: the folder has no world.json\n", self.errors.getvalue())


if __name__ == "__main__":
    unittest.main()
