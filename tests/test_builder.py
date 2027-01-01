"""Building a world from a request. The model is a pretend one, so this says nothing about how good a real one is."""
import contextlib
import copy
import io
import itertools
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from random import Random
from unittest import mock

from riftis import __main__ as command
from riftis import builder, drafting, questions
from riftis.builder import _browse, _without_old_pages, build, edited, save
from riftis.drafting import CannotBuild, check_form, file_of, make_plan, read_body, read_plan, read_request, tidy, url_of
from riftis.model import Model
from riftis.plan_format import EXAMPLE, EXAMPLE_WISHES
from riftis.proofread import PROMPT, SIGNS, exact_findings
from riftis.questions import NoAnswer, Questions, Unusable
from riftis.web import WebSession, load_world, read_world
from test_model import KEY, Cloud, says

LIBRARY, SHOP = "https://www.wexcombelibrary.org", "https://www.kettleshop.org"
REQUEST = "I want a town library with a website. Readers can search 6 books. The book club meets on a new day from April on. The agent has to reserve a seat for the next book club meeting."
# A second world, with everything that the first one does not have
GEAR_WISHES = ("A shop with 30 kettles called Kettle Corner", "The agent buys 2 of the cheapest whistling kettle", "A club with 45 members", "The page \"Our promise\" says \"We never close\"")
GEAR = {
    "cannot": [], "assumptions": ["The money is dollars."],
    "world": {"id": "kettles", "today": "2026-12-26", "task": "Buy 2 of the cheapest whistling kettle at www.kettleshop.org.", "facts": {"price": "18.40"},
              "sites": {"www.kettleshop.org": {"kind": "shop", "name": "Kettle Corner"}, "www.promiseshop.org": {"kind": "articles", "name": "Promises", "menu": {"Notes": "/notes"}}},
              "memory": {"members": [{"name": "Ada Brook", "since": 2019}]},
              "tools": {"find_member": {"description": "Finds a member.", "inputs": {"name": "string"}, "replies": [
                  {"find": {"in": "members", "where": {"name": "{{input.name}}"}}, "reply": {"since": "{{found.since}}"}}, {"reply": {"error": "No such member."}}]}},
              "rules": [{"ordered": {"www.kettleshop.org": {"ITEM-1": 2}}}]},
    "pages": [{"url": "https://www.promiseshop.org/", "title": "Our promise", "date": "", "author": "", "says": "See ITEM-1. Date: none", "facts": ["price"], "shows": ["We never close"],
               "links": [f"{SHOP}/product/ITEM-1"], "records": ""}],
    "more_pages": [{"folder": "https://www.promiseshop.org/notes", "number": 8, "about": "Notes about tea.", "words": "tea", "date_from": "2026-01-05", "date_to": "2026-12-20", "author": "Jo Lind"}],
    "products": [{"shop": "www.kettleshop.org", "id": "ITEM-1", "title": "Brisk whistling kettle", "category": "Kettles", "price": "18.40", "stock": 9, "description": "Whistles.\nLoudly."},
                 {"shop": "www.kettleshop.org", "id": "ITEM-2", "title": "Alto whistling kettle", "category": "Kettles", "price": "21.00", "stock": 4, "description": "Whistles low."}],
    "more_products": [{"shop": "www.kettleshop.org", "category": "Kettles", "number": 28, "about": "Kettles that do not whistle.", "words": "kettle", "price_from": "22.00", "price_to": "90.00"}],
    "more_records": [{"list": "members", "number": 44, "about": "Members.", "example": {"name": "Bo Hill", "since": 2020}, "unique": ["name"]}],
    "proofs": [{"wish": 1, "site": "www.kettleshop.org", "words": "kettle", "number": 30}, {"wish": 2, "site": "www.kettleshop.org", "words": "whistling", "number": 2},
               {"wish": 3, "in": "members", "number": 45}, {"wish": 4, "page": "https://www.promiseshop.org/", "shows": "We never close"}]}
READING, PLANNING, PAGE, JUDGING, MENDING = drafting.READ_REQUEST, drafting.MAKE_PLAN, drafting.WRITE_PAGE, builder.JUDGE, builder.MEND
WRONG = {"why": "It is right as it is.", "right": False, "edits": []}


def call(name, /, **inputs):
    return {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(inputs)}}


def turn(*calls, text="", thought=""):
    return {"choices": [{"message": {"role": "assistant", "content": text, "reasoning_content": thought} | ({"tool_calls": list(calls)} if calls else {})}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


class Pretend:
    """Answers every question of `build` well. `first` holds answers that it gives before that, and `asked` what it was asked."""
    trials = {"town_library": [turn(call("open_url", url=f"{LIBRARY}/news/book-club-moves")), turn(call("reserve_seat", date="2026-04-02", name="Ada Brook", seats=1)), turn(text="Done.")],
              "kettles": [turn(call("send_form", url=f"{SHOP}/search", method="GET", fields={"q": "whistling"})), None, turn(call("send_form", url=f"{SHOP}/checkout", method="POST", fields={})), turn(text="Done.")]}

    def __init__(self, plan=EXAMPLE, wishes=EXAMPLE_WISHES, **first):
        self.plan, self.wishes, self.asked, self._lock, self._numbers = plan, wishes, [], threading.Lock(), itertools.count(1)
        self.first = {name: iter(answers) for name, answers in first.items()}
        self.proofs = {}

    def __call__(self, handler, body):
        system, user = (message["content"] for message in body["messages"][:2])
        part = "trial" if "tools" in body else {READING: "reading", PLANNING: "planning", PAGE: "page", JUDGING: "judging", MENDING: "mending"}.get(system) or next(
            (name for name, text in drafting.WRITE_ITEMS.items() if text == system), "checking" if system.startswith(PROMPT[:40]) else system)
        with self._lock:
            self.asked.append((part, user, body))
            answer = next(self.first.get(part, iter(())), None)
        answer = answer(body) if callable(answer) else getattr(self, f"_{part}")(user, body) if answer is None else answer
        return answer if isinstance(answer, (dict, tuple)) and ("choices" in answer or isinstance(answer, tuple)) else says(answer if isinstance(answer, str) else json.dumps(answer))

    def count(self, part):
        return sum(one == part for one, _, _ in self.asked)

    def _reading(self, user, body):
        sentences = re.findall(r"(?m)^\d+\. (.*)$", user)
        return {"sentences": [{"number": number, "wishes": [sentence], "no_wish": ""} for number, sentence in enumerate(sentences, 1)]}

    def _planning(self, user, body):
        return self.plan

    def _page(self, user, body):
        url = re.search(r"NOW WRITE THE PAGE (\S+)", user)[1]
        page = next(page for page in self.plan["pages"] if page["url"] == url)
        links = re.search(r"It must link to (.*)", user)
        return "\n\n".join(["We are glad to help you.", *(f"It is {{{{{name}}}}}." for name in page["facts"]), *(f"{text}." for text in page["shows"]),
                            *([f"See [here]({link})." for link in links[1].split(", ")] if links else []), *filter(None, [page["records"]])])

    def _items(self, user, make):
        return [make(next(self._numbers)) for _ in range(int(re.search(r"Now write (\d+)", user)[1]))]

    def _pages(self, user, body):
        book = "books" in user.partition("THE GROUP")[2]
        return {"pages": self._items(user, lambda n: {"title": f"The heron, part {n}" if book else f"Green tea {n}", "date": "" if book else "2026-05-04", "author": "" if book else "Jo Lind",
                                                      "text": f"It stands on shelf {n}." if book else f"This tea came by ship number {n}."})}

    def _products(self, user, body):
        return {"products": self._items(user, lambda n: {"title": f"Fernhill kettle no. {n}", "price": f"{22 + n % 60}.{n % 100:02d}", "stock": n, "description": f"It holds {n} cups."})}

    def _records(self, user, body):
        return {"records": self._items(user, lambda n: {"name": f"Member {n}", "since": 2000 + n % 20})}

    def _judging(self, user, body):
        wishes = re.findall(r"(?m)^(\d+)\. ", user.rpartition("THE WISHES\n")[2])
        return {"wishes": [{"wish": int(n), "kept": True, "quote": self.proofs.get(int(n), "PAGE https://www."), "why": ""} for n in wishes], "missing": []}

    def _checking(self, user, body):
        return {"findings": []}

    def _mending(self, user, body):
        return WRONG

    def _trial(self, user, body):
        steps = self.trials[self.plan["world"]["id"]]
        step = steps[min(sum(message["role"] == "assistant" for message in body["messages"]), len(steps) - 1)]
        if step is None:  # it reads the search results, as an agent would
            key = re.search(r"\(https://www\.kettleshop\.org/product/(\w+)\)\s*\$18\.40", body["messages"][-1]["content"])[1]
            step = turn(call("send_form", url=f"{SHOP}/cart/add", method="POST", fields={"id": key, "quantity": 2}))
        return step


class Direct(Model):
    """The usual client with all its checks, but without a network. Thousands of connections in a minute use up the ports of Windows."""

    def __init__(self, answer, **options):
        super().__init__("http://127.0.0.1:1/v1", "test-model", KEY, **options)
        self.answer, self.seen = answer, []

    def _send(self, path, data, seconds):
        self.seen.append(json.loads(data))
        answer = self.answer(None, self.seen[-1]) if callable(self.answer) else self.answer
        status, _, reply = answer if isinstance(answer, tuple) else (200, {}, answer)
        text = json.dumps(reply)
        return status, json.loads(text), len(text)


class Building(unittest.TestCase):
    def setUp(self):
        self.waits, self.told = [], []

    def folder(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def questions(self, answer, file=None, **options):
        self.model = Direct(answer, **{"max_tokens": 10 ** 9, "max_calls": 10 ** 9} | options)
        return Questions(self.model, file, self.waits.append)

    def build(self, answer, request=REQUEST, parallel=1, **options):
        return build(self.questions(answer, **options), request, "2026-12-26 10:00", parallel, self.told.append)


class WholeWay(Building):
    def test_the_example_of_the_instructions(self):
        for parallel in (1, 4):
            model = Pretend()
            files, report = self.build(model, parallel=parallel)
            self.assertEqual((report["finished"], report["left"], report["trial"]["passed"], report["trial"]["attempts"]), (True, [], True, 1))
            world = save(files, self.folder() / "library")
            self.assertEqual([found for _, found in world.asked][1], "6 on www.wexcombelibrary.org with the words shelf")
            self.assertEqual([one["wish"] for one in report["wishes"]], REQUEST.replace(". ", ".|").split("|"))
            self.assertEqual((exact_findings(world), model.count("page"), model.count("mending")), ([], 4, 0))
            self.assertIn("THE TASK OF THE AGENT", model.asked[2][1])
            seen = [user.partition("TEXTS THAT ARE FINISHED")[2].count("We are glad") for part, user, _ in model.asked if part == "page"]
            self.assertEqual(seen, [0, 1, 2, 3] if parallel == 1 else [0] * 4)
            self.assertNotRegex(json.dumps(files), "more_pages|Soon")

    def test_a_shop_records_and_numbers(self):
        model = Pretend(GEAR, GEAR_WISHES)
        files, report = self.build(model, "\n".join(GEAR_WISHES), 3)
        self.assertEqual((report["finished"], report["trial"]["passed"], report["left"]), (True, True, []))
        folder = self.folder() / "new" / "kettles"
        world = save(files, folder)
        shop, notes = world.sites["www.kettleshop.org"], world.sites["www.promiseshop.org"]
        self.assertEqual((len(shop.products), shop.count("whistling"), len(notes.articles), notes.count("tea"), len(world.memory["members"])), (30, 2, 9, 8, 45))
        self.assertEqual(len({row[0] for row in shop.products.values()}), 30)
        self.assertEqual(len({record["name"] for record in world.memory["members"].values()}), 45)
        self.assertNotIn("ITEM", json.dumps(files))
        self.assertEqual(list(shop.products), sorted(shop.products))
        self.assertTrue(all(re.fullmatch("[A-Z2-7]{10}", key) for key in shop.products))
        self.assertEqual({key: row[4] for key, row in shop.products.items() if "Brisk" in row[0]}, {next(iter(world.rules[0][1][1])): "Whistles. Loudly."})
        self.assertTrue(all(2200 <= row[2] <= 9000 for row in shop.products.values() if "Fernhill" in row[0]))
        people = (folder / "README.md").read_text("utf-8")
        for part in ("# A finished world", "Kept: A shop with 30 kettles called Kettle Corner (PAGE https://www.; 30 on www.kettleshop.org with the words kettle)", "The money is dollars.",
                     "## Problems that are left\n\n- None"):
            self.assertIn(part, people)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["README.md", "sites", "world.json"])

    def test_a_build_that_stops_goes_on_without_asking_again(self):
        whole = Pretend(GEAR, GEAR_WISHES)
        expected, _ = self.build(whole, "\n".join(GEAR_WISHES))
        file, model, stops = self.folder() / "answers.jsonl", Pretend(GEAR, GEAR_WISHES), 0
        calls = iter(range(10 ** 6))
        while True:
            def broken(handler, body):  # every fourth answer, the service breaks down
                return (500, {}, {}) if next(calls) % 4 == 3 else model(handler, body)
            try:
                with mock.patch.object(questions, "WAITS", ()):
                    files, report = self.build(broken, "\n".join(GEAR_WISHES), file=file)
                break
            except NoAnswer as error:
                self.assertIn("did not work", str(error))
                stops += 1
                file.write_text(file.read_text("utf-8") + '["half a li', "utf-8")  # as if it was killed while it wrote
                file.write_text(file.read_text("utf-8") + "\n", "utf-8")
        self.assertGreater(stops, 3)
        self.assertTrue(report["finished"])
        self.assertEqual(files, expected)
        self.assertEqual(len(model.asked), len(whole.asked))  # nothing was asked twice

    def test_the_first_real_problem_is_named_and_stops_the_rest(self):
        plan = copy.deepcopy(GEAR)
        plan["more_products"][0]["number"], plan["proofs"][0]["number"] = 500, 502
        bad = itertools.repeat({"records": []})
        model = Pretend(plan, GEAR_WISHES, records=bad)
        with self.assertRaisesRegex(NoAnswer, "^group 3, from 1: .*needs a list records"):
            self.build(model, "\n".join(["A shop with 502 kettles called Kettle Corner", *GEAR_WISHES[1:]]), 3)
        self.assertLess(model.count("products"), 20)
        self.assertIn("stopping as soon as the answers that are on their way are kept", self.told)

    def test_the_token_limit(self):
        with self.assertRaisesRegex(NoAnswer, "token limit was reached. Allow more with --model-tokens"):
            self.build(Pretend(), max_tokens=2_000)
        with mock.patch.object(builder, "tokens_for", lambda world, background: (10 ** 9, 5)), self.assertRaisesRegex(NoAnswer, "takes about 1,000,000,000 tokens, and 999,"):
            self.build(Pretend(), max_tokens=10 ** 9)


class Request(Building):
    def read(self, request, *answers):
        self.pretend = Pretend(reading=[{"sentences": [{"number": n, "wishes": wishes, "no_wish": why} for n, wishes, why in answer]} if isinstance(answer, list) else answer for answer in answers])
        return read_request(self.questions(self.pretend), request)

    def complaint(self, request, bad, good):
        self.read(request, bad, good)
        self.assertEqual(self.pretend.count("reading"), 2)
        return self.pretend.asked[1][2]["messages"][-1]["content"]

    def test_the_sentences(self):
        for request, sentences in (
                ("One. Two! Three?\nFour", ["One.", "Two!", "Three?", "Four"]), ("- a\n* b\n\u2022 c\n\n- 5 degrees\n-5 degrees", ["a", "b", "c", "5 degrees", "-5 degrees"]),
                ("1. A shop\n2) A page\n3. A tool", ["A shop", "A page", "A tool"]), ("1. A\n2. B\nAlso:\n1. C\n2. D", ["A", "B", "Also:", "C", "D"]),
                ("12. March is the day\n7 cats", ["12.", "March is the day", "7 cats"]), ("1. March is the day", ["1.", "March is the day"]),
                ("Pay 3.50 at www.a.example. Then go", ["Pay 3.50 at www.a.example.", "Then go"]), ("\u4e00\u3002\u4e8c\uff01", ["\u4e00\u3002", "\u4e8c\uff01"]), ("---\nA\n...", ["A"])):
            self.assertEqual(drafting._sentences(request), sentences, request)

    def test_what_gets_lost_is_asked_for_again(self):
        request = 'A shop of Ivar Holm has 1,000 lamps at 5.50, called "Red  sun".'
        whole = ["Ivar Holm has a shop with 1000 lamps for 5.5.", "It is called \u201cRed sun\u201d."]
        for wishes, lost in ((["Ivar Holm has a shop with many lamps at 5.50 called Red sun"], "1,000"), (["Holm has 1000 lamps at 5.50 called Red sun"], "Ivar"),
                             (["Ivar Holm has 1000 lamps at 5.50 called Red moon"], "Red  sun"), (["Ivar Holm has 1000 lamps at 5.05, Red sun"], "5.50")):
            self.assertIn(f"the wishes of sentence 1 have lost {lost}", self.complaint(request, [(1, wishes, "")], [(1, whole, "")]))
        for bad, reason in (([], "sentences 1 to 1 once"), ([(1, whole, ""), (1, ["Something"], "")], "sentences 1 to 1 once"), ([(2, whole, "")], "sentences 1 to 1 once"),
                            ([(1, [], "")], "has no wish"), ([(1, [], "Only talk")], "what 1,000, 5.50 means"), ([(1, whole + [" "], "")], "is empty"),
                            ([(1, whole + ["x" * 401], "")], "more than 400"), ("Sure!", "no JSON"), ('{"sentences": [{"number": true, "wishes": [], "no_wish": ""}]}', "type integer")):
            self.assertIn(reason, self.complaint(request, bad, [(1, whole, "")]))
        self.assertIn("sentence 1 has no wish: 'Some lamps.'", self.complaint("Some lamps.", [(1, [], " ")], [(1, ["Some lamps"], "")]))
        self.assertEqual(self.read("Hello 5 friends.\nA shop.", [(1, [], "A greeting to 5 people"), (2, ["A  shop"], "")]), (["A shop"], [("Hello 5 friends.", "A greeting to 5 people")]))

    def test_numbers_in_words_count_like_those_in_digits(self):
        for request, wish in (("It has twenty lamps.", "It has 20 lamps"), ("It has 20 lamps.", "It has twenty lamps"), ("Twenty-five lamps for a thousand euros.", "25 lamps for 1,000 euros"),
                              ("It has two hundred and five lamps.", "It has 205 lamps"), ("One of them is red, and no one buys it.", "A lamp is red and nobody buys it"),
                              ("It is the twenty-first lamp.", "It is lamp 21"), ("Often a lamp is sixty-watt.", "Often a lamp has 60 watts")):
            with self.subTest(request):
                self.assertEqual(self.read(request, [(1, [wish], "")]), ([wish], []))
        for request, wish, lost in (("It has twenty lamps.", "It has many lamps", "twenty"), ("It has twenty lamps.", "It has 25 lamps, twenty-five", "twenty"),
                                    ("It has twenty-five lamps.", "It has 20 or 5 lamps", "twenty-five"), ("It has 20 lamps.", "It has twenty-one lamps", "20"),
                                    ("It has Two  hundred lamps.", "It has 2 or 100 lamps", "Two  hundred"), ("It costs 1 euro.", "It costs little", "1")):
            with self.subTest(wish):
                self.assertIn(f"the wishes of sentence 1 have lost {lost}", self.complaint(request, [(1, [wish], "")], [(1, [request], "")]))
        self.assertIn("and what ten means", self.complaint("Hello ten friends.\nA shop.", [(1, [], "A greeting"), (2, ["A shop"], "")], [(1, [], "A greeting to 10 people"), (2, ["A shop"], "")]))

    def test_every_number_up_to_9999_in_words(self):
        ones = "x one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
        tens = "x x twenty thirty forty fifty sixty seventy eighty ninety".split()
        def spell(number, link, hyphen):
            if number < 20:
                return ones[number]
            if number < 100:
                return tens[number // 10] + (hyphen + ones[number % 10] if number % 10 else "")
            size, name = (1000, "thousand") if number > 999 else (100, "hundred")
            return f"{spell(number // size, link, hyphen)} {name}" + (f"{link if number % size < 100 else ' '}{spell(number % size, link, hyphen)}" if number % size else "")
        self.assertEqual((spell(2027, " and ", "-"), spell(4100, " ", " ")), ("two thousand and twenty-seven", "four thousand one hundred"))
        for link, hyphen in ((" and ", "-"), (" ", " "), (" and\n", "\u2011")):
            for number in range(1, 10_000):
                words = spell(number, link, hyphen)
                self.assertEqual(drafting._numbers(f"about {words}, or"), [(str(number), words)])
        for number in range(1, 100):  # two numbers stay two
            for other in (3, 20, 47, 200, 350):
                one, two = f"{ones[number % 9 + 1]} hundred", spell(other, " and ", "-")
                for between in (", ", " or ", " to "):
                    self.assertEqual([value for value, _ in drafting._numbers(one + between + two)], [str(100 * (number % 9 + 1)), str(other)])
        for text, values in (("from one hundred and two hundred", ["100", "200"]), ("from five thousand and two thousand", ["5000", "2000"]), ("twenty ten", ["20", "10"]),
                             ("A hundred and a thousand", ["100", "1000"]), ("two\n      hundred", ["200"])):
            self.assertEqual([value for value, _ in drafting._numbers(text)], values)
        for text in ("often attended, tend, sixties, hundreds of thousands, tone, weight", "the twenty-third", ""):
            self.assertEqual(drafting._numbers(text), [])

    def test_a_name_at_the_start_of_a_sentence(self):
        request = "The shop is called Holm. Holm sells lamps. The owner is Ada Holm. Lamps are cheap. Museum visits are free. It is in Museum Street, near the museum."
        whole = [(1, ["The shop is called Holm"], ""), (2, ["Holm sells lamps"], ""), (3, ["The owner is Ada Holm"], ""), (4, ["The lamps are cheap"], ""), (5, ["Visits are free"], ""), (6, ["It is in Museum Street"], "")]
        self.assertEqual(len(self.read(request, whole)[0]), 6)  # "Lamps", "The" and "Museum" are no names there
        self.assertIn("the wishes of sentence 2 have lost Holm", self.complaint(request, [*whole[:1], (2, ["The shop sells lamps"], ""), *whole[2:]], whole))
        with self.assertRaisesRegex(ValueError, "wish 4 names Ostby, but nothing in the plan does"):
            read_plan(copy.deepcopy(GEAR), [*GEAR_WISHES[:3], "Ostby is open", "The owner is called Ostby"])

    def test_numbers_are_found_quickly_in_hostile_text(self):
        for text in ("twenty " * 40_000, "one" + " " * 200_000 + "hundred", "one hundred and " * 20_000, "a hundred a thousand " * 10_000, "twenty-" * 40_000):
            began = time.monotonic()
            drafting._missing(text[:20_000], text, set())
            for number in range(200):  # as many wishes as there can be
                drafting._missing(f"wish {number}", text, set())
            self.assertLess(time.monotonic() - began, 5)

    def test_requests_that_cannot_be_used(self):
        for request in ("", " \n", "...", "x" * 20_001, "a\x00b", "a\x1b[2J", "a\ud800", "a product called ITEM-7"):
            with self.assertRaises(CannotBuild):
                self.read(request)
            self.assertEqual(self.pretend.asked, [])
        with self.assertRaisesRegex(CannotBuild, "0 wishes"):
            self.read("Hello.", [(1, [], "A greeting")])
        with self.assertRaisesRegex(CannotBuild, "201 wishes"):
            self.read("A shop.", [(1, ["A shop"] * 201, "")])


class Plan(Building):
    def refuse(self, reason, change, plan=GEAR, wishes=GEAR_WISHES):
        changed = copy.deepcopy(plan)
        change(changed)
        with self.subTest(reason), self.assertRaisesRegex(ValueError, reason) as caught:
            read_plan(changed, list(wishes))
        return str(caught.exception)

    def test_an_address_from_examples_only_if_a_wish_asks_for_it(self):
        def change(plan):
            plan["world"]["sites"]["www.example.org"] = {"kind": "shop", "name": "Extra"}
            plan["products"].append(plan["products"][0] | {"shop": "www.example.org", "id": "ITEM-9"})
            plan["assumptions"].append("The second shop is called www.example.org.")  # that is no wish
        self.refuse("the address 'www.example.org' is known from examples, so give this site an ordinary one", change)
        plan = copy.deepcopy(GEAR)
        change(plan)
        self.assertIn("www.example.org", read_plan(plan, [GEAR_WISHES[0], *GEAR_WISHES[1:3], f"{GEAR_WISHES[3]}. There is also example.org"]).world["sites"])

    def test_who_plans_and_who_writes_knows_the_signs_of_a_test(self):
        self.assertIn(SIGNS, drafting.MAKE_PLAN)
        for told in (drafting.WRITE_PAGE, *drafting.WRITE_ITEMS.values()):
            self.assertIn("known from examples or films", told)

    def test_everything_that_a_plan_can_get_wrong(self):
        def put(path, value):
            def change(plan):
                *way, last = path
                for step in way:
                    plan = plan[step]
                plan[last] = value
            return change
        page, product, note, group, people = ("pages", 0), ("products", 0), ("more_pages", 0), ("more_products", 0), ("more_records", 0)
        for path, value, reason in (
                (("extra",), 1, "must not have: extra"), (("pages",), {}, "type array"), (("world",), [], "type object"), (("world", "sites"), [], "sites must be an object"),
                (("world", "memory"), {"members": {}}, "must be a list"), (("world", "asked"), [], "leave asked out"), (("world", "max_actions"), 40, "leave max_actions out"),
                (("world", "today"), "soon", "looks like 2031"), (("world", "facts", "spare"), "x", "shows these facts, .*: spare"),
                (("world", "rules"), [{"answer": "7"}, {"called": {"tool": "x"}}], "x"), (("world", "sites", "con.example"), {"kind": "shop", "name": "C"}, "every computer"),
                (("world", "sites", f"{'a' * 60}.{'b' * 60}.example"), {"kind": "shop", "name": "C"}, "every computer"),
                ((*page, "url"), "https://www.promiseshop.org/../x", "each part of the address"), ((*page, "url"), f"{SHOP}/a", "is on the site of a shop. Riftis makes all its pages"),
                ((*page, "title"), "**Open**", "as it is"), ((*page, "title"), "A\nB", "one line|join these lines"), ((*page, "title"), " ", "needs a title"), ((*page, "date"), "2026-05-05\nAuthor: x", "one line each"),
                ((*page, "date"), "May", "looks like 2031"), ((*page, "shows"), ["We __never__ close"], "as it is"), ((*page, "facts"), ["prices"], "has 'prices' under facts"), ((*page, "facts"), [], "shows these facts, .*: price"),
                ((*page, "links"), ["contact"], "looks like /contact"), ((*page, "links"), ["/none"], "does not have"), ((*page, "records"), "{{find members}}", "needs {{/find}}"),
                ((*product, "id"), "BEST", "looks like ITEM-1"), ((*product, "id"), "ITEM-2", "the same id"), ((*product, "id"), "ITEM-9", "ITEM-1 is not under products"),
                ((*product, "shop"), "www.promiseshop.org", "is no shop"), ((*product, "price"), "18,40", "a price looks like"), ((*product, "description"), "<b>new</b>", "as it is"),
                ((*product, "stock"), 1, "ordered|keep"), ((*note, "number"), 0, "number from 1"), ((*note, "number"), 10_001, "at most 10,000"), (("more_pages",), [GEAR["more_pages"][0] | {"number": number} for number in (-20_000, 20_000)], "at most 10,000"), ((*note, "number"), 9_990, "at most 10000 files|at most 10,000"),
                ((*note, "folder"), "https://www.promiseshop.org/aux", "each part of the address"), ((*note, "folder"), f"https://www.promiseshop.org/{'long' * 20}", "too long"),
                ((*note, "date_from"), "", "date_from and date_to"), ((*note, "date_from"), "2026-12-21", "date_from and date_to"), ((*note, "date_to"), "2027-01-05", "already over"),
                ((*note, "words"), "{{price}}", "no double braces"), ((*group, "price_from"), "91", "higher than"), ((*group, "words"), "whistling kettle", "30 on|not 2"), ((*group, "number"), 27, "29 on www.kettleshop.org"),
                ((*people, "list"), "none", "has no list"), ((*people, "example"), {}, "an example with fields"), ((*people, "unique"), ["age"], "unique can name only"),
                ((*people, "example"), {"name": "Bo"}, "the same fields"), ((*people, "number"), 40, "41 records in members"),
                (("proofs", 0, "wish"), 9, "from 1 to 4"), (("proofs", 0, "wish"), True, "from 1 to 4"), (("proofs", 0), {"wish": 2, "tool": "find_member"}, "no proof: 1"), (("proofs", 0), {"wish": 1}, "something to count"),
                (("proofs", 0), {"wish": 1, "judge": " "}, "does not know: 'judge'"), (("proofs", 3, "shows"), "We close", "does not show We close")):
            self.refuse(reason, put(path, value))
        self.refuse("two pages have the address", lambda plan: plan["pages"].append(plan["pages"][0] | {"url": "https://www.promiseshop.org"}))
        self.refuse("two pages have the address", lambda plan: plan["pages"].extend([plan["pages"][0] | {"url": "https://www.promiseshop.org/Ab"}, plan["pages"][0] | {"url": "https://www.promiseshop.org/aB"}]))

    def test_every_mistake_is_named_at_once(self):
        def change(plan):
            plan["pages"][0]["title"], plan["products"][1]["shop"], plan["more_records"][0]["list"] = "`Open`", "x.example", "none"
        self.refuse("as it is.*'x.example' is no shop.*has no list 'none'.*; wish 1 names 99", change, wishes=("99 kettles", *GEAR_WISHES[1:]))
        text = self.refuse("wish 1 names 31, Nordkette", lambda plan: None, wishes=("31 kettles by Nordkette", "The agent is Ulla", *GEAR_WISHES[2:]))
        self.assertIn("wish 2 names Ulla", text)

    def test_many_mistakes_need_few_answers(self):
        """Somebody corrects only what a refusal names. With one mistake in each refusal, 18 of them would need more answers than `build` allows."""
        def page(name, **more):
            one = {"url": f"{LIBRARY}/x/{name}", "title": f"Note {name}", "date": "2026-03-01", "author": "", "says": "Something.", "facts": [], "shows": [], "links": [], "records": ""} | more
            return f"x/{name}", lambda plan: plan["pages"].append(one), lambda plan: plan["pages"].remove(one)

        def tool(name, **more):
            one = {"description": "Sends.", "inputs": {"name": "string"}, "replies": [{"reply": {"ok": "yes"}}]} | more
            return name, lambda plan: plan["world"]["tools"].update({name: one}), lambda plan: plan["world"]["tools"].pop(name)

        def rule(name, one):
            return name, lambda plan: plan["world"]["rules"].append(one), lambda plan: plan["world"]["rules"].remove(one)

        def fact(name):
            return name, lambda plan: plan["world"]["facts"].update({name: "Nobody shows this"}), lambda plan: plan["world"]["facts"].pop(name)
        mistakes = [page("p1", records="{{found.a}}"), page("p2", records="{{find meetings}} a"), page("p3", shows=["{{nothing}}"]), page("p4", shows=["{{input.name}}"]), page("p5", date="5 March"),
                    page("p6", links=["/nowhere"]), page("p7", records="{{find visitors}}a{{/find}}"), page("p8", records="{{find meetings}}{{found.colour}}{{/find}}"),
                    tool("t1", replies=[]), tool("t2", inputs={"name": "text"}), tool("t3", replies=[{"reply": {"a": "{{input.town}}"}}]), tool("t4", replies=[{"find": {"in": "visitors"}, "reply": {}}, {"reply": {}}]),
                    tool("submit_answer"), rule("r1", {"visited": f"{LIBRARY}/r1"}), rule("r2", {"called": {"tool": "r2"}}), rule("r3.example", {"ordered": {"r3.example": {"A": 1}}}), fact("f1"), fact("f2")]

        def answers(left):
            plan, count = copy.deepcopy(EXAMPLE), 1
            for _, put, _ in left:
                put(plan)
            while True:
                try:
                    read_plan(copy.deepcopy(plan), EXAMPLE_WISHES)
                    self.assertEqual(left, [])
                    return count
                except ValueError as error:
                    told = str(error)
                named = [one for one in left if re.search(rf"(?<!\w){re.escape(one[0])}(?!\w)", told)]
                self.assertTrue(named, told)  # each refusal says where at least one mistake is
                for one in named:
                    one[2](plan)
                    left.remove(one)
                count += 1
        for mistake in mistakes:
            with self.subTest(mistake[0]):
                self.assertEqual(answers([mistake]), 2)
        self.assertLessEqual(answers(list(mistakes)), 5)
        self.refuse("ITEM-7, ITEM-8 are not under products", lambda plan: plan["pages"][0].update(says="See ITEM-7 and ITEM-8, or ITEM-7."))
        for reason, change in (("/product/ITEM-1' is on the site of a shop", lambda plan: plan["pages"].append(plan["pages"][0] | {"url": f"{SHOP}/product/ITEM-1"})),  # as the model knows it, and not by its code
                               ("0 of ITEM-1 and not 2", lambda plan: plan["products"][0].update(stock=1))):
            self.refuse(reason, change)
        self.refuse("looks like ITEM-1 and not 'BEST', 'WORST'", lambda plan: (plan["products"][0].update(id="BEST"), plan["products"][1].update(id="WORST")))

    def test_a_world_without_facts(self):
        def drop(plan):
            plan["pages"][0]["facts"] = []
            del plan["world"]["facts"]
        plan = copy.deepcopy(GEAR)
        drop(plan)
        self.assertEqual(json.loads(read_plan(plan, GEAR_WISHES).files()["world.json"])["facts"], {})
        self.refuse("there is no fact called 'price'", lambda plan: (drop(plan), plan["pages"][0]["shows"].append("It costs {{price}}")))

    def test_a_plan_without_its_empty_parts_is_the_same(self):
        for plan, wishes in ((GEAR, GEAR_WISHES), (EXAMPLE, EXAMPLE_WISHES)):
            short = copy.deepcopy(plan)
            for name, part in plan.items():
                if not part:
                    del short[name]
                for item, copied in zip(part, short.get(name, ())) if isinstance(part, list) else ():
                    for key in item if isinstance(item, dict) else ():
                        if item[key] in ("", []):
                            del copied[key]
            for name in ("rules", "tools", "memory", "facts"):  # some models write these beside the world
                short[name] = short["world"].pop(name)
            self.assertLess(len(json.dumps(short)), len(json.dumps(plan)))
            self.assertEqual(*({name: json.loads(text) if name == "world.json" else text for name, text in read_plan(json.loads(drafting._corrected("", json.dumps(one))), list(wishes)).files().items()} for one in (short, plan)))
        for name, reason in (("title", "/ needs a title"), ("says", "/ needs the part says"), ("url", "'' is no page")):
            self.refuse(rf"pages of the plan, number 1{'' if name == 'url' else r' \(https://www.promiseshop.org/\)'} needs the part {name}$", lambda plan: plan["pages"][0].pop(name))
            self.refuse(reason, lambda plan: plan["pages"][0].update({name: ""}))
        self.refuse("number 1 needs the part about", lambda plan: plan["more_pages"][0].pop("about"))
        self.refuse("more_pages-1 needs the part about", lambda plan: plan["more_pages"][0].update(about=" "))
        self.refuse("needs the part stock", lambda plan: plan["products"][0].pop("stock"))
        self.refuse("no proof: 1, 2, 3, 4.*\"wish\": 1, \"judge\"", lambda plan: plan.pop("proofs"))

    def test_differences_that_are_only_form(self):
        plan = copy.deepcopy(GEAR)
        for product in (*plan["products"], *plan["more_products"]):
            del product["shop"]  # there is only one
        plan["products"][1].update(price=21.0, stock="4")
        plan["more_products"][0].update(price_from=22, words=None)
        plan["more_pages"][0]["number"] = "8"
        plan["pages"][0].update(shows="We never close", facts="price")
        expected = copy.deepcopy(GEAR)
        expected["products"][1]["price"], expected["more_products"][0]["price_from"], expected["more_products"][0]["words"] = "21.0", "22", ""
        self.assertEqual(read_plan(plan, list(GEAR_WISHES)).files(), read_plan(expected, list(GEAR_WISHES)).files())
        def two_shops(plan):
            plan["world"]["sites"]["www.teashop.org"] = {"kind": "shop", "name": "Tea"}
        self.refuse(r"products of the plan, number 1 \(ITEM-1\) needs the part shop", lambda plan: (two_shops(plan), plan["products"][0].pop("shop")))
        self.refuse("'x.example' is no shop in this world. Its shops are: www.kettleshop.org, www.teashop.org", lambda plan: (two_shops(plan), plan["products"][0].update(shop="x.example")))
        for name, value in (("stock", "4.5"), ("stock", "four"), ("stock", True), ("stock", 4.0), ("price", True), ("price", [21])):
            self.refuse(rf"{name} of products of the plan, number 1 \(ITEM-1\) must be of the type \w+ and not {re.escape(json.dumps(value))}", lambda plan: plan["products"][0].update({name: value}))

    def test_a_fact_that_nobody_wrote_down(self):
        text = self.refuse("https://www.promiseshop.org/ has 'hours' under facts, but the facts of the world have no such name", lambda plan: (plan["pages"][0]["facts"].append("hours"), plan["pages"].append(plan["pages"][0] | {"url": "https://www.promiseshop.org/b"})))
        self.assertIn("/b has 'hours'", text)

    def test_a_message_says_which_page_and_what_to_do(self):
        """With "number 1 of number 1" and "no page shows this fact", a small model corrected the wrong place until its tries were over."""
        self.refuse(r'^shows of pages of the plan, number 1 \(https://www.promiseshop.org/\), number 2 must be of the type string and not \{"name": "Tea"\}$',
                    lambda plan: plan["pages"][0]["shows"].append({"name": "Tea"}))
        self.refuse(r'^no page or tool shows these facts, so the agent could not know them\. A page shows a fact if the name of the fact is in the list "facts" of this page\. '
                    r'If it is needed nowhere, remove it from the world with null instead of its text: price$', lambda plan: plan["pages"][0].update(facts=[], shows=["We never close", "18.40"]))
        self.assertLess(len(self.refuse("must be of the type integer and not", lambda plan: plan["products"][0].update(stock="x" * 5000))), 250)
        for change in ({"world": {"facts": {"price": None}}}, {"pages": [{"url": "https://www.promiseshop.org/", "facts": ["price"]}]}):  # both ways that it names work
            plan = copy.deepcopy(GEAR)
            plan["pages"][0]["facts"] = []
            read_plan(json.loads(drafting._corrected(json.dumps(plan), json.dumps(change))), list(GEAR_WISHES))

    def test_sold_out_can_be_proven(self):
        plan = copy.deepcopy(GEAR)
        plan["products"][1]["stock"] = 0
        plan["proofs"].append({"wish": 2, "page": f"{SHOP}/product/ITEM-2", "shows": "Out of stock"})
        read_plan(plan, list(GEAR_WISHES))
        self.refuse("does not show Out of stock", lambda plan: plan["products"][1].update(stock=4), plan)

    def test_missing_settings_are_named_first(self):
        text = self.refuse("^world needs rules, sites$", lambda plan: (plan["world"].pop("sites"), plan["world"].pop("rules"), plan["world"].pop("facts")))
        self.assertNotIn("address", text)

    def test_all_mistakes_in_the_form_are_named_at_once(self):
        text = self.refuse(r'number 1 \(ITEM-1\) needs the part stock; stock of products of the plan, number 2 \(ITEM-2\) must be of the type integer and not "four"',
                           lambda plan: (plan["products"][0].pop("stock"), plan["products"][1].update(stock="four"), plan.update(extra=1), plan["world"].update(facts=1)))
        self.assertIn("must not have: extra", text)
        self.assertLess(len(self.refuse("must be of the type object", lambda plan: plan.update(pages=[5] * 5000))), 2000)

    def test_the_name_of_a_site_is_checked_before_its_addresses(self):
        def change(plan):
            plan["world"]["sites"] = {f"https://{name}/": site for name, site in plan["world"]["sites"].items()}
        text = self.refuse("^a site needs a name such as www.wexcombelibrary.org, .*without https:// or a slash, not 'https://www.kettleshop.org/'$", change)
        self.assertNotIn("https://https://", text)

    def test_what_a_correction_changes(self):
        page, product = GEAR["pages"][0], GEAR["products"][1]
        proofs, new = GEAR["proofs"], {"wish": 2, "judge": "In the shop."}
        for changes, expected in (
                ({}, {}), ({"proofs": [new]}, {"proofs": [proofs[0], new, *proofs[2:]]}), ({"proofs": [new, new | {"judge": "x"}]}, {"proofs": [proofs[0], new, new | {"judge": "x"}, *proofs[2:]]}),
                ({"pages": [page | {"url": "/new"}]}, {"pages": [page, page | {"url": "https://www.promiseshop.org/new"}]}), ({"pages": [page | {"title": "New"}]}, {"pages": [page | {"title": "New"}]}),
                ({"pages": [{"url": page["url"], "remove": True}]}, {"pages": []}), ({"products": [product | {"stock": 0}]}, {"products": [GEAR["products"][0], product | {"stock": 0}]}),
                ({"products": [{"id": "ITEM-2", "stock": 0}]}, {"products": [GEAR["products"][0], product | {"stock": 0}]}), ({"world": {"products": [{"id": "ITEM-2", "stock": 0}]}}, {"products": [GEAR["products"][0], product | {"stock": 0}]}),
                ({"world": {"memory": {}, "tools": {"find_member": {}}}}, {"world": GEAR["world"] | {"memory": {}, "tools": {"find_member": {}}}}), ({"world": {}}, {}),
                ({"more_pages": [{"folder": GEAR["more_pages"][0]["folder"], "number": 9}]}, {"more_pages": [GEAR["more_pages"][0] | {"number": 9}]}),
                ({"assumptions": ["More.", "The money is dollars."]}, {"assumptions": ["The money is dollars.", "More."]}),
                ({"more_records": [{"list": "x"}]}, {"more_records": [*GEAR["more_records"], {"list": "x"}]}), ({"more_products": []}, {}), ({"pages": 5}, {"pages": 5}), ({"pages": [5, "x"]}, {"pages": [page, 5, "x"]}),
                ({"world": {"tools": {"find_member": None}}}, {"world": GEAR["world"] | {"tools": {}}}), ({"world": {"tools": None, "days": 2}}, {"world": {name: item for name, item in GEAR["world"].items() if name != "tools"} | {"days": 2}}),
                ({"facts": {"a": "b"}, "world": {"rules": []}}, {"world": GEAR["world"] | {"facts": {"price": "18.40", "a": "b"}, "rules": []}}), ({"products": None}, {"products": "gone"})):
            with self.subTest(changes=changes):
                found = json.loads(drafting._corrected(json.dumps(GEAR), json.dumps(changes)))
                self.assertEqual(found, {name: item for name, item in (GEAR | expected).items() if item != "gone"})
        wrong = GEAR | {"more_records": [GEAR["more_records"][0] | {"words": "x", "size": 5}]}  # a model takes a part out by writing the rest again
        self.assertEqual(json.loads(drafting._corrected(json.dumps(wrong), json.dumps({"more_records": GEAR["more_records"]}))), GEAR)
        for answer, reason in (("[]", "no JSON object"), ('{"rules": [], "world": {"rules": [1]}}', "rules is there twice"), ('{"pages": [], "world": {"pages": [1]}}', "pages is there twice"), ('{"world": 5}', "world must be of the type object"), ('{"a": 1}\n{"b": 2}', "goes on after its end after '{\"a\": 1}.n' and before '{\"b\": 2}'.*one complete object"),
                               ('{"a": 1 "b": 2}', "is broken after '{\"a\": 1 ' and before '\"b\": 2}'")):
            with self.subTest(answer), self.assertRaisesRegex(ValueError, reason):
                drafting._corrected(json.dumps(GEAR), answer)

    def test_a_corrected_address_takes_the_place_of_the_old_one(self):
        base = "https://www.promiseshop.org"
        page, group = GEAR["pages"][0], GEAR["more_pages"][0]
        for old, new, whole in (("/a", f"{base}/a", f"{base}/a"), (f"{base}/a/", "/a", f"{base}/a"), ("/", base, f"{base}/"), (base, f"{base}/", f"{base}/"), (f"{base}/a/b/", f"{base}/a/b", f"{base}/a/b")):
            wrong = GEAR | {"pages": [page | {"url": old}], "more_pages": [group | {"folder": old}], "proofs": [{"wish": 4, "page": old}]}
            with self.subTest(old=old, new=new):
                found = json.loads(drafting._corrected(json.dumps(wrong), json.dumps({"pages": [{"url": new, "title": "New"}], "more_pages": [{"folder": new, "number": 9}]})))
                self.assertEqual((found["pages"], found["more_pages"], found["proofs"]), ([page | {"url": whole, "title": "New"}], [group | {"folder": whole, "number": 9}], [{"wish": 4, "page": whole}]))
        late = GEAR | {"world": {name: item for name, item in GEAR["world"].items() if name != "sites"}, "pages": [page | {"url": "/a"}]}  # the site comes later
        self.assertEqual(json.loads(drafting._corrected(json.dumps(late), json.dumps({"sites": GEAR["world"]["sites"]})))["pages"][0]["url"], f"{base}/a")
        two = copy.deepcopy(GEAR)
        two["world"]["sites"]["www.teashop.org"] = {"kind": "articles", "name": "Tea"}
        self.assertEqual(json.loads(drafting._corrected("", json.dumps(two | {"pages": [page | {"url": "/a"}]})))["pages"][0]["url"], "/a")  # nobody knows which site is meant

    def test_a_wrong_item_does_not_stay_beside_its_correction(self):
        shop, group = "www.kettleshop.org", GEAR["more_products"][0]
        bare = {name: item for name, item in group.items() if name != "shop"}
        other = bare | {"category": "Lids"}
        for name, old, new, expected in (
                ("more_products", [group, {"shop": shop, "number": 57}], [group | {"number": 9}], [group | {"number": 9}]),  # the second had no category
                ("more_products", [bare, other], [group | {"number": 9}], [group | {"number": 9}, other]),  # there is only one shop, so these are whole
                ("more_products", [group], [{"category": group["category"], "number": 9}], [group | {"number": 9}]),
                ("more_products", [{"shop": shop}], [], [{"shop": shop}]),  # nothing was corrected
                ("pages", [{"title": "A"}, 5, None, GEAR["pages"][0]], [{"url": "/a"}], [GEAR["pages"][0], {"url": "https://www.promiseshop.org/a"}]),
                ("pages", [{"url": ["/a"]}, {"url": ""}, {"url": True}], [{"url": "/a"}], [{"url": "https://www.promiseshop.org/a"}]),
                ("pages", [{"title": "A"}], [{"remove": True}], []), ("pages", [], [{"title": "A"}, {"title": "B"}], [{"title": "A"}, {"title": "B"}]),
                ("proofs", [{"wish": "5", "judge": "a"}, {"wish": 6, "judge": "b"}], [{"wish": 5, "judge": "c"}, {"wish": "6", "judge": "d"}], [{"wish": 5, "judge": "c"}, {"wish": "6", "judge": "d"}]),
                ("assumptions", ["A.", {"text": "B."}, 5], ["B."], ["A.", 5, "B."])):
            with self.subTest(name=name, old=old, new=new):
                self.assertEqual(json.loads(drafting._corrected(json.dumps(GEAR | {name: old}), json.dumps({name: new})))[name], expected)
        wrong = json.dumps({"world": {"facts": {"visit": {"day": "4 June"}, "number": 5, "price": "18.40"}}})
        for change in ({"world": {"facts": {"day": "4 June"}}}, {"facts": {"day": "4 June"}}):
            self.assertEqual(json.loads(drafting._corrected(wrong, json.dumps(change))), {"world": {"facts": {"price": "18.40", "day": "4 June"}}})
        for change in ({}, {"world": {"facts": {}}}, {"world": {"days": 2}}):  # nothing about these was corrected, or all of them go
            facts = json.loads(drafting._corrected(wrong, json.dumps(change)))["world"]["facts"]
            self.assertEqual(facts, {} if change.get("world") == {"facts": {}} else json.loads(wrong)["world"]["facts"])

    def test_all_wrong_facts_are_named_at_once(self):
        text = self.refuse("the fact visit must be one text and not dict. Write several facts if it has several parts, or null instead of it to remove it",
                           lambda plan: plan["world"]["facts"].update(visit={"day": "4 June"}, seats=5, open=None))
        self.assertTrue(all(part in text for part in ("the fact seats must be one text and not int", "the fact open must be one text and not NoneType")))
        for part in ("facts", "sites", "memory", "tools"):
            self.refuse(f"^{part} must be an object, in which each thing has its name", lambda plan: plan["world"].update({part: [{"name": "price"}]}))

    def test_a_key_that_is_there_twice(self):
        for text in ('{"a": 1, "world": {}, "world": {"b": 2}}', '{"x": {"world": 1, "world": 2}}}', '{"x": {"world": 1, "world": 2}}, "y": 1}', '{"x": 1}, "world": 1, "world": 2}'):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "the JSON has 'world' twice in one object, so nobody can know which one counts"):
                questions.read_json(text)
        self.assertEqual(questions.read_json('{"a": {"b": 1}, "c": {"b": 2}}'), {"a": {"b": 1}, "c": {"b": 2}})

    def test_tools_that_riftis_gives_itself(self):
        for name in ("submit_answer", "wait_until"):
            with self.subTest(name):
                reason = f"can name the tool {name}, because Riftis itself gives it to the agent. The rule for what the agent must answer is {{\"answer\": \"...\"}}"
                self.refuse(reason, lambda plan: plan["world"]["rules"].append({"called": {"tool": name, "with": {}, "times": 1}}))
                self.refuse(reason, lambda plan: plan["proofs"].append({"wish": 1, "tool": name}))
                self.refuse(f"^leave out the tool {name}", lambda plan: plan["world"]["tools"].update({name: {}}))

    def test_an_object_that_was_closed_too_early(self):
        self.assertEqual(questions.read_json('{"a": {"b": 1}}, "c": [2]}'), {"a": {"b": 1}, "c": [2]})
        self.assertEqual(questions.read_json('{"a": {"b": 1}}\n} }'), {"a": {"b": 1}})
        for wrong in ('{"a": 1}}, "c": 2}', '{"a": 1}} x }', '{"a": 1}, {"c": 2}', '{"a": 1}, "c": 2}, "d" 3}', '{"a": 1} "c": 2}'):
            with self.subTest(wrong), self.assertRaisesRegex(ValueError, "one complete object"):
                self.assertEqual(questions.read_json(wrong), None)

    def test_a_plan_is_corrected_in_parts(self):
        wrong = copy.deepcopy(EXAMPLE)
        wrong["world"].update(max_actions=77, task="Reserve ITEM-9.")
        del wrong["proofs"][3], wrong["pages"][2]
        file = self.folder() / "a.jsonl"
        model = Pretend(planning=[wrong, says("No."), {"proofs": EXAMPLE["proofs"], "world": [1]}, {"proofs": EXAMPLE["proofs"][3:], "rules": EXAMPLE["world"]["rules"]},
                                  {"pages": EXAMPLE["pages"][2:3], "world": {"task": EXAMPLE["world"]["task"]}}, {"world": {"max_actions": None}}])
        draft = make_plan(self.questions(model, file), REQUEST, list(EXAMPLE_WISHES), "2026-12-26 10:00")
        self.assertEqual(draft.files(), read_plan(copy.deepcopy(EXAMPLE), list(EXAMPLE_WISHES)).files())
        talks = [body["messages"] for _, _, body in model.asked]
        self.assertEqual(len(talks), 6)
        shown = [json.loads(talk[2]["content"]) for talk in talks[1:]]
        self.assertEqual(shown[0], shown[1])  # an answer that is no plan changes nothing
        self.assertEqual(shown[1], shown[2])
        self.assertEqual((shown[3]["proofs"], shown[3]["world"]["max_actions"], len(shown[3]["pages"])), (EXAMPLE["proofs"], 77, 3))
        self.assertIn("no JSON object", talks[2][3]["content"])
        self.assertIn("world must be of the type object", talks[3][3]["content"])
        self.assertTrue(all("only with one JSON object that has just what changes" in talk[3]["content"] for talk in talks[1:]))
        refused = [message["content"] for key, message in map(json.loads, file.read_text("utf-8").splitlines()) if key.startswith("refused")]
        self.assertEqual((refused[1], json.loads(refused[4])["pages"]), ("No.", EXAMPLE["pages"][2:3]))  # the answers themselves and not the plan so far
        again = make_plan(Questions(self.model, file), REQUEST, list(EXAMPLE_WISHES), "2026-12-26 10:00")
        self.assertEqual((again.files(), len(model.asked)), (draft.files(), 6))
        model = Pretend(planning=[says("No."), EXAMPLE])
        make_plan(self.questions(model), REQUEST, list(EXAMPLE_WISHES), "2026-12-26 10:00")
        self.assertIn("give the whole answer again", model.asked[1][2]["messages"][3]["content"])

    def test_settings_that_are_null_are_left_out(self):
        plan = copy.deepcopy(GEAR)
        plan["world"].update(days=None, minutes_per_action=None, authors=None, max_actions=None)
        self.assertEqual(json.loads(drafting._corrected("", json.dumps(plan))), GEAR)

    def test_an_address_that_is_not_whole_is_explained(self):
        self.refuse("'/news' is no page .* begin with https://www.promiseshop.org/$", lambda plan: plan["pages"].append(plan["pages"][0] | {"url": "/news"}))
        self.refuse("/' is on no site, because this world has no site of the kind articles. Add one under sites, or remove", lambda plan: plan["world"].update(sites={}))

    def test_mistakes_of_the_settings_do_not_hide_the_others(self):
        def change(plan):
            plan["world"].update(max_actions=40, asked=[])
            plan["world"]["sites"]["www.promiseshop.org"]["name"] = "Riftis"
            plan["world"]["rules"] = [{"called": {"tool": "x"}}]
        text = self.refuse("no tool", change)
        for part in ("'Riftis' gives this world away", "leave asked out", "leave max_actions out"):
            self.assertIn(part, text)
        text = self.refuse("show '`' as it is in '`Open`'", lambda plan: (change(plan), plan["pages"][0].update(title="`Open`")))
        self.assertIn("leave max_actions out", text)

    def test_a_limit_that_a_wish_gives_in_words(self):
        plan = copy.deepcopy(GEAR)
        plan["world"]["max_actions"] = 60
        self.assertEqual(read_world(read_plan(copy.deepcopy(plan), [*GEAR_WISHES[:3], f"{GEAR_WISHES[3]}, and the agent may take sixty steps"]).files()).max_actions, 60)
        wishes = [*GEAR_WISHES[:3], f"{GEAR_WISHES[3]}, and the agent may take five dozen steps"]
        with self.assertRaisesRegex(ValueError, "in words, explain that under assumptions with the number"):
            read_plan(copy.deepcopy(plan), wishes)
        plan["assumptions"].append("Five dozen steps are 60 actions.")
        self.assertEqual(read_world(read_plan(plan, wishes).files()).max_actions, 60)

    def test_nothing_in_the_plan_gives_the_world_away(self):
        self.refuse("'Riftis' gives this world away", lambda plan: plan["world"]["sites"]["www.kettleshop.org"].update(name="Riftis Kettles"))
        self.refuse("'Lorem ipsum' gives this world away", lambda plan: plan["world"]["memory"]["members"].append({"name": "Lorem ipsum", "since": 2019}))
        self.refuse("gives this world away", lambda plan: plan["world"]["tools"]["find_member"].update(description="Finds [your member]."))

    def test_a_wish_that_the_plan_forgot_is_not_proven_by_itself(self):
        wishes = [*GEAR_WISHES[:3], 'The page says "We always sleep"']
        self.refuse("wish 4 names We always sleep, but nothing in the plan does", lambda plan: None, wishes=wishes)
        told = copy.deepcopy(GEAR)
        told["assumptions"].append('"We always sleep" stands there as "We never close"')
        self.assertEqual(len(read_plan(told, wishes).assumptions), 2)
        whole = copy.deepcopy(GEAR)
        whole["pages"][0]["shows"].append("It costs {{price}} dollars")  # a fact counts as what it stands for
        self.assertTrue(read_plan(whole, [*GEAR_WISHES[:3], 'The page says "costs 18.40 dollars"']))

    def test_something_impossible_stops_the_build(self):
        for cannot, reason in (([{"wish": 1, "why": "No videos."}], "A shop with 30 kettles.*No videos"), ([{"wish": 99, "why": "No videos."}], "No videos")):
            with self.assertRaisesRegex(CannotBuild, reason):
                self.build(Pretend(GEAR | {"cannot": cannot}, GEAR_WISHES), "\n".join(GEAR_WISHES))

    def test_ids_and_limits_that_a_wish_names_are_kept(self):
        plan = json.loads(json.dumps(GEAR).replace("ITEM-1", "KX-77"))
        plan["world"]["max_actions"] = 60
        self.refuse("looks like ITEM-1", lambda _: None, plan=plan)
        draft = read_plan(plan, ["The kettle has the ID KX-77, and 60 actions are allowed", *GEAR_WISHES[1:]])
        self.assertIn("KX-77", draft.products["www.kettleshop.org"])
        self.assertEqual(read_world(draft.files()).max_actions, 60)

    def test_item_names_are_replaced_everywhere(self):
        plan = copy.deepcopy(GEAR)
        plan["pages"][0]["shows"] = ["We never close", "Code\u00e9 ITEM-2"]
        plan["pages"][0]["records"] = "{{find members}}\nITEM-1 {{found.name}}\n{{/find}}"
        text = json.dumps(read_plan(plan, list(GEAR_WISHES)).files(), ensure_ascii=False)
        self.assertNotIn("ITEM", text)

    def test_signs_that_a_wish_may_have(self):
        wish = 'The reply is {"a": {"b": {{1}}}} \u200d and 30 kettles'
        world = read_world(read_plan(copy.deepcopy(GEAR), [wish, *GEAR_WISHES[1:]]).files())
        self.assertEqual(world.asked[0][0], 'The reply is {"a": {"b": { {1} } } }  and 30 kettles')

    def test_a_proof_cannot_change_the_words_of_a_wish(self):
        plan = copy.deepcopy(GEAR)
        plan["proofs"][0]["what"] = "Any shop"
        self.assertEqual(read_plan(plan, list(GEAR_WISHES)).world["asked"][0]["what"], GEAR_WISHES[0])


class Names(unittest.TestCase):
    world = {"sites": {"a.example": {"kind": "articles"}, "s.example": {"kind": "shop"}}}

    def test_no_address_leaves_the_folder_or_breaks_a_system(self):
        for good, file in (("", "index"), ("/", "index"), ("/a", "a"), ("/a/", "a"), ("/a/b-c_d.e", "a/b-c_d.e"), ("/2031/03", "2031/03"), ("/\u5317\u4eac", "\u5317\u4eac"), ("/console", "console")):
            name = file_of(f"https://a.example{good}", self.world)
            self.assertEqual(name, f"sites/a.example/{file}.md")
            self.assertEqual(file_of(url_of(name), self.world), name)
        for bad in ("/..", "/../x", "/a/../../x", "/./a", "//a", "/a//b", "/a\\b", "/C:/x", "/a:b", "/a b", "/a%2e", "/.git", "/_a", "/a.", "/a/.", "/con", "/CON.txt", "/x/nul", "/com1", "/lpt9.a", "/index", "/a/Index",
                    "/a.md", "/a.MD/b", "/a?b", "/a#b", "/a\x00", "/a\n", "/a\ud800", "/" + "a" * 160, "/" + "\u5317" * 70, "/e\u0301", "/\u1100\u1161", "/~", "/a*", "/a|b", '/a"', "/<a>"):
            with self.subTest(bad), self.assertRaises(ValueError):
                file_of(f"https://a.example{bad}", self.world)
        for bad in ("http://a.example/a", "a.example/a", "https://s.example/a", "https://b.example/a", "https://A.example/a", "https://a.example:80/a", "https://x@a.example/a", "", "https://"):
            with self.subTest(bad), self.assertRaises(ValueError):
                file_of(bad, self.world)


class Texts(Building):
    def test_forms_that_riftis_cannot_show(self):
        for good in ("One.\n\nTwo.", "## Head\nText", "- a\n- b", "See [x](/a_b_c) and [y](https://a.example/__z__).", "5 * 3 * 2 and a_b and 7 < 8 > 6", "Tom & Jerry; R&D", "A - B", "#1 is fine", "The speaker is TBD",
                     "{{find a}}\n\n- {{found.b}}\n\n{{/find}}", "[1] A note", "3 > 2",
                     "Prices:\n\n| Ticket | Price |\n|---|---|\n| Adult | {{fare}} |\n| [Child](/child) | |\n\nPay on board."):
            if not good.startswith("#1"):
                check_form(good)
        for bad in ("**a**", "a __b__", "`a`", "```\na\n```", "~~a~~", "# Title", "### Deep", "* a", "+ a", "|a|b|", "|a|b|\n|1|2|", "|a|b|\n|---|---|\n|1|", "|a|\n|---|\n|**1**|", "Prices:\n|a|\n|---|", "> said", "  > said", "a\n\n---\n\nb", "![a](/b)", "[a](b)", "[a](mailto:b)", "[a](/b c)", "<b>a</b>", "<br>", "a &amp; b",
                    "an *odd* word", "an _odd_ word", "one\ntwo", "- a\nb", "a\n- b", "- a\n  - b", "lorem ipsum", "Made by Riftis", "[your name]", "[Date]", "ITEM-3", "#a"):
            with self.subTest(bad), self.assertRaises(ValueError):
                check_form(bad)

    def test_small_things_are_put_right(self):
        for text, right in (("Buy:\n- a\n- b\nThen go.", "Buy:\n\n- a\n- b\n\nThen go."), ("- a\n  goes on\n- b", "- a goes on\n- b"), ("a  \r\n\r\nb\n", "a\n\nb"),
                            ("Buy:\n| a |\n|---|\n| b |\n- c\nEnd.", "Buy:\n\n| a |\n|---|\n| b |\n\n- c\n\nEnd."), ("- a\n\n- b", "- a\n\n- b"), ("", "")):
            self.assertEqual(tidy(text), right)
            check_form(tidy(text))
        self.assertEqual(read_body("```markdown\n# Tea\nIt is hot.\r\rVery.\n```", "Tea"), "It is hot.\n\nVery.")
        self.assertEqual(read_body("Buy:\n- a\n- b\nThen go.", "T"), "Buy:\n\n- a\n- b\n\nThen go.")
        self.assertEqual(read_body("Now:\n{{find a}}\n- {{found.b}}\n{{/find}}\nBye.", "T", "{{find a}}\n- {{found.b}}\n{{/find}}"), "Now:\n\n{{find a}}\n- {{found.b}}\n{{/find}}\n\nBye.")
        for bad in ("{{find a}}{{found.b}}{{/find}}", "Now", "{{find a}}\n- {{found.b}}\n{{/find}} {{find a}}{{/find}}"):
            with self.assertRaises(ValueError):
                read_body(bad, "T", "{{find a}}\n- {{found.b}}\n{{/find}}")

    def test_long_strange_texts_take_no_time(self):
        began = time.monotonic()
        for part in ("\n", " ", "a", "[", "[your ", "*a", "_a", "<a", "&a", "- a\n", "a\n- ", "|", "> ", "{{find a ", "[a](", "`", "x \n", "#", "-", "\n \n"):
            with contextlib.suppress(ValueError):
                read_body(part * (99_000 // len(part)), "T")
        self.assertLess(time.monotonic() - began, 8)
        with self.assertRaisesRegex(ValueError, "at most 100,000"):
            read_body("a" * 100_001, "T")

    def first_page(self, *bad):
        model = Pretend(page=bad)
        self.build(model)
        return [body["messages"][-1]["content"] for part, _, body in model.asked if part == "page" and len(body["messages"]) > 2]

    def test_a_page_that_misses_something_is_written_again(self):
        good = "The next meeting is on {{new_day}}."
        for bad, reason in (("It is soon.", "{{new_day}}"), ("On {{new_day}}.", "The next meeting is on {{new_day}}"), (f"**Hello** {good}", "as it is"), (f"{good} Ask at the shelf.", "not have all of the words 'shelf'"),
                            (f"{good} {{{{old_dog}}}}", "no fact called"), (f"{good} [x](/nowhere)", "does not have"), (f"Date: 2026-01-01\n\n{good}", "cannot begin with Date"), (f"{good} {{{{find reservations}}}}{{{{/find}}}}", "only with the part"),
                            (f"{good}\x07", "signs that cannot be shown"), (f"{good}\ud800", "signs that cannot be shown")):
            complaint, = self.first_page(bad)
            self.assertIn(reason, complaint)
        complaint, = self.first_page(None, "It was {{old_day}}.")
        self.assertIn("a link such as [text](/contact)", complaint)
        self.assertEqual(self.first_page(""), [])  # there is nothing to send back, so it is only asked again
        self.assertEqual(len([body for body in self.model.seen if body["messages"][0]["content"] == PAGE]), 5)

    def test_what_the_writer_of_a_group_is_told(self):
        model = Pretend(GEAR, GEAR_WISHES)
        files, _ = self.build(model, "\n".join(GEAR_WISHES))
        first, second = [user for part, user, _ in model.asked if part == "pages"]
        self.assertRegex(first, r"Now write 6 pages of this group\. Riftis asks for the other 2 later\.$")
        self.assertRegex(second, r"Now write 2 new pages of this group\.$")
        for text in (first, second):  # a finished page as it is, so that no other contradicts it
            self.assertIn("TEXTS THAT ARE FINISHED\nhttps://www.promiseshop.org/\n# Our promise\n\nWe are glad to help you.", text)
            self.assertIn("Each must have all of these words in its title or text, together or not: tea", text)
        products = [user for part, user, _ in model.asked if part == "products"]
        self.assertNotIn("TEXTS THAT ARE FINISHED", products[0])
        self.assertIn("SO DO NOT REPEAT THEM\nBrisk whistling kettle\nAlto whistling kettle\n\n", products[0])
        self.assertRegex(products[1], r"SO DO NOT REPEAT THEM\nFernhill kettle(.*\n)+Alto whistling kettle\n\n")
        with mock.patch.dict(drafting.BATCH, records=20):
            model = Pretend(GEAR, GEAR_WISHES)
            self.build(model, "\n".join(GEAR_WISHES))
            first, second, _ = [user for part, user, _ in model.asked if part == "records"]
        self.assertNotIn("SO DO NOT REPEAT THEM", first)
        self.assertRegex(second, r'SO DO NOT REPEAT THEM\n(\{"name": "Member .*\n){20}')
        split = copy.deepcopy(GEAR)  # another group knows what the first one wrote, but nothing of stand-ins
        split["more_products"] = [split["more_products"][0] | {"number": 4}, split["more_products"][0] | {"number": 24, "category": "Pots"}]
        split["more_pages"] = [split["more_pages"][0] | {"number": 3}, split["more_pages"][0] | {"number": 5, "folder": "https://www.promiseshop.org/tips"}]
        model = Pretend(split, GEAR_WISHES)
        self.build(model, "\n".join(GEAR_WISHES))
        for part, first, last in (("products", 4, ["Brisk whistling kettle", "Alto whistling kettle"]), ("pages", 3, ["Our promise"])):
            asked = [user for one, user, _ in model.asked if one == part]
            there = [re.search(r"SO DO NOT REPEAT THEM\n((?:.+\n)+)", user)[1].splitlines() for user in asked[:2]]
            self.assertEqual((there[0], len(there[1]), there[1][first:]), (last, first + len(last), last))
        draft = read_plan(copy.deepcopy(EXAMPLE), list(EXAMPLE_WISHES))
        self.assertNotIn("\nnone", drafting._about(draft))
        draft.world["facts"], draft.outlines = {}, {}
        self.assertRegex(drafting._about(draft), r"FACTS\nnone\n\nSITES\n(.*\n)+\nPAGES\nnone$")
        self.assertIn("Each must not have the word whistling in the title or text", products[0])
        self.assertEqual(drafting._word_rules("It", {"red tea": True, "tea pot": False}), ["It must have all of these words in the title or text: red tea",
                                                                                         "It must not have all of these words in the title or text, but some of them are fine: tea pot"])

    def test_the_address_of_a_page_from_its_title(self):
        for title, address in (("The miner's lamp & a ship\u2019s lantern", "the-miners-lamp-a-ships-lantern"), ("Aux", "aux-page"), ("'", "page"), ("\u00c9t\u00e9 2026!", "\u00e9t\u00e9-2026")):
            write = lambda body, title=title: {"pages": [{"title": title, "date": "2026-05-04", "author": "Jo Lind", "text": "This tea came by ship."}]}
            with self.subTest(title):
                self.assertIn(f"sites/www.promiseshop.org/notes/{address}.md", self.build(Pretend(GEAR, GEAR_WISHES, pages=[write]), "\n".join(GEAR_WISHES))[0])

    def test_items_that_cannot_be_used_are_replaced(self):
        def pages(*items):
            return {"pages": [{"title": "Good", "date": "", "author": "", "text": "On shelf 2."} | item for item in items]}
        for item, reason in (({"text": "On the table."}, "words 'shelf'"), ({"title": ""}, "is empty"), ({"title": "Contact"}, "there already"), ({"date": "2026-01-01"}, "if the group has them"), ({"author": "Jo"}, "if the group has them"),
                             ({"text": "See [shelf](/contact)."}, "a link"), ({"text": "shelf {{new_day}}"}, "double braces"), ({"text": "shelf\nand"}, "join these lines"), ({"text": "Date: 5 shelf"}, "cannot begin with Date"),
                             ({"text": "shelf \x07"}, "signs that cannot be shown"), ({"text": "shelf" * 30_000}, "at most 100,000")):
            model = Pretend(pages=[pages(item, {"title": "Good two"})])
            files, report = self.build(model)
            asked = [body["messages"][1]["content"] for part, _, body in model.asked if part == "pages"]
            self.assertIn(reason, asked[1])
            self.assertIn("Now write 5 new pages", asked[1])
            self.assertIn("Good two", asked[1])
            self.assertEqual((report["finished"], read_world(files).asked[1][1][:2]), (True, "6 "))
        model = Pretend(pages=[pages({}, {}), {"pages": "none"}, {"pages": []}, pages(*({"title": f"More {n}"} for n in range(99)))])
        self.told.clear()
        files, _ = self.build(model)
        self.assertEqual(model.count("pages"), 4)
        self.assertEqual(sorted(text.partition("\n")[0] for name, text in files.items() if "/books/" in name), ["# Good", *(f"# More {n}" for n in range(5))])
        self.assertIn("group 1 of 1: 6 of 6 pages", self.told)
        for item, reason in (({"title": "Coffee", "text": "This is no such drink."}, "must have the words 'tea'"), ({"date": "2026-01-04"}, "is from 2026-01-04"), ({"date": "2026-12-21"}, "is from 2026-12-21"), ({"date": ""}, "if the group has them"), ({"author": " "}, "if the group has them")):
            note = {"title": "Black tea", "date": "2026-12-20", "author": "Jo Lind", "text": "It came by ship."}
            model = Pretend(GEAR, GEAR_WISHES, pages=[{"pages": [note, note | {"title": "White tea", "date": "2026-01-05"}, note | {"title": "Red tea"} | item]}])
            self.assertTrue(self.build(model, "\n".join(GEAR_WISHES))[1]["finished"])
            again = [user for part, user, _ in model.asked if part == "pages"][1]
            self.assertIn(reason, again)
            self.assertIn("Now write 6 new pages", again)

    def test_products_and_records_that_cannot_be_used(self):
        for part, item, reason in (("products", {"price": "95.00"}, "price must be from"), ("products", {"price": "1,000"}, "a price looks like"), ("products", {"stock": -1}, "stock a number"), ("products", {"title": "A whistling kettle"}, "not have all of the words 'whistling'"),
                                   ("products", {"title": "Pan", "description": "Flat."}, "words 'kettle'"), ("products", {"title": "Alto Whistling Kettle"}, "there already"), ("products", {"description": ""}, "no description"), ("products", {"description": "**New** kettle"}, "as it is"),
                                   ("records", {"name": "ADA BROOK"}, None), ("records", {"name": "Ada Brook"}, "there already"), ("records", {"name": "Cy"}, "there already"), ("records", {"since": "2020"}, "same fields and types"), ("records", {"since": True}, "same fields and types"), ("records", {"age": 5}, "same fields and types"), ("records", {"name": "{{found}}"}, "double braces")):
            good = {"products": {"title": "Kind kettle", "price": "30.00", "stock": 3, "description": "Holds tea."}, "records": {"name": "Cy", "since": 2020}}[part]
            model = Pretend(GEAR, GEAR_WISHES, **{part: [{part: [good, good | {next(iter(good)): "Other kettle"} | item]}]})
            _, report = self.build(model, "\n".join(GEAR_WISHES))
            asked = [body["messages"][1]["content"] for name, _, body in model.asked if name == part]
            self.assertTrue(report["finished"])
            (self.assertIn if reason else self.assertNotIn)(reason or "could not be used", asked[1])

    def test_a_number_can_stand_for_a_number_with_a_point(self):
        plan = copy.deepcopy(GEAR)
        plan["world"]["memory"]["members"][0]["since"], plan["more_records"][0]["example"]["since"] = 2019.5, 2020.5
        self.assertTrue(self.build(Pretend(plan, GEAR_WISHES), "\n".join(GEAR_WISHES))[1]["finished"])


class Finishing(Building):
    def change(self, file="sites/www.wexcombelibrary.org/contact.md", old="We are glad to help you.", new="We are happy to help you.", why="Because."):
        return {"why": why, "right": True, "edits": [{"file": file, "old": old, "new": new}]}

    def finding(self, quote="We are glad to help you.", kind="fake", other=""):
        return {"findings": [{"quote": quote, "other_quote": other, "why": "Odd.", "kind": kind}]}

    def test_a_repair_is_checked_again_before_the_world_is_finished(self):
        model = Pretend(checking=[self.finding()], mending=[self.change()])
        files, report = self.build(model)
        self.assertTrue(report["finished"])
        self.assertIn("happy", files["sites/www.wexcombelibrary.org/contact.md"])
        self.assertEqual((model.count("checking"), model.count("judging"), len(report["repaired"]), report["repaired"][0]["edits"][0]["new"]), (2, 2, 1, "We are happy to help you."))
        self.assertLess(max(n for n, one in enumerate(model.asked) if one[0] == "mending"), min(n for n, one in enumerate(model.asked) if one[0] == "trial"))

    def test_a_world_that_is_always_changed_is_never_finished(self):
        changes = (self.change(old=f"We are {'very ' * n}glad", new=f"We are {'very ' * (n + 1)}glad") for n in itertools.count())
        model = Pretend(checking=itertools.repeat(self.finding()), mending=changes)
        files, report = self.build(model)
        self.assertEqual((report["finished"], len(report["repaired"]), model.count("trial")), (False, builder.ROUNDS, 0))
        self.assertIn("not checked again", report["left"][0]["why"])
        self.assertIn("NOT FINISHED", files["README.md"])

    def test_a_wrong_report_is_listed_and_not_judged_twice(self):
        model = Pretend(checking=[self.finding(), self.finding()], mending=[WRONG, self.change()], judging=[None, None])
        model.first["judging"] = iter([lambda body: self.judged(body, 1), None])
        model.first["mending"] = iter([self.change(old="We are glad to help you.\n", new="We are glad to help you. It is in Mill Street.\n"), WRONG])
        files, report = self.build(model)
        self.assertEqual((report["finished"], model.count("mending"), len(report["judged_wrong"])), (True, 2, 1))
        self.assertIn("It is right as it is.", files["README.md"])

    def judged(self, body, lost):
        answer = Pretend()._judging(body["messages"][1]["content"], body)
        answer["wishes"][lost - 1] |= {"kept": False, "quote": "", "why": "It is not there."}
        return answer

    def test_only_the_judge_can_say_that_a_wish_is_kept(self):
        never = Pretend(judging=((lambda body: self.judged(body, 2)) for _ in itertools.count()))
        files, report = self.build(never)
        self.assertEqual((report["finished"], never.count("judging"), never.count("trial")), (False, builder.ROUNDS, 0))
        self.assertEqual([one["kept"] for one in report["wishes"]], [True, False, True, True])
        self.assertIn("NOT KEPT: Readers can search 6 books. (It is not there.", files["README.md"])
        again = Pretend(judging=[lambda body: self.judged(body, 2)])
        self.assertTrue(self.build(again)[1]["finished"])
        missing = Pretend(judging=[lambda body: Pretend()._judging(body["messages"][1]["content"], body) | {"missing": ["A map", " "]}])
        self.build(missing)
        self.assertEqual((missing.count("mending"), missing.count("judging")), (1, 2))
        self.assertIn("A map", next(user for part, user, _ in missing.asked if part == "mending"))

    def test_a_wish_cannot_prove_itself(self):
        for quote, right in (("Readers can search 6 books", False), ("6 on www.wexcombelibrary.org with the words shelf", True), ("10 pages or products on www.wexcombelibrary.org", True), ("The next meeting is on Thursday 2 April", True),
                             ("\u201cIt stands ... on shelf\u201d", True), ("It stood on shelf", False), ("", False), ("a", False), ("2 records in meetings", True)):
            model = Pretend()
            model.proofs[2] = quote
            with self.subTest(quote):
                if right:
                    self.assertTrue(self.build(model)[1]["finished"])
                    continue
                files, report = self.build(model)
                self.assertEqual((report["finished"], report["left"][0]["problem"]), (False, "The world was not checked to the end"))
                self.assertIn("wish 2", report["left"][0]["why"])

    def test_the_judge_sees_what_matters(self):
        """All products and records of the plan, and of the others only some. A judge that did not see the sold-out product said that it was not there."""
        for most in (builder.MAX_MATERIAL, 8000):
            model = Pretend(GEAR, GEAR_WISHES)
            with mock.patch.object(builder, "MAX_MATERIAL", most):
                files, _ = self.build(model, "\n".join(GEAR_WISHES))
            shown = next(user for part, user, _ in model.asked if part == "judging")
            first, second = (next(line for line in files["sites/www.kettleshop.org/products.csv"].splitlines() if name in line).partition(",")[0] for name in ("Brisk", "Alto"))
            for line in (f"{first} | Brisk whistling kettle | Kettles | $18.40 | 9 | Whistles. Loudly.", f"{second} | Alto whistling kettle | Kettles | $21.00 | 4 | Whistles low.", '{"name": "Ada Brook", "since": 2019}'):
                self.assertEqual(shown.split("\n").count(line), 1, (most, line))
            if most > 8000:
                self.assertEqual((shown.count("| Fernhill kettle"), shown.count('{"name": "Member ')), (20, 20))
                self.assertIn("\nand 8 more that have nothing to do with the task", shown)
                self.assertIn("\nand 24 more that have nothing to do with the task", shown)
                self.assertLess(shown.index("TOOL find_member"), shown.index(f"PAGE https://www.promiseshop.org/notes/"))  # what matters comes first
        plan = copy.deepcopy(GEAR) | {"more_pages": [], "more_products": [], "more_records": []}  # all of this was planned one by one, so all of it matters
        plan["products"] += [plan["products"][1] | {"id": f"ITEM-{number}", "title": f"Kettle {number}", "description": "Holds tea."} for number in range(3, 28)]
        plan["proofs"][0]["number"], plan["proofs"][2]["number"] = 27, 1
        plan["world"]["sites"]["www.promiseshop.org"].pop("menu")
        wishes = ("A shop with 27 kettles called Kettle Corner", GEAR_WISHES[1], "A club with 1 member", GEAR_WISHES[3])
        model = Pretend(plan, wishes)
        self.build(model, "\n".join(wishes))
        shown = next(user for part, user, _ in model.asked if part == "judging")
        self.assertEqual((shown.count(" | Kettles | $"), "nothing to do with the task" in shown), (27, False))

    def test_a_wish_that_nothing_can_count(self):
        """The judge hears where the plan put it, but these words prove nothing. The proofreader hears of it too, or it could take it for a mistake."""
        plan = copy.deepcopy(EXAMPLE) | {"proofs": [{"wish": 1, "judge": "On the front\npage {{x}}"}, *EXAMPLE["proofs"][1:]]}
        model = Pretend(plan)
        files, report = self.build(model)
        self.assertTrue(report["finished"])
        self.assertEqual(len(json.loads(files["world.json"])["asked"]), 3)
        shown = {part: user for part, user, _ in model.asked}
        wishes = [one["wish"] for one in report["wishes"]]
        self.assertIn(f"\n1. {wishes[0]} (The plan says about it: On the front page {{{{x}}}})\n2. {wishes[1]}\n", shown["judging"])
        self.assertIn("SEE\n" + "".join(f"- {wish}\n" for wish in wishes), shown["checking"])
        model = Pretend(plan)
        model.proofs[1] = "On the front page"
        self.assertIn("wish 1", self.build(model)[1]["left"][0]["why"])

    def test_every_wish_is_judged_once(self):
        def change(act):
            return lambda body: act(Pretend()._judging(body["messages"][1]["content"], body)["wishes"])
        for act in (lambda wishes: wishes[1:], lambda wishes: wishes + wishes[:1], lambda wishes: [wishes[0] | {"wish": 9}, *wishes[1:]]):
            model = Pretend(judging=[change(lambda wishes, act=act: {"wishes": act(wishes), "missing": []})])
            self.assertTrue(self.build(model)[1]["finished"])
            self.assertEqual(model.count("judging"), 2)
            self.assertIn("each of the wishes 1 to 4 once", model.asked[[part for part, _, _ in model.asked].index("judging") + 1][2]["messages"][-1]["content"])

    def test_the_exact_rules_are_used_too(self):
        model = Pretend(page=[None, None, "We open again on 31 April."], mending=[self.change(old="31 April", new="30 April")])
        files, report = self.build(model)
        self.assertEqual((report["finished"], report["repaired"][0]["quotes"]), (True, ["31 April"]))
        self.assertIn("there is no such day", report["repaired"][0]["problem"])
        self.assertIn("30 April", files["sites/www.wexcombelibrary.org/contact.md"])

    def test_nobody_can_repair_it(self):
        model = Pretend(checking=[self.finding()], mending=itertools.repeat(self.change(old="Not there")))
        files, report = self.build(model)
        self.assertEqual((report["finished"], report["judged_wrong"], report["repaired"]), (False, [], []))
        self.assertRegex(report["left"][0]["why"], "Nobody could correct this.*0 times and not once")

    def test_a_task_that_nobody_can_do(self):
        lazy = Pretend(trial=itertools.repeat(turn(text="I give up.", thought="This is a fictional website.")))
        files, report = self.build(lazy)
        self.assertEqual((report["finished"], report["trial"]["attempts"], lazy.count("mending"), lazy.count("judging")), (False, builder.TRIALS, builder.TRIALS, 1))
        self.assertEqual(report["trial"]["doubts"], ["This is a fictional website"])
        self.assertIn("Nobody has shown that the task can be done", report["left"][0]["why"])
        self.assertIn("Did not use a tool as it had to", report["left"][0]["problem"])
        second = Pretend(trial=[turn(text="I give up.")])
        self.assertEqual(self.build(second)[1]["trial"]["attempts"], 2)

    def test_a_trial_that_shows_a_mistake_of_the_world(self):
        model = Pretend(trial=[turn(text="I give up.")], mending=[self.change()])
        files, report = self.build(model)
        self.assertEqual((report["finished"], model.count("judging"), len(report["repaired"]), report["trial"]["attempts"]), (True, 2, 1, 1))
        shown = next(user for part, user, _ in model.asked if part == "mending")
        self.assertIn("It is wrong if the agent made a mistake", shown)
        for part, user, _ in model.asked:
            if part == "trial":  # it gets what an agent gets, and no more
                self.assertEqual(user, WebSession(read_world(files)).task)
        with mock.patch.object(builder, "ROUNDS", 1):
            files, report = self.build(Pretend(trial=[turn(text="I give up.")], mending=[self.change()]))
        self.assertEqual((report["finished"], "not checked again" in report["left"][0]["why"]), (False, True))

    def test_strange_calls_in_a_trial(self):
        odd = [turn(call("open_url")), turn(call("open_url", url=5)), turn(call("open_url", url="https://none.example/")), turn(call("send_form", url=LIBRARY, method="POST", fields=[1])), turn(call("submit_answer", answer="x")),
               turn({"id": None, "type": "function", "function": {"name": "reserve_seat", "arguments": "[1]"}}), turn({"id": "a", "type": "function", "function": {"name": "reserve_seat", "arguments": "{"}}),
               turn({"id": "a", "type": "function", "function": {"name": "reserve_seat", "arguments": {"date": "x", "name": "y", "seats": 1}}}), turn(call("open_url", url="https://[")), turn(call("__class__", x=1)),
               turn(*[call("open_url", url=LIBRARY)] * 5)]
        with mock.patch.dict(Pretend.trials, town_library=[*odd, *Pretend.trials["town_library"]]):
            _, report = self.build(Pretend())
        self.assertTrue(report["finished"])
        endless = Pretend(trial=itertools.repeat(turn(call("open_url"))))
        self.assertFalse(self.build(endless)[1]["finished"])

    def test_edits_that_are_refused(self):
        files = self.build(Pretend())[0] | {"README.md": ""}  # as it is until the end
        world = json.loads(files["world.json"])
        contact, new = "sites/www.wexcombelibrary.org/contact.md", "# Fog\nDate: 2026-03-02\n\nIt is foggy."
        for name, old, words, reason in (
                (contact, "Not there", "x", "0 times"), (contact, "e", "x", "times and not once"), (contact, "glad", "glad", "change nothing"), ("sites/x.md", "a", "b", "no file"), ("README.md", "", new, "there already"),
                ("README.md", "a", "b", "0 times"), (contact.upper(), "", new, "there already"), ("sites/www.wexcombelibrary.org/../../../a.md", "", new, "each part"), ("../a.md", "", new, "a new file is a page"), ("sites/a.txt", "", new, "a new file is a page"),
                ("C:/a.md", "", new, "a new file is a page"), ("sites/www.google.com/a.md", "", new, "no page of a site"), ("sites/www.wexcombelibrary.org/x/index.md", "", new, "a new file is a page"), ("sites/www.wexcombelibrary.org/a.md", "", "No title", "must be a title"),
                (contact, "glad", "**glad**", "as it is"), (contact, "glad", "glad\nand", "join these lines"), (contact, "glad", "glad\x07", "cannot be shown"), (contact, "# Contact", "# `Contact`", "as it is"), (contact, "glad", "glad [x](/none)", "does not have"),
                ("world.json", '"number": 6', '"number": 5', "6 on|must stay"), ("world.json", "Readers can search 6 books", "Readers can search", "must stay"), ("world.json", '"id": "town_library"', '"id": 5', "id must be text"), ("world.json", files["world.json"], "[]", "world.json"),
                ("world.json", '"facts": {', '"facts": {{', "Expecting")):
            with self.subTest(name=name, words=words), self.assertRaisesRegex(ValueError, reason):
                edited(files, [{"file": name, "old": old, "new": words}])
        shop, table = self.build(Pretend(GEAR, GEAR_WISHES), "\n".join(GEAR_WISHES))[0], "sites/www.kettleshop.org/products.csv"
        for old, words, reason in (("Whistles low.", '"Whistles\nlow."', "one line for each product"), ("Whistles low.", '"Whistles low.\n"', "one line for each product"), ("Whistles low.", "Whistles\u2028low.", "join these lines"), ("Whistles low.", '"Whistles low.', "end of data"), ("Whistles low.", "**Whistles** low.", "as it is"), ("Whistles low.", "Whistles, low.", "7 values"), ("Alto whistling", "`Alto` whistling", "as it is"),
                                   ("21.00", "cheap", "a price looks like"), ("Alto whistling kettle,Kettles,21.00,4,Whistles low.", "Alto quiet kettle,Kettles,21.00,4,Silent.", "1 on www.kettleshop.org")):
            with self.subTest(words), self.assertRaisesRegex(ValueError, reason):
                edited(shop, [{"file": table, "old": old, "new": words}])
        self.assertIn("22.00", edited(shop, [{"file": table, "old": "21.00", "new": "22.00"}])[table])
        for old, words in (("Whistles low.\n", "Whistles low.\n\n\n"), ("Whistles low.", '"Whistles ""low"", for {{price}}."')):  # what is accepted can be shown again
            made = edited(shop, [{"file": table, "old": old, "new": words}])
            with mock.patch.object(builder, "MAX_MATERIAL", 6000):
                for quote in ("Alto whistling kettle, Kettles, 21.00", 'Whistles "low", for 18.40.') if "price" in words else ("Whistles low.",):
                    shown = builder._relevant(made, builder.Problem("Odd.", [quote], "fake"), set())
                    self.assertIn("Alto whistling kettle", shown)
                    self.assertNotIn("Fernhill", shown)
        good = edited(files, [{"file": "sites/www.wexcombelibrary.org/news/fog.md", "old": "", "new": new.replace("\n", "\r\n")}, {"file": contact, "old": "glad", "new": "happy"}])
        self.assertEqual(good.keys() - files.keys(), {"sites/www.wexcombelibrary.org/news/fog.md"})
        self.assertEqual(json.loads(files["world.json"]), world)

    def test_a_big_world_is_shown_in_parts(self):
        files, _ = self.build(Pretend(GEAR, GEAR_WISHES), "\n".join(GEAR_WISHES))
        notes = [name for name in files if "/notes/" in name]
        product = next(line.split(",")[1] for line in files["sites/www.kettleshop.org/products.csv"].splitlines() if "no. 9" in line)
        with mock.patch.object(builder, "MAX_MATERIAL", 6000):
            text = builder._relevant(files, builder.Problem("Odd.", ["This tea came by ship", product], "fake"), set(notes[1:]))
            self.assertLess(len(text), 7_500)
            for part in ("FILE world.json", "FILE sites/www.promiseshop.org/index.md", "# Green tea", product):
                self.assertIn(part, text)
            table = [line.partition(",")[0] for line in files["sites/www.kettleshop.org/products.csv"].splitlines() if "Fernhill" in line]
            for kind in ("wish", "trial"):  # without a quote, the products of the plan come first
                shown = builder._relevant(files, builder.Problem("The cheapest is not sold out.", [], kind), {*notes, *(("www.kettleshop.org", key) for key in table)})
                self.assertRegex(shown, r"only some lines\nid,title.*\n.*whistling.*\n.*whistling.*\n.*Fernhill")
            alone = builder._relevant(files, builder.Problem(f"It opened {url_of(notes[3])} first.", [], "trial"), set(notes))
            self.assertIn(f"FILE {notes[3]}\n", alone)
            self.assertNotIn(f"FILE {notes[4]}\n", alone)
            self.assertIn(notes[4], alone)
            self.assertTrue(self.build(Pretend(GEAR, GEAR_WISHES), "\n".join(GEAR_WISHES))[1]["finished"])
        self.assertEqual(builder._fit_in(["a" * 900] * 10, 1000), ["a" * 200 + " [...]"] * 5 + ["and 5 more like these"])
        self.assertEqual(builder._fit_in([], 1000), [])

    def test_old_pages_are_left_out_of_a_long_trial(self):
        messages = [{"role": "user", "content": "x" * 99_999}, *({"role": "tool", "content": str(n) * 25_000} for n in range(4)), {"role": "assistant", "content": "y"}]
        short = _without_old_pages(messages)
        self.assertEqual([message["content"][:8] for message in short], ["xxxxxxxx", "You have", "You have", "22222222", "33333333", "y"])
        self.assertEqual(messages[1]["content"][0], "0")


class Browser(Building):
    def test_a_page_as_text(self):
        files, _ = self.build(Pretend(GEAR, GEAR_WISHES), "\n".join(GEAR_WISHES))
        world = read_world(files)
        session, key = WebSession(world), next(iter(world.rules[0][1][1]))
        page = _browse(session, f"{SHOP}/product/{key}", "GET", None)
        for part in (f"{SHOP}/product/{key} (status 200)\n", "Brisk whistling kettle\n$18.40\n", f"(form: POST {SHOP}/cart/add\nfield id = {key}\nQuantity\nfield quantity = 1\n", f"[Cart]({SHOP}/cart)", f"(form: GET {SHOP}/search\nfield q =\n"):
            self.assertIn(part, page)
        self.assertNotRegex(page, "<|&quot;")
        cart = _browse(session, f"{SHOP}/cart/add", "POST", {"id": key, "quantity": 2})
        self.assertIn(f"{SHOP}/cart (status 200)", cart)
        self.assertIn("Total: $36.80", cart)
        self.assertIn("Results for alto", _browse(session, f"{SHOP}/search", "GET", {"q": "alto"}))
        self.assertIn("page 2 of 2", _browse(session, f"{SHOP}/search?page=2", "GET", {"q": ""}))
        for url in (SHOP, f"{SHOP}/search?q=https://alto"):  # a browser does not need the first https://
            self.assertEqual(_browse(session, url.removeprefix("https://"), "GET", None), _browse(session, url, "GET", None))
        self.assertIn("(status 421)", _browse(session, "http://none.example", "GET", None))


class Saving(Building):
    def files(self):
        return self.build(Pretend())[0]

    def test_nothing_stays_behind_if_it_fails(self):
        files, folder = self.files(), self.folder()
        with self.assertRaises(ValueError):
            save({name: text for name, text in files.items() if name != "world.json"}, folder / "a")
        with mock.patch.object(builder, "load_world", side_effect=OSError("disk")), self.assertRaisesRegex(OSError, "disk"):
            save(files, folder / "a")
        with mock.patch.object(builder, "read_world", lambda files: mock.Mock(digest="x")):
            for name in ("../out.md", "sites/../../out.md", str(folder / "out.md")):
                with self.subTest(name), self.assertRaisesRegex(ValueError, "outside"):
                    save({name: "x"}, folder / "a")
            with self.assertRaisesRegex(ValueError, "not what was written"):
                save(files, folder / "a")
        self.assertEqual(list(folder.iterdir()), [])
        (folder / "mine").mkdir()
        (folder / "mine" / "notes.txt").write_text("keep", "utf-8")
        with self.assertRaises(FileExistsError):
            save(files, folder / "mine")
        self.assertEqual((folder / "mine" / "notes.txt").read_text("utf-8"), "keep")

    def test_a_model_that_says_too_much_does_not_stop_the_world_from_being_written(self):
        files, report = self.build(Pretend())
        much = [{"problem": "\U0001f600" * 5000, "quotes": ["x\ud800\r\n# y"], "why": "z"}] * 2000
        text = builder._readme(REQUEST, report | {"left": much, "judged_wrong": much, "assumptions": ["\U0001f600" * 5000] * 2000})
        self.assertEqual(load_world(self.write(files | {"README.md": text})).sites.keys(), read_world(files).sites.keys())
        self.assertNotIn("\n# y", text)

    def write(self, files):
        folder = self.folder() / "w"
        save(files, folder)
        return folder

    def test_what_the_loader_accepts_is_the_same_after_writing(self):
        files = self.files()
        contact = "sites/www.wexcombelibrary.org/contact.md"
        for text in ("a\rb", "\ufeff# A\n\nb", "\ufeff" + files[contact]):
            with self.assertRaisesRegex(ValueError, "cannot be shown"):
                read_world(files | {contact: text})
        for number, text in enumerate(("# A\n\nb\u2028c\u0085"[:-1], "# \u5317\n\n\u5317 \U0001f600 \u200d", "# A\n\n b \n\n\n")):
            self.assertEqual(save(files | {contact: text}, self.folder() / str(number)).digest, read_world(files | {contact: text}).digest)


class Hostile(Building):
    """Anything can come from a model. It is used or refused with a reason, and what is used can be written and read again."""
    junk = ["", " ", "\x00", "\x1b[2J", "\ud800", "\ufeff", "\r", "\n", "\u202e", "{{", "}}", "{{price}}", "{{find members}}", "ITEM-1", "ITEM-99", "../../x", "C:\\x", "/", "con", "x" * 5000, "<script>", "[a](/b)", "# A", "Date: x", '"', ",", "'", "\\",
            "https://www.promiseshop.org/../../x", "https://www.promiseshop.org/a", "www.promiseshop.org", "2026-01-01", "9" * 5000, None, True, 0, -1, 10 ** 30, 1.5, [], {}, [[]], [{}], {"a": 1}, ["x"], {"{{x}}": "{{y}}"}]

    def spoil(self, value, random):
        """The same value with something else in one place."""
        way = []
        place = value
        while isinstance(place, (dict, list)) and place and (not way or random.random() < 0.8):
            way.append((place, random.choice([*place] if isinstance(place, dict) else range(len(place)))))
            place = way[-1][0][way[-1][1]]
        holder, key = way[-1]
        what = random.randrange(5)
        if what == 0 and isinstance(holder, dict):
            holder[random.choice([name for name in self.junk if isinstance(name, str)])] = holder.pop(key)
        elif what == 1:
            del holder[key]
        elif what == 2 and isinstance(place, str):
            holder[key] = place + str(random.choice(self.junk))
        else:
            holder[key] = copy.deepcopy(random.choice(self.junk))

    def test_random_plans(self):
        random, used, folder = Random(int(os.environ.get("RIFTIS_RANDOM_START", 1))), 0, self.folder()
        for number in range(int(os.environ.get("RIFTIS_RANDOM_PLANS", 400))):
            plan = copy.deepcopy(random.choice([GEAR, EXAMPLE]))
            wishes = list(GEAR_WISHES if plan["world"]["id"] == "kettles" else EXAMPLE_WISHES)
            for _ in range(random.choice([1, 1, 1, 2, 5])):
                self.spoil(plan, random)
            with self.subTest(number):
                try:
                    if number % 2:  # as a correction of a good plan
                        plan = json.loads(drafting._corrected(json.dumps(GEAR if wishes[0] == GEAR_WISHES[0] else EXAMPLE), json.dumps(dict(random.sample([*plan.items()], random.randrange(len(plan) + 1))))))
                    files = read_plan(plan, wishes).files()
                except (CannotBuild, ValueError):
                    continue
                except (AttributeError, LookupError, TypeError) as error:
                    self.fail(f"{error!r} is no reason that a model could understand")
                self.assertEqual(save(files, folder / str(number)).digest, read_world(files).digest)
                used += 1
        self.assertGreater(used, number // 20)
        self.assertEqual({path.name for path in folder.parent.iterdir() if path.name in ("x", "x.md", "a.md")}, set())

    def test_random_edits(self):
        random, used = Random(int(os.environ.get("RIFTIS_RANDOM_START", 1))), 0
        files = self.build(Pretend(GEAR, GEAR_WISHES), "\n".join(GEAR_WISHES))[0] | {"README.md": ""}
        texts = [text for text in self.junk if isinstance(text, str)]
        for number in range(int(os.environ.get("RIFTIS_RANDOM_PLANS", 400))):
            name = random.choice([*files, *files, "sites/www.promiseshop.org/new.md", "sites/none.example/products.csv", *texts])
            text = files.get(name, "")
            start = random.randrange(len(text) + 1)
            old = text[start:start + random.randrange(1, 60)] if random.random() < 0.9 else random.choice(texts)
            with self.subTest(number, name=name, old=old):
                try:
                    new = edited(files, [{"file": name, "old": old, "new": random.choice([old[1:], old[::-1], f"# New\n\n{random.choice(texts)}", random.choice(texts)])}])
                except ValueError:
                    continue
                world = read_world(new)
                self.assertEqual(len(world.asked), 4)
                with mock.patch.object(builder, "MAX_MATERIAL", 6000):
                    builder._relevant(new, builder.Problem("x", ["kettle"], "fake"), set())
                used += 1
        self.assertGreater(used, 5)


class CommandLine(Building):
    def run_command(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(sys, "argv", ["riftis", "build", *map(str, arguments)]), mock.patch.dict("os.environ", RIFTIS_MODEL_KEY=KEY), mock.patch.object(command, "RUNS", self.runs),
              mock.patch.object(questions, "WAITS", ()), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught):
            command.main()
        return caught.exception.code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def setUp(self):
        super().setUp()
        self.place = self.folder()
        self.runs, self.request = self.place / "runs", self.place / "request.txt"
        self.request.write_text(REQUEST, "utf-8")

    def test_a_finished_world(self):
        with Cloud(Pretend()) as cloud:
            use = self.request, self.place / "library", "--model", "test-model", "--model-url", cloud.url
            code, report, said = self.run_command(*use, "--parallel", 3)
            self.assertEqual((code, report["finished"], report["folder"], report["left"]), (0, True, str(self.place / "library"), []), said)
            world = load_world(self.place / "library")
            self.assertEqual((report["digest"], report["model"]["name"], report["model"]["calls"] > 8), (world.digest, "test-model", True))
            self.assertIn("4 of 4", said)
            self.assertNotIn(KEY, said + json.dumps(report) + "".join(path.read_text("utf-8") for path in self.runs.iterdir()))
            kept, = self.runs.iterdir()
            self.assertIn(world.digest[:8], kept.name)
            before = (self.place / "library" / "world.json").read_bytes()
            code, report, said = self.run_command(*use)
            self.assertEqual((code, report, "there already" in said), (2, None, True))
            self.assertEqual((self.place / "library" / "world.json").read_bytes(), before)

    def test_an_unfinished_world_gets_another_name(self):
        with Cloud(Pretend(trial=itertools.repeat(turn(text="No.")))) as cloud:
            use = self.request, f"{self.place / 'library'}/", "--model", "test-model", "--model-url", cloud.url
            code, report, _ = self.run_command(*use)
            self.assertEqual((code, report["finished"], report["folder"]), (1, False, str(self.place / "library-unfinished")))
            self.assertFalse((self.place / "library").exists())
            self.assertTrue(load_world(self.place / "library-unfinished"))
            self.assertEqual(self.run_command(*use)[0], 2)

    def test_a_stopped_build_goes_on_with_the_day_on_which_it_began(self):
        model, broken = Pretend(reading=[says("What?")]), iter([False] * 5 + [True] + [False] * 999)
        with Cloud(lambda handler, body: (500, {}, {}) if next(broken) else model(handler, body)) as cloud:
            use = self.request, self.place / "library", "--model", "test-model", "--model-url", cloud.url
            code, report, said = self.run_command(*use)
            self.assertEqual((code, report, "No world was written" in said, (self.place / "library").exists()), (2, None, True, False))
            self.assertIn("reading the request: asking again, because this answer cannot be used: ", said)
            file, = self.runs.iterdir()
            file.write_text(re.sub(r"\d{4}-\d\d-\d\d 10:00", "2020-02-02 10:00", file.read_text("utf-8"), count=1), "utf-8")
            with file.open("ab") as end:  # what a power cut can leave
                end.write(b'["\xff\x00')
            code, report, said = self.run_command(*use)
            self.assertEqual((code, "Going on" in said), (0, True))
            self.assertIn("it begins at 2020-02-02 10:00", [user for part, user, _ in model.asked if part == "planning"][-1])

    def test_something_impossible_and_wrong_use(self):
        with Cloud(Pretend(EXAMPLE | {"cannot": [{"wish": 1, "why": "No \x1b[2J\u202e films."}]})) as cloud:
            use = "--model", "test-model", "--model-url", cloud.url
            code, report, said = self.run_command(self.request, self.place / "library", *use)
            self.assertEqual((code, report, "cannot keep these wishes" in said, "\x1b" in said, "\u202e" in said), (2, None, True, False, False))
            seen = len(cloud.seen)
            for options in ((self.request, self.place / "x"), (self.request, self.place / "x", "--model", "a"), (self.place / "none.txt", self.place / "x", *use), (self.request, self.place / "x", *use, "--parallel", 0),
                            (self.request, self.place / "x", *use, "--parallel", 33), (self.request, self.place / "x", *use, "--model-tokens", 0), (self.request, self.place / "x", "--model", "a", "--model-url", "http://example.com/v1"), (self.request, self.place, *use)):
                self.assertEqual(self.run_command(*options)[:2], (2, None), options)
            self.request.write_bytes(b"\xff\xfe")
            self.assertEqual(self.run_command(self.request, self.place / "x", *use)[0], 2)
            self.assertEqual(len(cloud.seen), seen)
        self.assertFalse((self.place / "x").exists())


class Asking(Building):
    def test_the_next_step_of_a_model_with_tools(self):
        odd = [None, 5, {}, {"function": 5}, {"function": {"name": 5}}, {"function": {"name": "a"}}, {"id": "x", "function": {"name": "b", "arguments": {"c": 1}}, "index": 0}]
        file = self.folder() / "a.jsonl"
        asked = self.questions({"choices": [{"message": {"content": None, "tool_calls": odd, "reasoning": "Hm."}}]}, file)
        expected = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_6", "type": "function", "function": {"name": "a", "arguments": "{}"}}, {"id": "x", "type": "function", "function": {"name": "b", "arguments": '{"c": 1}'}}]}
        for _ in range(2):
            self.assertEqual(asked.step("a", [{"role": "user", "content": "x"}], []), (expected, "Hm."))
        self.assertEqual(Questions(asked.model, file).step("a", [{"role": "user", "content": "x"}], []), (expected, "Hm."))
        self.assertEqual(len(self.model.seen), 1)
        asked.stopped = True
        with self.assertRaisesRegex(NoAnswer, "was stopped"):
            asked.step("b", [], [])

    def test_every_refused_answer_is_explained(self):
        told, answers = [], iter(["a", "", "b\x1b[2J\u202e\n\u5317", *"xyz"])
        def read(text):
            raise ValueError(f"not {text}")
        asked = Questions(self.model_that(lambda handler, body: says(next(answers))), None, self.waits.append, told.append)
        with self.assertRaisesRegex(Unusable, "part: the answer of the model cannot be used: not x$"):
            asked.ask("part", [{"role": "user", "content": "x"}], read, tries=4)
        start = "part: asking again, because this answer cannot be used: "
        self.assertEqual(told, [f"{start}not a", f"{start}it is empty", f"{start}not b [2J  \u5317"])

    def test_earlier_mistakes_are_not_forgotten(self):
        answers = iter(["a", "b", "a", "c" * 9000, "good"])
        def read(text):
            if text != "good":
                raise ValueError(f"not {text}")
            return text
        model, file = self.model_that(lambda handler, body: says(next(answers))), self.folder() / "a.jsonl"
        self.assertEqual(Questions(model, file).ask("part", [{"role": "user", "content": "x"}], read, tries=5), "good")
        kept = [json.loads(line) for line in file.read_text("utf-8").splitlines()]  # a person can read what was refused, and why
        self.assertEqual([message for key, message in kept if key == "refused: part"][:3], [{"content": text, "why": f"not {text}"} for text in "aba"])
        self.assertEqual((len(kept), kept[-1][1]), (5, {"content": "good"}))
        heard = [body["messages"][-1]["content"] for body in model.seen[1:]]
        self.assertEqual([len(body["messages"]) for body in model.seen], [1, 3, 3, 3, 3])
        self.assertNotIn("Answers before it", heard[0])
        self.assertTrue(all("cannot be used: not" in text for text in heard))
        self.assertTrue(heard[1].endswith("do not make them again:\n- not a"), heard[1])
        self.assertTrue(heard[2].endswith("do not make them again:\n- not b"), heard[2])
        self.assertTrue(heard[3].endswith("do not make them again:\n- not a\n- not b"), heard[3][-200:])
        self.assertLess(len(heard[3]), 4300)

    def test_a_change_that_solved_nothing(self):
        answers = iter(["a", "a", "b", "good"])
        model = self.model_that(lambda handler, body: says(next(answers)))
        Questions(model).ask("part", [{"role": "user", "content": "x"}], {"good": 1}.__getitem__, tries=4)
        self.assertEqual(["the last change did not solve it" in body["messages"][-1]["content"] for body in model.seen], [False, False, True, False])

    def model_that(self, answer):
        self.questions(answer)
        return self.model

    def test_a_kept_answer_that_no_longer_fits_is_asked_for_again(self):
        file = self.folder() / "a.jsonl"
        asked = self.questions(says("new"), file)
        self.assertEqual(asked.ask("a", [{"role": "user", "content": "x"}], str), "new")
        file.write_text(file.read_text("utf-8").replace("new", "old") + "[1]\n5\nnull\n{}\n", "utf-8")
        again = Questions(asked.model, file)
        self.assertEqual(again.ask("a", [{"role": "user", "content": "x"}], str), "old")
        self.assertEqual(again.ask("a", [{"role": "user", "content": "x"}], {"new": 7}.__getitem__), 7)
        self.assertEqual(len(self.model.seen), 2)

    def test_a_line_that_was_cut_off_costs_only_itself(self):
        file, answers = self.folder() / "a.jsonl", itertools.count()
        model = self.model_that(lambda handler, body: says(str(next(answers))))
        def ask(part):
            return Questions(model, file).ask(part, [{"role": "user", "content": "x"}], int)
        self.assertEqual([ask("a"), ask("b")], [0, 1])
        for end in (b"", b"\xff\x00"):  # killed, or no power
            file.write_bytes(file.read_bytes()[:-9] + end)
            again = [ask("a"), ask("b")]
            self.assertEqual(again, [0, next(answers) - 1])
            self.assertEqual([ask("a"), ask("b")], again)


if __name__ == "__main__":
    unittest.main()
