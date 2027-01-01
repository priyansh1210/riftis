"""From a developer's own words to the draft of a world: first the wishes, then a plan, then every text.

A language model has the ideas and writes the texts. Whatever can be proven, Riftis proves itself after every step: the plan is
first built with stand-ins for all texts, and each text replaces its stand-in only if the world still holds with it.
"""
import base64
import concurrent.futures
import copy
import csv
import functools
import hashlib
import io
import itertools
import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import time

from .own_tools import TAKEN
from .plan_format import FORMAT
from .proofread import SAMPLE, _flat
from .questions import fit, form, list_of, read_json
from .sites import COLUMNS, LINK, ON_PAGE, ROW, Index, _plain, cents, read_time, table
from .web import CONTROL, OPTIONS, PARTS, check_host, read_world

MAX_REQUEST, MAX_WISHES, MAX_WISH = 20_000, 200, 400  # characters, wishes, and characters of one
MAX_ITEMS = 10_000  # products, pages and records that a model writes for one world
MAX_SEEN = 24_000  # characters of other pages that the writer of a page sees
MAX_LENGTH = 100_000  # characters of one text
MAX_NAME, MAX_HOST, MAX_SHORT = 160, 100, 60  # characters of a file name inside the world, because Windows allows 260 with the folder
BATCH = {"products": 25, "pages": 6, "records": 40}  # so many at once
TRIES = 5  # answers to one question
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=\S)|(?<=[\u3002\uff01\uff1f])")
POINT = re.compile(r"(\d{1,3})[.)]\s+")  # the number of a point in a list
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
QUOTED = re.compile(r'"([^"\n]+)"|\u201c([^\u201c\u201d\n]+)\u201d')
WORD = re.compile(r"[^\W\d_][\w-]+")
NAME = re.compile(rf"(?<=[\w,;:] ){WORD.pattern}")  # inside a sentence, where a capital letter means something
ONES = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
WORTH = {word: number for number, word in enumerate(ONES, 1)} | {word: 10 * number for number, word in enumerate(TENS, 2)}
_SMALL = rf"(?:(?:{'|'.join(TENS)})(?: (?:{'|'.join(ONES[:9])}))?|{'|'.join(ONES)})\b(?!-(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth)\b)"
_HUNDREDS = rf"(?:(?:a|{_SMALL}) hundred\b(?:(?: and)? {_SMALL}(?! hundred\b))?|{_SMALL})"
# A number in English words, such as "two hundred and five". Between two words there can be a hyphen or the end of a line.
IN_WORDS = re.compile(rf"\b(?:(?:a|{_HUNDREDS}) thousand\b(?:(?: and)? {_HUNDREDS}(?! thousand\b))?|{_HUNDREDS})".replace(" ", r"[\s\u2010\u2011-]+"), re.IGNORECASE)
ITEM = re.compile(r"\bITEM-\d+\b")
FACT = re.compile(r"\{\{\s*(\w+)\s*\}\}")
STEP = re.compile(r"[^\W_](?:[\w.-]*[\w-])?")  # one part of an address, which becomes the name of a file or a folder
RESERVED = {"con", "prn", "aux", "nul", *(f"{name}{number}" for name in ("com", "lpt") for number in range(1, 10))}  # on Windows
# What Riftis would show as it is, although the writer meant a form that it does not have.
UNSHOWN = re.compile(r"\*\*|__|`|~~|^#(?!# \S)|^[*+] |^[ \t]*>|^-{3,}[ \t]*$|!\[|\]\(|</?[a-zA-Z][^<>]*>|&[a-z]+;"
                     r"|(?<![\w*])\*\w[^*\n]*\*|(?<!\w)_\w[^_\n]*_(?!\w)", re.M)
PLACEHOLDER = re.compile(r"(?i:lorem ipsum|\briftis\b|\[(?:your|insert|name|date)\b[^\[\]\n]*\](?!\())|\bITEM-")
TEXT, TEXTS, FREE, WHOLE = {"type": "string"}, {"type": "array", "items": {"type": "string"}}, {"type": "object"}, {"type": "integer"}
WISHES = form({"sentences": list_of({"number": WHOLE, "wishes": TEXTS, "no_wish": TEXT})})
PLAN = form({
    "cannot": list_of({"wish": WHOLE, "why": TEXT}), "assumptions": TEXTS, "world": FREE,
    "pages": list_of({"url": TEXT, "title": TEXT, "date": TEXT, "author": TEXT, "says": TEXT, "facts": TEXTS, "shows": TEXTS, "links": TEXTS, "records": TEXT}),
    "more_pages": list_of({"folder": TEXT, "number": WHOLE, "about": TEXT, "words": TEXT, "date_from": TEXT, "date_to": TEXT, "author": TEXT}),
    "products": list_of({"shop": TEXT, "id": TEXT, "title": TEXT, "category": TEXT, "price": TEXT, "stock": WHOLE, "description": TEXT}),
    "more_products": list_of({"shop": TEXT, "category": TEXT, "number": WHOLE, "about": TEXT, "words": TEXT, "price_from": TEXT, "price_to": TEXT}),
    "more_records": list_of({"list": TEXT, "number": WHOLE, "about": TEXT, "example": FREE, "unique": TEXTS}),
    "proofs": {"type": "array", "items": FREE}})
ITEMS = {"pages": form({"pages": list_of({"title": TEXT, "date": TEXT, "author": TEXT, "text": TEXT})}),
         "products": form({"products": list_of({"title": TEXT, "price": TEXT, "stock": WHOLE, "description": TEXT})}), "records": None}

READ_REQUEST = """A developer describes a small copy of the web in which they want to test their computer agent. Somebody else will build it exactly \
as described, and will see only what you write down now. So nothing may be lost, softened or added.

The description comes in numbered sentences. For each sentence, list all wishes in it, each one as a full sentence that can be understood alone, in the \
language of the description. Keep every number, name, date and quoted word exactly as it is written, also if a sentence has several. A wish is anything \
that the world must have or must be like, what happens in it, and what the agent has to do or must not do. If a sentence holds no wish, such as a \
greeting, leave its list empty and say under "no_wish" what it is. Otherwise "no_wish" is empty.

Answer only with JSON such as {"sentences": [{"number": 1, "wishes": ["..."], "no_wish": ""}]}."""
MAKE_PLAN = """You plan a small copy of the web. A developer wants to test a computer agent in it, and the agent must be able to take it for real. The \
developer's wishes come first: everything that they name has to be there exactly as they said it, with the same numbers, names and words, also if it is \
strange. Decide yourself only what they left open, choose the most ordinary thing there, and write each such decision under "assumptions". Two things in \
the world must never contradict each other.
""" + FORMAT + """

Answer only with the JSON object."""
CORRECT_PLAN = """Riftis keeps this plan and puts your changes into it, so do not write it again. Answer only with one JSON object that has just what changes, such \
as {"world": {"rules": [...], "tools": {"old_tool": null}}, "proofs": [{"wish": 8, "judge": "..."}]}. Whatever you leave out stays as it is. So if a \
part of "world" has to go or has to be left out, write null for it, as for "old_tool" here. A list such as "rules" takes the place of the whole old one. In the lists beside "world", an item changes the old one with the same \
"url", "id", "folder", "list", or "shop" and "category", or is added, and all others stay. To remove one, give these and "remove": true. An old item that lacks one of these goes away as soon as you write its list again, so write it again in full. New proofs of a wish take \
the place of its old ones."""
# What makes two items of a list in the plan the same. All assumptions stay, because the developer has to see them.
SAME = {"pages": ["url"], "products": ["id"], "proofs": ["wish"], "more_pages": ["folder"], "more_products": ["shop", "category"], "more_records": ["list"], "assumptions": []}
# Parts of a plan that can be empty, so it is clear what is meant if a model leaves them out.
EMPTY = {"cannot": [], **{name: [] for name in SAME}, "date": "", "author": "", "facts": [], "shows": [], "links": [], "records": "", "words": "", "date_from": "", "date_to": "", "unique": []}
_TONE = """Everything must read as if it were real: concrete, sober and in the usual tone of such a site, with no hint at a test, an agent, a task or an \
invention, and with no name, street, phone number or address that is known from examples or films, such as John Doe or 555-0147. Say nothing that contradicts the material. Never say or hint what the right result of the task is, unless it is in what the text must have."""
_WRITING = f"""{_TONE} Give no number, date, price or name that another page could contradict, unless the material has it. A text knows only what had \
happened by its own date."""
WRITE_PAGE = f"""You write the text of one page of a website. {_WRITING}

The form is plain text: paragraphs of one line each with an empty line between them, headings that begin with "## ", lists in which each line begins with \
"- ", links such as [Contact](/contact) to pages that are in the list or that you have to link to, and tables with an empty line before and after them, such as

| Ticket | Weekday | Weekend |
|---|---|---|
| Adult | 9.50 euros | 11 euros |

Use a table where such a site would have one, for example for prices or opening hours. There is nothing else, so no bold text, pictures or HTML. Where the \
material has a fact with a name, write its name in double braces, such as {{{{new_day}}}}, and never its value. A part with {{{{find ...}}}} that the text must \
have stays exactly as it is, also its lines. Make the page as long as such a page \
usually is, from 40 to 400 words.

Answer only with the text. Do not write the title, the date or the author, because Riftis puts them above it."""
WRITE_ITEMS = {
    "pages": f"""You write background pages of a website, as many as you are asked for. {_WRITING}

A text has 30 to 150 words in plain paragraphs, with an empty line between them. Lines that begin with "- " make a list. There are no links, headings, tables, bold \
text or HTML, and no double braces, so leave out what is under FACTS. Each page needs its own title and says something of its own. The date looks like 2031-03-14. Date and author stay \
empty if the group has none.

Answer only with JSON such as {{"pages": [{{"title": "...", "date": "...", "author": "...", "text": "..."}}]}}.""",
    "products": f"""You write products of an online shop, as many as you are asked for. {_TONE}

Each product needs its own title, as a shop writes it, with brand, size or model, and its own description of one or two sentences. Use brands that do not \
exist unless the material names one. Prices look like 19.99, are not all round and differ. Stock is a whole number up to a few hundred, and 0 for a \
few, because a product that is sold out must not be the only one.

Answer only with JSON such as {{"products": [{{"title": "...", "price": "...", "stock": 1, "description": "..."}}]}}.""",
    "records": f"""You write records of a list, as many as you are asked for. {_TONE}

Each record has exactly the same fields and types as the example.

Answer only with JSON such as {{"records": [{{...}}]}}."""}


class CannotBuild(Exception):
    """Something that the developer asked for is not possible, or the request itself cannot be used."""


# ---------------------------------------------------------------- What the developer asked for

def read_request(questions, request):
    """(all wishes, the sentences that hold none). No sentence, number, name or quoted word of the request can get lost here."""
    if not re.search(r"\w", request) or len(request) > MAX_REQUEST or CONTROL.search(request):
        raise CannotBuild(f"a request needs from 1 to {MAX_REQUEST:,} characters of text, and all of them must be signs that can be shown")
    if named := ITEM.search(request):
        raise CannotBuild(f"Riftis uses names such as {named[0]} itself, so give this another one")
    sentences = _sentences(request)

    def read(answer):
        listed = fit(read_json(answer), WISHES)["sentences"]
        found = {one["number"]: one for one in listed}
        if len(listed) != len(sentences) or found.keys() != set(range(1, len(sentences) + 1)):
            raise ValueError(f"it must have each of the sentences 1 to {len(sentences)} once")
        problems, names = [], _names(sentences)
        for number, sentence in enumerate(sentences, 1):
            wishes, reason = found[number]["wishes"], found[number]["no_wish"].strip()
            if any(not wish.strip() or len(wish) > MAX_WISH for wish in wishes):
                problems.append(f"a wish of sentence {number} is empty or has more than {MAX_WISH} characters, so make several")
            elif wishes and (lost := _missing(sentence, "\n".join(wishes), names)):
                problems.append(f"the wishes of sentence {number} have lost {', '.join(lost)}")
            elif not wishes and (not reason or (lost := _lost_numbers(sentence, reason))):
                problems.append(f"sentence {number} has no wish: {sentence[:200]!r}. If that is right, say under no_wish what it is" + (f" and what {', '.join(lost)} means" if reason else ""))
        if problems:
            raise ValueError("; ".join(problems))
        return [" ".join(wish.split()) for number in sorted(found) for wish in found[number]["wishes"]], [
            (sentences[number - 1], found[number]["no_wish"]) for number in sorted(found) if not found[number]["wishes"]]
    text = "\n".join(f"{number}. {sentence}" for number, sentence in enumerate(sentences, 1))
    wishes, others = questions.ask("reading the request", _talk(READ_REQUEST, text), read, WISHES, TRIES)
    if not 1 <= len(wishes) <= MAX_WISHES:
        raise CannotBuild(f"the request has {len(wishes)} wishes, and Riftis can keep from 1 to {MAX_WISHES}")
    return wishes, others


def _sentences(request):
    """The request in small pieces. The numbers of a numbered list are left out, because they say nothing about the world."""
    lines = [re.sub(r"^\s*[-*\u2022]\s+", "", line).strip() for line in request.splitlines()]
    points, last, pieces = {int(found[1]) for line in lines if (found := POINT.match(line))}, 0, []
    for line in lines:
        if (found := POINT.match(line)) and (int(found[1]) == last + 1 or int(found[1]) == 1) and 2 in points:
            last, line = int(found[1]), line[found.end():]
        pieces += [piece.strip() for piece in SENTENCE.split(line) if re.search(r"\w", piece)]
    return pieces


def _names(texts):
    """Words that have a capital letter inside a sentence, and that no text has in small letters. So they are names at the start of a sentence too."""
    words = {word for text in texts for word in WORD.findall(text)}
    return {name for text in texts for name in NAME.findall(text) if name.lower() not in words}


def _missing(source, text, names):
    """The numbers, quoted words and names of the source that this text does not have. `names` are those of `_names`."""
    _, words = _seen(text)
    wanted = [one or other for one, other in QUOTED.findall(source)] + [name for name in NAME.findall(source) if name[0].isupper()]
    wanted += [name for name in WORD.findall(source) if name in names]
    return list(dict.fromkeys(_lost_numbers(source, text) + [name for name in wanted if _flat(name).casefold() not in words]))


def _lost_numbers(source, text):
    there, _ = _seen(text)
    return [number for value, number in _numbers(source) if value not in there and number.casefold() != "one"]  # which is seldom a number, as in "one of them"


@functools.lru_cache(2)  # a long plan is compared with every wish
def _seen(text):
    """(the values of all its numbers, its words without capital letters)"""
    return {value for value, _ in _numbers(text)}, _flat(text).casefold()


def _numbers(text):
    """(its value, as it is written) of every number in digits or in English words."""
    return [(_same_number(number), number) for number in NUMBER.findall(text)] + [(str(_worth(number)), number) for number in IN_WORDS.findall(text)]


def _worth(words):
    thousands = now = 0
    for word in WORD.findall(words.casefold().replace("-", " ")):
        if word == "thousand":
            thousands, now = 1000 * (now or 1), 0
        else:
            now = 100 * (now or 1) if word == "hundred" else now + WORTH.get(word, 0)  # "and" adds nothing
    return thousands + now


def _same_number(text):
    """1,000 is 1000, 5.50 is 5.5, and the 02 of a date is 2."""
    whole = re.sub(r",(?=\d{3}(?!\d))", "", text)
    if re.fullmatch(r"\d+\.\d\d?", whole):
        whole = whole.rstrip("0").rstrip(".")
    return whole.lstrip("0") or "0"


# ---------------------------------------------------------------- The plan, first with stand-ins

@dataclass
class Group:
    """Pages, products or records that a model writes later. Until then, stand-ins are there."""
    kind: str
    place: str  # the site, or the list of the memory
    spec: dict
    left: list  # what still has to be replaced: file names, product IDs or positions in the list
    folder: str = ""
    counted: dict = field(default_factory=dict)  # words that a wish counts on this site: whether these have them


@dataclass
class Draft:
    world: dict
    pages: dict = field(default_factory=dict)  # name of a file: text
    products: dict = field(default_factory=dict)  # site: {ID: (title, category, price, stock, description)}
    wishes: list = ()
    assumptions: list = ()
    outlines: dict = field(default_factory=dict)  # name of a file: what the plan says about it
    hints: dict = field(default_factory=dict)  # number of a wish: where somebody can see it, if Riftis cannot count or open it
    groups: list = field(default_factory=list)
    background: set = field(default_factory=set)  # (site, ID) of the products and (list, position) of the records in the groups
    counted: dict = field(default_factory=dict)  # name of a file: {words: whether it must have them}
    lock: threading.Lock = field(default_factory=threading.Lock)

    def files(self):
        """All files of the world. The one for people is still empty, but it counts, because there is a limit."""
        return {"world.json": json.dumps(self.world, indent=1, ensure_ascii=False) + "\n", "README.md": ""} | self.pages | {
            f"sites/{host}/products.csv": _csv(rows) for host, rows in self.products.items()}

    def change(self, act):
        """Do this to a copy, and keep it only if the world still holds."""
        with self.lock:
            memory = {"memory": {name: list(records) for name, records in self.world["memory"].items()}} if "memory" in self.world else {}
            new = Draft(self.world | memory, dict(self.pages), {host: dict(rows) for host, rows in self.products.items()})
            act(new)
            read_world(new.files())
            self.world, self.pages, self.products = new.world, new.pages, new.products


def make_plan(questions, request, wishes, today):
    """A draft of the whole world that Riftis has loaded, so its links, facts, numbers, tools and rules hold."""
    asked = "\n".join(f"{number}. {wish}" for number, wish in enumerate(wishes, 1))
    text = f"THE REQUEST OF THE DEVELOPER\n{request.strip()}\n\nTHE WISHES IN IT\n{asked}\n\nIf no wish says when the world begins, it begins at {today}."
    return questions.ask("planning the world", _talk(MAKE_PLAN, text), lambda answer: read_plan(read_json(answer), wishes), tries=2 * TRIES,
                         merge=_corrected, again=CORRECT_PLAN)


def _corrected(so_far, answer):
    """The whole plan after a correction, so that a model does not have to write everything again and break what was right."""
    plan, changes = json.loads(so_far or "{}"), read_json(answer)
    if not isinstance(changes.get("world", {}), dict):
        raise ValueError("world must be of the type object")
    if twice := sorted(changes.keys() & changes.get("world", {}).keys() & (PARTS | OPTIONS | SAME.keys())):  # nobody knows which of them is right
        raise ValueError(f"{twice[0]} is there twice, inside world and beside it")
    # Some models write settings beside the world, or the lists into it.
    beside, world = {name: changes.pop(name) for name in [*changes] if name in PARTS | OPTIONS}, changes.get("world", {})
    changes = {name: world.pop(name) for name in [*world] if name in SAME} | {name: item for name, item in changes.items() if item != {}}
    if world := beside | world:
        changes["world"] = world
    if world.get("facts") and isinstance(facts := plan.get("world", {}).get("facts"), dict):  # a wrong one goes, as with the items below
        plan["world"]["facts"] = {name: text for name, text in facts.items() if isinstance(text, str)}
    both = _merged(plan.get("world"), world) if world else plan.get("world")
    for part in (plan, changes):  # before old and new are compared, or a page with a corrected address would be there twice
        _whole_addresses(part, _sites(both, "articles"))
    for name, keys in SAME.items():
        if isinstance(plan.get(name), list) and isinstance(changes.get(name), list):
            old, new = (_by_key(items, keys, _only_shop(both)) for items in (plan[name], changes[name]))
            if new:
                old.pop("", None)  # no change could ever reach these, so they would be wrong for ever
            parts = PLAN["properties"][name]["items"].get("properties", ())  # so a wrong part of the old item does not come back, and a new proof is not mixed with the old one
            new = {key: [_merged({part: item for part, item in old[key][0].items() if part in parts}, items[0])] if len(items) == len(old.get(key, ())) == 1 and isinstance(old[key][0], dict) else items
                   for key, items in new.items()}
            changes[name] = [item for items in (old | new).values() for item in items if not (isinstance(item, dict) and item.get("remove") is True)]
    return json.dumps(_merged(plan, changes) if changes else plan, ensure_ascii=False)


def _whole_addresses(plan, hosts):
    """Put the only site of articles before /contact, because it can be no other, and write each address in one way."""
    for name, key in (("pages", "url"), ("more_pages", "folder"), ("proofs", "page")):
        for item in plan[name] if isinstance(plan.get(name), list) else ():
            if isinstance(item, dict) and isinstance(item.get(key), str):
                if item[key].startswith("/") and len(hosts) == 1:
                    item[key] = f"https://{hosts[0]}{item[key]}"
                if re.fullmatch(r"https://[^/]+", item[key]) or item[key].count("/") > 3:
                    item[key] = item[key].rstrip("/") + "/" * (item[key].rstrip("/").count("/") == 2)


def _by_key(items, keys, known):
    """The items under what names them, which is 5 for "5" too. An item without a usable name is under ""."""
    found = {}
    for item in items:
        names = [item] if not keys else [item.get(key) or known.get(key) for key in keys] if isinstance(item, dict) else [None]
        found.setdefault(json.dumps([str(name) for name in names]) if all(type(name) in (int, str) for name in names) else "", []).append(item)
    return found


def _merged(old, new):
    """The usual way to change JSON (RFC 7396): what is left out stays, and null removes. But {} empties a part, because as a change it would mean nothing."""
    if not isinstance(new, dict) or not new:
        return new
    old = old if isinstance(old, dict) else {}
    both = old | {name: _merged(old.get(name), item) for name, item in new.items()}
    return {name: item for name, item in both.items() if name not in new or new[name] is not None}


def read_plan(plan, wishes):
    """The draft with stand-ins for all texts, or ValueError with everything that is wrong with this plan."""
    plan = fit(_completed(plan, PLAN, _only_shop(plan.get("world"))), PLAN, "the plan")
    if plan["cannot"]:
        reasons = [f"{wishes[one['wish'] - 1]!r}: {one['why']}" for one in plan["cannot"] if 1 <= one["wish"] <= len(wishes)]
        raise CannotBuild(f"Riftis cannot keep these wishes: {'; '.join(reasons) or plan['cannot'][0]['why']}")
    plan["world"] = {"facts": {}} | plan["world"]  # without any, it is clear what is meant
    plan, codes = _with_codes(plan, wishes)
    world, problems = plan["world"], []
    draft = Draft(world, wishes=wishes, assumptions=plan["assumptions"])
    everything = json.dumps(plan, ensure_ascii=False)  # before the wishes themselves are put into it
    frame = _check_frame(world, wishes, plan["assumptions"])
    frame += [f"no rule and no proof can name the tool {name}, because Riftis itself gives it to the agent. The rule for what the agent must answer is "
              '{"answer": "..."}, and the proof of such a wish is {"wish": 1, "judge": "..."}' for name in sorted(TAKEN) if f'"tool": "{name}"' in everything]

    def attempt(act, *args):  # so that the model hears of all mistakes at once
        try:
            act(draft, *args)
        except ValueError as error:
            problems.append(str(error)[:400])
    for page in plan["pages"]:
        attempt(_add_page, page)
    for product in plan["products"]:
        attempt(_add_product, product)
    groups = [(add, spec, f"{name}-{number}") for name, add in (("more_pages", _add_pages), ("more_products", _add_products), ("more_records", _add_records))
              for number, spec in enumerate(plan[name], 1)]
    if sum(max(spec["number"], 0) for _, spec, _ in groups) > MAX_ITEMS:  # a negative one must not make room for another
        raise ValueError(f"Riftis can write at most {MAX_ITEMS:,} pages, products and records for one world. If a wish needs more, say so under cannot")
    for group in groups:
        attempt(_add_group, *group)
    attempt(_add_proofs, plan["proofs"])
    if "memory" in world:
        world["memory"] = world.pop("memory")  # the longest part comes last
    ready = None
    if not problems:  # or it would complain about what is missing because of them
        try:
            ready = read_world(draft.files())
        except ValueError as error:
            problems.append(str(error))
    problems = frame + problems
    # The model can explain another form of a name or a number under "assumptions", which the developer sees.
    everything += FACT.sub(lambda found: str(world["facts"].get(found[1], "")), everything)
    names = _names(wishes)
    for number, wish in enumerate(wishes, 1):
        if lost := _missing(wish, everything, names):
            problems.append(f"wish {number} names {', '.join(lost)}, but nothing in the plan does. Put it into the world. If it is there in another form, "
                            "explain that under assumptions with the words of the wish")
    if problems:
        text = "; ".join(problems).replace("so the agent could not know them:", 'so the agent could not know them. A page shows a fact if the name of the fact is in the list "facts" '
                                           "of this page. If it is needed nowhere, remove it from the world with null instead of its text:")
        for item, code in codes.items():  # the model has never seen these codes
            text = text.replace(code, item)
        raise ValueError(text)
    _count(draft, ready)
    return draft


def _completed(value, schema, known):
    """The plan with what can be only a matter of form put right: empty parts that were left out, and 19.99 instead of "19.99"."""
    if schema["type"] == "string" and type(value) in (int, float):
        return str(value)
    if schema is TEXTS and isinstance(value, str):
        return [value] if value.strip() else []
    if schema["type"] == "integer" and isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
        return int(value)
    if schema["type"] == "array" and isinstance(value, list):
        return [_completed(item, schema["items"], known) for item in value]
    if schema["type"] == "object" and isinstance(value, dict) and "properties" in schema:
        value = value | {name: copy.copy(item) for name, item in (EMPTY | known).items() if name in schema["properties"] and value.get(name) is None}
        return {name: _completed(item, schema["properties"][name], known) if name in schema["properties"] else item for name, item in value.items()}
    return value


def _with_codes(plan, wishes):
    """The plan with an ordinary code for each ITEM-1, because an agent could tell the products of the task from the others by such names. And these codes."""
    keys, named = [product["id"] for product in plan["products"]], set(re.findall(r"[\w-]+", " ".join(wishes)))
    if wrong := [key for key in keys if not ITEM.fullmatch(key) and key not in named]:
        raise ValueError(f"the id of a product looks like ITEM-1 and not {', '.join(repr(key[:50]) for key in wrong[:20])}")
    if len(set(keys)) < len(keys):
        raise ValueError("two products have the same id")
    codes, unknown = {key: _code(f"{plan['world'].get('id')} {key}") for key in keys if ITEM.fullmatch(key)}, {}

    def swap(value):
        if isinstance(value, str):
            unknown.update((key, True) for key in ITEM.findall(value) if key not in codes)
            return ITEM.sub(lambda item: codes.get(item[0], ""), value)
        if isinstance(value, list):
            return [swap(item) for item in value]
        return {swap(name): swap(item) for name, item in value.items()} if isinstance(value, dict) else value
    plan = swap(plan)
    if unknown:
        raise ValueError(f"{', '.join([*unknown][:20])} {'is' if len(unknown) == 1 else 'are'} not under products")
    return plan, codes


def _check_frame(world, wishes, assumptions):
    """What is wrong with the settings, or ValueError if the rest cannot be built on them. The loader looks at everything else."""
    if missing := sorted(PARTS - world.keys()):
        raise ValueError(f"world needs {', '.join(missing)}")
    for part in ("facts", "sites", "memory", "tools"):
        if not isinstance(world.get(part, {}), dict):
            raise ValueError(f'{part} must be an object, in which each thing has its name, such as {{"name": ...}}')
    for name, records in world.get("memory", {}).items():
        if not isinstance(records, list):
            raise ValueError(f"memory: {name[:50]!r} must be a list")
    for host in world.get("sites", {}):
        check_host(host)  # every address in the plan depends on it
    problems = []
    if found := PLACEHOLDER.search(json.dumps(world, ensure_ascii=False)):
        problems.append(f"{found[0][:50]!r} gives this world away")
    problems += [f"the fact {name[:50]} must be one text and not {type(text).__name__}. Write several facts if it has several parts, or null instead of it to remove it"
                 for name, text in world["facts"].items() if not isinstance(text, str)]
    if "asked" in world:
        problems.append("leave asked out of the world, because Riftis makes it from the proofs")
    if "max_actions" in world and str(world["max_actions"]) not in dict(_numbers(" ".join([*wishes, *assumptions]))):
        problems.append("leave max_actions out of the world, because no wish names this number. If a wish asks for such a limit in words, explain that under assumptions with the number")
    problems += [f"the address {host[:100]!r} is known from examples, so give this site an ordinary one"
                 for host in world.get("sites", {}) if (known := SAMPLE.search(host)) and known[0] not in "\n".join(wishes)]
    problems += [f"a site cannot be called {host[:100]!r}, because not every computer can have a folder with this name"
                 for host in world.get("sites", {}) if len(host) > MAX_HOST or host.partition(".")[0].casefold() in RESERVED]
    return problems


def file_of(url, world):
    """The name of the file for the page with this address. It is always inside the folder of a site, and every system can write it."""
    host, _, path = url.removeprefix("https://").partition("/")
    hosts = _sites(world, "articles")
    if url.startswith("https://") and host in _sites(world, "shop"):
        raise ValueError(f"{url[:200]!r} is on the site of a shop. Riftis makes all its pages from the products, so remove this one with \"remove\": true. "
                         "If a wish needs a page of text, give it a site of the kind articles with another name")
    if not hosts:
        raise ValueError(f"{url[:200]!r} is on no site, because this world has no site of the kind articles. Add one under sites, or remove this page with \"remove\": true")
    if not url.startswith("https://") or host not in hosts:
        raise ValueError(f"{url[:200]!r} is no page of a site of the kind articles in this world. Write whole addresses, which begin with "
                         + " or ".join(f"https://{name[:100]}/" for name in hosts[:5]))
    steps = path.rstrip("/").split("/") if path.strip("/") else []
    for step in steps:
        if (not STEP.fullmatch(step) or step.partition(".")[0].casefold() in RESERVED or step.casefold() == "index" or step.casefold().endswith(".md")
                or len(step.encode()) > 200 or not unicodedata.is_normalized("NFC", step)):
            raise ValueError(f"{url[:200]!r}: each part of the address of a page has only letters, digits, -, _ and dots inside, and none has the ending .md or is a name such as con or index")
    file = f"sites/{host}/{'/'.join(steps) or 'index'}.md"
    if len(file) > MAX_NAME:
        raise ValueError(f"{url[:200]!r} is too long")
    return file


def _sites(world, kind):
    sites = world.get("sites") if isinstance(world, dict) else None
    return [name for name, site in sites.items() if isinstance(site, dict) and site.get("kind") == kind] if isinstance(sites, dict) else []


def _only_shop(world):
    shops = _sites(world, "shop")
    return {"shop": shops[0]} if len(shops) == 1 else {}  # then a product without a shop can belong to no other


def url_of(file):
    """The address of the page in this file."""
    return f"https://{file.removeprefix('sites/').removesuffix('.md').removesuffix('/index')}"


def _with_head(page, body):
    """The file of a page."""
    head = {"Date": page["date"].strip(), "Author": page["author"].strip()}
    if not page["title"].strip():
        raise ValueError(f"{page.get('url', 'a page')[:200]} needs a title")
    if any(len(text.splitlines()) > 1 for text in (page["title"], *head.values())):
        raise ValueError(f"the title, the date and the author have one line each: {page['title'][:100]!r}")
    if re.match(r"\s*(Date|Author):", body):
        raise ValueError(f"{page['title'][:100]!r}: a text cannot begin with Date: or Author:, because Riftis writes these lines")
    return f"# {page['title'].strip()}\n" + "".join(f"{name}: {text}\n" for name, text in head.items() if text) + f"\n{body}\n"


def _add_page(draft, page):
    file = file_of(page["url"], draft.world)
    if file.casefold() in map(str.casefold, draft.pages):  # Windows and macOS would keep only one of them
        raise ValueError(f"two pages have the address {page['url'][:200]}, or they differ only in capitals")
    if not page["says"].strip():
        raise ValueError(f"{page['url'][:200]} needs the part says, or nobody would know what to write there")
    for text in (page["title"], *page["shows"]):
        check_form(text)
    facts = draft.world.get("facts")
    if unknown := [name for name in page["facts"] if not isinstance(facts, dict) or name not in facts]:
        raise ValueError(f"{page['url'][:200]} has {unknown[0][:50]!r} under facts, but the facts of the world have no such name. Add it there with its value, or take it out of this page")
    if wrong := [link for link in page["links"] if not LINK.fullmatch(f"[x]({link})")]:
        raise ValueError(f"{page['url'][:200]}: a link looks like /contact and not {wrong[0][:100]!r}")
    page["records"] = "\n".join(page["records"].strip().splitlines())
    says = page["says"].replace("{{", "").replace("}}", "")  # only what is under facts, shows and records is sure to be in the real text
    draft.outlines[file] = page
    draft.pages[file] = _with_head(page, "\n\n".join(filter(None, [
        says, *(f"{{{{{name}}}}}" for name in page["facts"]), *page["shows"], *(f"[{link}]({link})" for link in page["links"]), page["records"]])))


def _shop(draft, host):
    if host not in (shops := _sites(draft.world, "shop")):
        raise ValueError(f"{host[:100]!r} is no shop in this world. Its shops are: {', '.join(shops[:5]) or 'none'}")
    return draft.products.setdefault(host, {})


def _add_product(draft, product):
    title, category, text = (" ".join(product[part].split()) for part in ("title", "category", "description"))
    for part in (title, category, text):
        check_form(part)
    _shop(draft, product["shop"])[product["id"]] = title, category, product["price"], product["stock"], text


def _add_group(draft, add, spec, name):
    if spec["number"] < 1:
        raise ValueError(f"{name} needs a number from 1")
    if not spec["about"].strip():
        raise ValueError(f"{name} needs the part about, or nobody would know what to write there")
    if "{{" in json.dumps(spec):
        raise ValueError(f"{name}: a group has no double braces, because its texts cannot use facts. Write such a text under pages or products")
    check_form(spec.get("words", ""))
    draft.groups.append(add(draft, spec, name))


def _add_pages(draft, spec, name):
    first = file_of(f"{spec['folder'].rstrip('/')}/{name}-1", draft.world)
    folder = first.rpartition("/")[0]
    if len(folder) > MAX_NAME - MAX_SHORT - 20:
        raise ValueError(f"{name}: the address of the folder is too long")
    if bool(spec["date_from"]) != bool(spec["date_to"]) or spec["date_from"] and read_time(spec["date_from"], name) > read_time(spec["date_to"], name):
        raise ValueError(f"{name} needs date_from and date_to, the earlier one first, or neither of them")
    files = [f"{folder}/{name}-{number}.md" for number in range(1, spec["number"] + 1)]
    for file in files:  # one of the earliest, because a menu can lead only to a folder that has a page at the start
        draft.pages[file] = _with_head({"title": spec["words"] or "Soon", "date": spec["date_from" if file == files[0] else "date_to"], "author": spec["author"]}, spec["words"] or "Soon")
    return Group("pages", first.split("/")[1], spec, files, folder)


def _add_products(draft, spec, name):
    if cents(spec["price_from"], name) > cents(spec["price_to"], name):
        raise ValueError(f"{name}: price_from is higher than price_to")
    check_form(spec["category"])
    keys = [_code(f"{draft.world.get('id')} {name} {number}") for number in range(spec["number"])]
    _shop(draft, spec["shop"]).update({key: (spec["words"] or "Soon", spec["category"], spec["price_from"], 1, "") for key in keys})
    draft.background.update((spec["shop"], key) for key in keys)
    return Group("products", spec["shop"], spec, keys)


def _add_records(draft, spec, name):
    records = draft.world.get("memory", {}).get(spec["list"])
    if records is None:
        raise ValueError(f"{name}: the memory has no list {spec['list'][:50]!r}. Write it into the world, empty or with the records that matter, or remove this group if the world does not need it")
    if not spec["example"] or set(spec["unique"]) - spec["example"].keys():
        raise ValueError(f"{name} needs an example with fields, and unique can name only these")
    if any(not isinstance(record, dict) or record.keys() != spec["example"].keys() for record in records):
        raise ValueError(f"{name}: all records of a list need the same fields, so that an agent cannot tell them apart by that")
    places = [*range(len(records), len(records) + spec["number"])]
    records += [dict(spec["example"]) for _ in places]
    draft.background.update((spec["list"], place) for place in places)
    return Group("records", spec["list"], spec, places)


def what(wish):
    """A wish as it stands in the world. Some signs would be refused there, and double braces mean a fact."""
    return re.sub(r"(?<=\{)(?=\{)|(?<=\})(?=\})", " ", "".join(sign for sign in wish if sign.isprintable()))


def _add_proofs(draft, proofs):
    """Make the list `asked` of the world, which Riftis checks each time that it loads it."""
    asked, proven = [], set()
    for proof in proofs:
        number = proof.get("wish")
        if type(number) is not int or not 1 <= number <= len(draft.wishes) or len(proof) < 2:
            raise ValueError(f"each proof needs the number of a wish from 1 to {len(draft.wishes)}, and something to count or to open")
        proven.add(number)
        if proof.keys() == {"wish", "judge"} and isinstance(proof["judge"], str) and proof["judge"].strip():
            draft.hints[number] = " ".join(proof["judge"].split())
        else:
            asked.append({name: value for name, value in proof.items() if name != "wish"} | {"what": what(draft.wishes[number - 1])})
    if missing := [str(number) for number in range(1, len(draft.wishes) + 1) if number not in proven]:
        raise ValueError(f"these wishes have no proof: {', '.join(missing)}. Keep the other proofs and add one for each of these. If nothing can be counted or opened, "
                         f'write {{"wish": {missing[0]}, "judge": "where somebody can see it"}}')
    if asked:
        draft.world["asked"] = asked


def _count(draft, ready):
    """Note which stand-ins have the words that a wish counts, so that their real texts can be held to it."""
    for item in draft.world.get("asked", []):
        host = ready.names.get(item.get("site"))
        if "words" not in item or host not in draft.products and not any(file.startswith(f"sites/{host}/") for file in draft.pages):
            continue  # a search engine has nothing of its own
        words = _filled(draft, item["words"])
        having = {path.rpartition("/")[2] if host in draft.products else f"sites/{host}{'/index' if path == '/' else path}.md" for path in ready.sites[host].having(words)}
        for file in draft.outlines:
            if file.startswith(f"sites/{host}/"):
                draft.counted.setdefault(file, {})[words] = file in having
        for group in draft.groups:
            if group.place == host and group.kind != "records":
                group.counted[words] = group.left[0] in having


def _filled(draft, text):
    return FACT.sub(lambda found: draft.world["facts"].get(found[1], ""), text)


def _has(words, title, text):
    """Whether a search for these words finds this text."""
    found, whole = Index([("it", title, text)]).search(words, lambda key: True)
    return bool(found) and whole


def _check_counted(counted, title, text, name):
    for words, wanted in counted.items():
        if _has(words, title, text) != wanted:
            raise ValueError(f"{name} must {'' if wanted else 'not '}have {'all' if wanted else 'all of'} the words {words!r} in its title or text, because Riftis counts them")


def _check_words(words, title, text):
    """The words of a group must be in each of it. A language without spaces between the words needs the second way."""
    if words and not _has(words, title, text) and not all(word in f"{title} {text}".casefold() for word in words.casefold().split()):
        raise ValueError(f"{title[:100]!r} must have the words {words!r} in its title or text")


def _code(text):
    return base64.b32encode(hashlib.sha256(text.encode()).digest()).decode()[:10]


def _csv(rows):
    """The products in the order of their codes, so that those of the task are not the first."""
    text = io.StringIO()
    table = csv.writer(text, lineterminator="\n")
    table.writerows([COLUMNS, *([key, *row] for key, row in sorted(rows.items()))])
    return text.getvalue()


def _talk(system, user):
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- The real texts

def write_texts(questions, draft, parallel, tell):
    """Replace every stand-in. Pages of one round are written at the same time and see those of the rounds before."""
    files, errors = list(draft.outlines), []

    def safely(act, item):
        try:
            act(item)
        except BaseException as error:
            errors.append(error)  # before the others hear of it, so the first one is the cause
            questions.stopped = True  # or what still waits would cost money for nothing
            raise
    with concurrent.futures.ThreadPoolExecutor(parallel) as pool:
        def together(act, items):
            concurrent.futures.wait([pool.submit(safely, act, item) for item in items], return_when=concurrent.futures.FIRST_EXCEPTION)
            if errors:
                raise errors[0]
        try:
            for start in range(0, len(files), parallel):
                others = _texts_so_far(draft, files[:start])
                together(lambda file: _write_page(questions, draft, file, others), files[start:start + parallel])
                tell(f"{min(start + parallel, len(files))} of {len(files)} pages that matter are written")
            together(lambda pair: _write_group(questions, draft, *pair, tell), enumerate(draft.groups, 1))
        except BaseException:  # also if somebody stops it
            questions.stopped = True
            tell("stopping as soon as the answers that are on their way are kept")
            pool.shutdown(cancel_futures=True)
            raise


def _about(draft):
    """What every writer has to know."""
    world = draft.world
    return "\n\n".join([
        f"THE WORLD BEGINS AT {world['today']}" + (f" and lasts {world['days']} days" if "days" in world else ""),
        f"THE TASK OF THE AGENT, WHICH NO TEXT MAY MENTION\n{world['task']}",
        "WHAT THE DEVELOPER ASKED FOR\n" + "\n".join(f"- {wish}" for wish in draft.wishes),
        "FACTS\n" + ("\n".join(f"{{{{{name}}}}} is {value}" for name, value in world["facts"].items()) or "none"),
        "SITES\n" + "\n".join(f"- https://{host}: {site['name']} ({site['kind']})" for host, site in world["sites"].items()),
        "PAGES\n" + ("\n".join(f"- {page['url']} | {page['title']} | {page['date'] or 'no date'} | {page['says']}" for page in draft.outlines.values()) or "none")])


def _texts_so_far(draft, files):
    """The last texts that fit."""
    texts, size = [], 0
    for file in reversed(files):
        size += len(draft.pages[file])
        if size > MAX_SEEN:
            break
        texts.append(f"{draft.outlines[file]['url']}\n{draft.pages[file]}")
    return "\n\n".join(reversed(texts))


def _write_page(questions, draft, file, others):
    page = draft.outlines[file]
    needed = [*(f"{{{{{name}}}}}" for name in page["facts"]), *page["shows"]]
    more = ["It must have each of these exactly as it is here:\n" + "\n".join([*needed, *filter(None, [page["records"]])])] if needed or page["records"] else []
    more += [f"It must link to {', '.join(page['links'])}"] if page["links"] else []
    more += _word_rules("It", draft.counted.get(file, {}))
    text = "\n\n".join([_about(draft), *([f"TEXTS THAT ARE FINISHED\n{others}"] if others else []),
                        f"NOW WRITE THE PAGE {page['url']}\nTitle: {page['title']}\nDate: {page['date'] or 'none'}\nAuthor: {page['author'] or 'none'}\nIt says: {page['says']}", *more])

    def read(answer):
        body = read_body(answer, page["title"], page["records"])
        for need in needed:
            if " ".join(need.split()) not in " ".join(body.split()):
                raise ValueError(f"the text must have {need!r} exactly like this")
        if missing := [link for link in page["links"] if f"]({link})" not in body]:
            raise ValueError(f"the text must have a link such as [text]({missing[0]})")
        _check_counted(draft.counted.get(file, {}), _filled(draft, page["title"]), _filled(draft, _plain(ON_PAGE.sub(" ", body))), "the text")
        draft.change(lambda new: new.pages.__setitem__(file, _with_head(page, body)))
    questions.ask(f"writing {page['url']}", _talk(WRITE_PAGE, text), read, tries=TRIES)


def read_body(answer, title, records=""):
    """The text of a page in the form that Riftis can show."""
    body = "\n".join(answer.strip().splitlines())
    if found := re.fullmatch(r"```\w*\n(.*)\n```", body, re.S):
        body = found[1].strip()
    body = body.removeprefix(f"# {title}\n").strip()
    if records and records not in body:
        raise ValueError(f"the text must have this part exactly as it is here:\n{records}")
    pieces = [tidy(piece) for piece in (body.split(records, 1) if records else [body])]
    for piece in pieces:
        check_form(piece)
        if ON_PAGE.search(piece):
            raise ValueError("the text can show records only with the part that it was given")
    return "\n\n".join(filter(None, [pieces[0], *([records, pieces[1]] if records else [])]))


def tidy(text):
    """The same text with an empty line around each list and table and without breaks inside a point, as many writers do it."""
    lines = []
    for line in map(str.rstrip, text.strip().splitlines()):
        before = lines[-1] if lines else ""
        if before.startswith("- ") and line[:1].isspace() and not line.lstrip().startswith("- "):
            lines[-1] += f" {line.strip()}"
            continue
        if before and line and _form(before) != _form(line):
            lines.append("")
        lines.append(line)
    return "\n".join(lines)


def _form(line):
    return next((mark for mark in ("- ", "|") if line.startswith(mark)), "")


def check_form(text):
    """Refuse a text that Riftis would show with strange signs or without its lines."""
    if len(text) > MAX_LENGTH:
        raise ValueError(f"a text has at most {MAX_LENGTH:,} characters")
    if CONTROL.search(text):
        raise ValueError("a text has signs that cannot be shown")
    if found := UNSHOWN.search(plain := LINK.sub(r"[\1]", text)):
        raise ValueError(f"Riftis would show {found[0][:50]!r} as it is in {plain[max(found.start() - 30, 0):found.end() + 30][:120]!r}, because it knows only paragraphs, lines with ## , lists with - , tables with | and links such as [Contact](/contact)")
    if found := PLACEHOLDER.search(text):
        raise ValueError(f"{found[0][:50]!r} gives this world away")
    for block in re.split(r"\n\s*\n", re.sub(r"(?m)^(## .*)$", r"\n\1\n", text).strip()):
        lines = block.strip().splitlines()
        if ROW.search(block):
            table(block)  # it says what is wrong
        elif len(lines) > 1 and not all(line.startswith("- ") for line in lines):
            raise ValueError(f"a browser would join these lines, so put an empty line between them, or make each one a point that begins with \"- \": {block.strip()[:200]!r}")


def _word_rules(who, counted):
    """What a writer has to know about the words that a wish counts."""
    return [f"{who} must have all of these words in the title or text: {words}" if wanted else f"{who} must not have the word {words} in the title or text" if len(words.split()) == 1
            else f"{who} must not have all of these words in the title or text, but some of them are fine: {words}" for words, wanted in counted.items()]


def _titles(draft, host):
    """The titles that are finished on this site. Those of the plan come last, because they matter most."""
    waiting = {(group.place, key) for group in draft.groups for key in [*group.left]}
    rows = {key: row[0] for key, row in draft.products.get(host, {}).items()} | {
        file: page.partition("\n")[0].removeprefix("# ") for file, page in draft.pages.items() if file.startswith(f"sites/{host}/")}
    planned = {key for key in rows if key in draft.outlines or key in draft.products.get(host, {}) and (host, key) not in draft.background}
    return [title for key, title in rows.items() if (host, key) not in waiting and key not in planned] + [rows[key] for key in rows if key in planned]


def _write_group(questions, draft, number, group, tell):
    done, dropped = [], ""
    spec = json.dumps({name: value for name, value in group.spec.items() if value not in ("", [])}, indent=1, ensure_ascii=False)
    rules = _word_rules("Each", group.counted)
    if group.spec.get("words"):
        rules.append(f"Each must have all of these words in its title or text, together or not: {group.spec['words']}")
    finished = _texts_so_far(draft, list(draft.outlines)) if group.kind == "pages" else ""  # so that no page contradicts them
    while group.left:
        there = done if group.kind == "records" else _titles(draft, group.place)
        count = min(len(group.left), BATCH[group.kind])
        later = f" Riftis asks for the other {len(group.left) - count} later." if len(group.left) > count else ""
        text = "\n\n".join([_about(draft), *([f"TEXTS THAT ARE FINISHED\n{finished}"] if finished else []), f"THE GROUP\n{spec}", *rules, *(["THESE ARE THERE ALREADY, SO DO NOT REPEAT THEM\n" + "\n".join(there[-300:])] if there else []),
                            *([dropped] if dropped else []), f"Now write {count} {'new ' if done else ''}{group.kind} of this group.{later}"])

        def read(answer):
            items = read_json(answer).get(group.kind)
            if ITEMS[group.kind]:
                fit({group.kind: items}, ITEMS[group.kind])
            if not isinstance(items, list) or not items:
                raise ValueError(f"it needs a list {group.kind} with {count} of them")
            return _take(draft, group, items[:count])
        added, reasons = questions.ask(f"group {number}, from {len(done) + 1}", _talk(WRITE_ITEMS[group.kind], text), read, ITEMS[group.kind], TRIES)
        done += added
        dropped = f"Some of your last ones could not be used: {'; '.join(reasons[:3])}" if reasons else ""
        tell(f"group {number} of {len(draft.groups)}: {len(done)} of {group.spec['number']} {group.kind}")


def _take(draft, group, items):
    """Put those items that can be used in the place of stand-ins. Returns (their names, why others cannot be used)."""
    make = {"pages": _new_page, "products": _new_product, "records": _new_record}[group.kind]
    good, reasons, taken, added = [], [], set(), []
    for item in items:
        try:
            own, name, act = make(draft, group, item, taken)
        except ValueError as error:
            reasons.append(str(error)[:300])
            continue
        taken.update(map(str.casefold, own))
        good.append((name, act))

    def put(some):
        places = group.left[:len(some)]
        draft.change(lambda new: [act(new, place) for (_, act), place in zip(some, places)])
        del group.left[:len(some)]
        added.extend(name for name, _ in some)
    try:
        put(good)
    except ValueError:  # one of them breaks the world, so find out which
        for one in good:
            try:
                put([one])
            except ValueError as error:
                reasons.append(str(error)[:300])
    if not added:
        raise ValueError(f"none of them can be used. {'; '.join(dict.fromkeys(reasons))}")
    return added, reasons


def _new_page(draft, group, item, taken):
    """(what no other page may have, the title, what puts it into the world)."""
    title, day, author, spec = " ".join(item["title"].split()), item["date"].strip(), item["author"].strip(), group.spec
    text, here = tidy(item["text"]), {file: page for file, page in draft.pages.items() if file.startswith(f"sites/{group.place}/")}
    if not title or title.casefold() in taken or any(title.casefold() == page.partition("\n")[0].removeprefix("# ").casefold() for page in here.values()):
        raise ValueError(f"the title {title[:100]!r} is empty or there already")
    for part in (title, text, author):
        if "{{" in part or LINK.search(part):
            raise ValueError(f"{title[:100]!r} has double braces or a link")
        check_form(part)
    if bool(day) != bool(spec["date_from"]) or bool(author) != bool(spec["author"]):
        raise ValueError(f"{title[:100]!r}: a date and an author are there if the group has them, and else empty")
    if day and not read_time(spec["date_from"], "date_from") <= read_time(day, title[:100]) <= read_time(spec["date_to"], "date_to", time.max):
        raise ValueError(f"{title[:100]!r} is from {day}, but this group goes from {spec['date_from']} to {spec['date_to']}")
    _check_words(spec["words"], title, _plain(text))
    _check_counted(group.counted, title, _plain(text), repr(title[:100]))
    short = re.sub(r"[\W_]+", "-", re.sub(r"['\u2019]", "", unicodedata.normalize("NFC", title.casefold()))).strip("-")[:MAX_SHORT].strip("-")
    short = f"{short}-page".strip("-") if not short or short in RESERVED | {"index"} else short
    there = {file.casefold() for file in here} | taken
    file = next(name for name in itertools.chain([f"{group.folder}/{short}.md"], (f"{group.folder}/{short}-{number}.md" for number in itertools.count(2)))
                if name.casefold() not in there)

    def act(new, place):
        del new.pages[place]
        new.pages[file] = _with_head({"title": title, "date": day, "author": author}, text)
    return [title, file], title, act


def _new_product(draft, group, item, taken):
    title, text, spec = " ".join(item["title"].split()), " ".join(item["description"].split()), group.spec
    if not title or not text or "{{" in title + text:
        raise ValueError(f"{title[:100]!r} has no title, no description or double braces")
    check_form(title)
    check_form(text)
    if title.casefold() in taken or any(title.casefold() == row[0].casefold() for row in draft.products[group.place].values()):
        raise ValueError(f"the title {title[:100]!r} is there already")
    price = cents(item["price"], title[:100])
    if not cents(spec["price_from"], "") <= price <= cents(spec["price_to"], "") or not 0 <= item["stock"] <= 100_000:
        raise ValueError(f"{title[:100]!r}: the price must be from {spec['price_from']} to {spec['price_to']}, and the stock a number from 0")
    _check_words(spec["words"], title, text)
    _check_counted(group.counted, title, f"{spec['category']} {text}", repr(title[:100]))
    row = title, spec["category"], f"{price // 100}.{price % 100:02d}", item["stock"], text
    return [title], title, lambda new, place: new.products[group.place].__setitem__(place, row)


def _new_record(draft, group, item, taken):
    example, unique = group.spec["example"], group.spec["unique"]
    if not isinstance(item, dict) or item.keys() != example.keys() or any(
            type(item[name]) is not type(value) and (type(item[name]), type(value)) != (int, float) for name, value in example.items()):
        raise ValueError(f"a record needs the same fields and types as the example, and not {ascii(item)[:200]}")
    shown = json.dumps(item, ensure_ascii=False)
    if "{{" in shown or PLACEHOLDER.search(shown):
        raise ValueError(f"a record has double braces or a stand-in: {shown[:200]}")
    left = set(group.left)
    records = [record for place, record in enumerate(draft.world["memory"][group.place]) if place not in left]
    own = [json.dumps([name, item[name]]) for name in unique] or [json.dumps(item, sort_keys=True)]
    if taken.intersection(map(str.casefold, own)) or any(record == item or any(record.get(name) == item[name] for name in unique) for record in records):
        raise ValueError(f"this record, or a field of it that must be unique, is there already: {shown[:200]}")
    return own, shown[:200], lambda new, place: new.world["memory"][group.place].__setitem__(place, item)
