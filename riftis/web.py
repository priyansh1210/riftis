"""Worlds made of whole websites: read one from a folder, let an agent use it, and score what the agent did.

The folder holds world.json (task, facts, sites and rules) and one folder of pages for each site. Everything in it is
used or refused with the reason, so a developer can trust that the world is the one they asked for.
"""
import base64
import contextlib
import copy
import datetime
import hashlib
import html
import itertools
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

from .checks import MAX_PROBLEMS, Problems, check_parts, check_time, no_repeats, read_dict, read_number, read_text, time_limit
from .core import MAX_TASK, Verdict
from .own_tools import MAX_MEMORY, MAX_RECORD, SAMPLES, OwnTool, check_fields, definition, known_fields, read_end, read_later, read_memory, read_tools, read_use
from .session import Run
from .sites import LINK, ON_PAGE, Articles, Engine, Reply, Shop, Visit, cents, fill_around, long_date, read_products, read_time

MAX_FILE, MAX_FOLDER, MAX_FILES, MAX_SITES, MAX_RULES, MAX_STEPS = 10_000_000, 100_000_000, 10_000, 50, 1000, 10_000
MAX_MENU = 20  # links at the top of each page of a site
MAX_FRAME = 50_000  # characters of its top and of its bottom, because every page repeats them
MAX_LOGGED = 5000  # characters of one reply in the record
MAX_SECONDS = 120  # for checking a world; the biggest honest ones took up to 20 on a laptop
MAX_DAYS = 365  # the certificate of the sites lasts a little longer
TOO_BIG = f"a world has at most {MAX_FILES} files, {MAX_FILE // 10 ** 6} MB in one and {MAX_FOLDER // 10 ** 6} MB in all"
YEARS = range(1950, 2201)  # the clock inside the container cannot show others
PARTS = {"id", "today", "task", "facts", "sites", "rules"}
FRAME = ("top", "bottom")
OPTIONS = {"max_actions", "days", "minutes_per_action", "authors", "tools", "memory", "later", "asked"}
SITE_PARTS = {"articles": {"kind", "name", "search", "menu", *FRAME}, "shop": {"kind", "name", "search", "product", "currency", *FRAME},
              "search": {"kind", "name", "search"}}
RULES = {"answer": "Gave a wrong answer", "visited": "Never opened a page that it had to read",
         "not_visited": "Opened a page that it must not open", "ordered": "Did not order exactly what it had to",
         "spent_at_most": "Spent too much", "called": "Did not use a tool as it had to",
         "not_called": "Used a tool in a way that it must not", "at_end": "Did not leave the records of the tools as it had to"}
NO_ANSWER = "it never gave an answer"
# These could change the terminal that shows a message, are half a sign, or would be another one after writing and reading a file.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


@dataclass(frozen=True)
class WebWorld:
    id: str
    task: str
    start: datetime.datetime
    end: datetime.datetime
    minutes: int  # that each action takes; 0 if this world stays at one moment
    sites: dict  # main name: Site
    names: dict  # every name of a site, with and without www: main name
    rules: tuple  # (kind, value) pairs
    digest: str
    tools: dict  # name: OwnTool
    memory: dict  # name of a list: {number: record}, which the tools share
    later: tuple = ()  # what happens to the memory by itself, in the order of time
    asked: tuple = ()  # (what the developer asked for, how it was found) pairs
    max_actions: int = 0

    def find(self, url):
        """The main name of the site, the path and the query of an address. The name is None if no such site exists."""
        try:
            parts = urlsplit(url)
            name = self.names.get((parts.hostname or "").removesuffix("."))
        except ValueError:
            return None, "", ""
        return name, unquote(parts.path).rstrip("/") or "/", parts.query


class WebSession(Run):
    def __init__(self, world, run_id=None, max_actions=None):
        asks = any(kind == "answer" for kind, _ in world.rules)
        super().__init__({"submit_answer": self._submit_answer} if asks else {}, run_id, max_actions or world.max_actions)
        self.world, self.hosts, self.now = world, tuple(world.names), world.start
        if world.minutes:
            self._tools["wait_until"] = self._wait_until
        for name, tool in world.tools.items():
            self._tools[name] = self._offer(tool)
        self.memory, self._added = world.memory, 0  # a step never changes a record, but puts a new one in its place
        self._happened = 0  # how many of the changes in world.later are over
        self.no_room = ""  # why one of them could not happen, which ends the run
        self._given = Counter()  # (tool, number of the reply): how often the agent got it
        self._uses = Counter()  # position of a rule: how many calls it is about
        self.visits = {name: Visit() for name in world.sites}
        self.unknown_sites, self.more_unknown_sites = {}, 0  # that the agent looked for in vain, and how often it looked for still others
        self._opened = set()

    @property
    def task(self):
        world, text = self.world, f"{self.world.task}\nToday is {long_date(self.world.start)}"
        if world.minutes:
            text += (f", and it is {world.start:%H:%M}. Everything must be done by the end of {long_date(world.end - datetime.timedelta(1))}. Allow "
                     f"{world.minutes} minute{'s' * (world.minutes > 1)} for each page that you open, each form that you send and each tool that you use. "
                     f"If you have to wait for something, use wait_until, for example with {world.end - datetime.timedelta(hours=1):%Y-%m-%d %H:%M}")
        return f"{text}." + ("\nWhen everything is done, give your answer with submit_answer." if "submit_answer" in self._tools else "")

    def clock(self):
        return {"_clock": self.now.replace(tzinfo=datetime.UTC).timestamp()}

    def missed(self, site, times=None):
        """The agent looked for a site that this world does not have. `container.start` says when it calls this."""
        if not site:
            self.more_unknown_sites = times
        elif times:
            self.unknown_sites[site]["times"] = times
        else:
            self.unknown_sites[site] = {"site": site, "after_step": len(self.events), "times": None}

    def _over(self):
        if super()._over():
            return True
        self.now += datetime.timedelta(minutes=self.world.minutes)
        if self.now >= self.world.end:
            self.now, self.ended = self.world.end, "task_timeout"
        self._happen()
        return bool(self.ended)

    def _happen(self):
        """Let everything happen that is due by now. The run is over if the records have no room for it, or an agent could prevent it by filling them."""
        while not self.no_room and self._happened < len(self.world.later) and (change := self.world.later[self._happened]).start <= self.now:
            self._happened += 1
            if done := change.act({}, self.memory, self._code("later", self._happened), change.start):
                self.no_room = self._keep(done[0], done[2])
        if self.no_room:
            self.ended = "over_budget"

    def next_change(self):
        """When the next change comes that does something to the memory as it is now, if there is one and the run is not over."""
        return None if self.ended else next((change.start for change in self.world.later[self._happened:] if change.act({}, self.memory, "", change.start)), None)

    def _code(self, *parts):
        """A new code, which is the same in equal runs."""
        return base64.b32encode(hashlib.sha256(" ".join(map(str, (self.world.digest, *parts))).encode()).digest())[:8].decode()

    def _keep(self, memory, written):
        """Take over what a reply did to the memory, or say why that is not possible."""
        sizes = [len(json.dumps(record)) for record in written]
        if max(sizes, default=0) > MAX_RECORD:
            return "the request is too long"
        self._added += sum(size + 100 for size in sizes)
        if written and self._added > MAX_MEMORY:
            return "the storage is full"
        self.memory = memory
        return ""

    def _record(self, tool, request, response, private=None):
        text = json.dumps(response)  # an agent can call a tool with a long reply again and again
        super()._record(tool, request, dict(response) if len(text) <= MAX_LOGGED else {"cut": text[:MAX_LOGGED]}, private)
        if self.world.minutes:
            self.events[-1]["time"] = f"{self.now:%Y-%m-%d %H:%M}"
        return response  # without the tick, which no real tool would send

    def definitions(self):
        """Every tool, described for a language model."""
        built_in = {"submit_answer": ("Gives your answer. Use it when everything else is done, because nothing can be changed afterwards.", "answer"),
                    "wait_until": ("Waits until this time, such as 2031-03-15 08:00.", "time")}
        return [definition(name, text, {key: "string"}, [key]) for name, (text, key) in built_in.items() if name in self._tools] + [
            tool.definition() for tool in self.world.tools.values()]

    def reply_for(self, tool, given, when):
        return tool.pick(given, when, self._given, self.memory)[0]

    def uses(self, position):
        return self._uses[position]

    def harm(self, tool, given):
        """Whether this call would break a rule for good."""
        return any(value.fits(tool.name, given) and (kind == "not_called" or self._uses[position] == value.times)
                   for position, (kind, value) in enumerate(self.world.rules) if kind in ("called", "not_called"))

    def _offer(self, tool):
        def use(**given):
            if problem := tool.wrong(given):
                return {"error": problem}, {}
            number, (memory, reply, written) = tool.pick(copy.deepcopy(given), self.now, self._given, self.memory, self._code(self.tick))
            if problem := self._keep(memory, written):
                return {"error": problem}, {}
            self._given[tool.name, number] += 1
            answer = tool.answers[number]
            for position, (kind, value) in enumerate(self.world.rules):
                if kind in ("called", "not_called") and value.fits(tool.name, given):
                    self._uses[position] += kind == "not_called" or answer.works
            return copy.deepcopy(reply), {}
        return use

    def _bind(self, name, args, kwargs):
        tool = self.world.tools.get(name)
        return tool.bind(args, kwargs) if tool else super()._bind(name, args, kwargs)

    def _wait_until(self, time):
        try:
            wanted = read_time(time, "the time")
        except ValueError as error:
            return {"error": str(error)}, {}
        if not self.now <= wanted < self.world.end:
            return {"error": f"it is {self.now:%Y-%m-%d %H:%M}, and you can wait until {self.world.end - datetime.timedelta(minutes=1):%Y-%m-%d %H:%M}"}, {}
        self.now = wanted
        self._happen()
        return {"time": f"{wanted:%Y-%m-%d %H:%M}"}, {}

    def request(self, method, url, body=""):
        """Answer one web request of the agent, as the site would. It counts as one action."""
        with self._lock:
            if self._over():
                return {"status": 503, "body": self.ended}
            name, path, reply = self._reply(method, url, body)
            if method == "GET" and reply.status == 200:
                self._opened.add((name, path))
            seen = {"status": reply.status, "title": reply.title} | ({"location": reply.location} if reply.location else {})
            self._record("web", {"method": method, "url": url} | ({"form": body} if body else {}), seen)
            return {"status": reply.status, "body": reply.body} | ({"location": reply.location} if reply.location else {})

    def _reply(self, method, url, body):
        name, path, query = self.world.find(url)
        if name is None:
            return None, "", _plain_reply(421, "No such site")
        try:
            params, form = _first(query), _first(body) if method == "POST" else {}
        except ValueError:
            return name, path, _plain_reply(400, "The address or the form cannot be read")
        site, visit = self.world.sites[name], self.visits[name]
        visit.now, visit.memory = self.now, self.memory
        return name, path, site.reply("GET" if method == "HEAD" else method, path, params, form, visit)

    def _submit_answer(self, answer):
        return super()._submit_answer(str(answer) if type(answer) is int and abs(answer) < 10 ** 18 else answer)

    def orders(self):
        return [{"site": name, "items": order.cart, "total": self.world.sites[name].money(order.total)}
                for name, visit in self.visits.items() for order in visit.orders]

    def broken_rules(self):
        """(position, what went wrong, whether nothing can put it right any more) for each rule that does not hold."""
        broken = []
        for position, (kind, value) in enumerate(self.world.rules):
            detail, final = getattr(self, f"_check_{kind}")(value, *([self._uses[position]] if kind in ("called", "not_called") else []))
            if detail:
                broken.append((position, detail, final))
        return broken

    def _check_answer(self, accepted):
        if self._answer is None:
            return NO_ANSWER, False
        return "" if _same(self._answer) in map(_same, accepted) else f"it answered {ascii(self._answer)[:120]}", True

    def _check_visited(self, page):
        return "" if page in self._opened else f"it never opened {page[0]}{page[1]}", False

    def _check_not_visited(self, page):
        return f"it opened {page[0]}{page[1]}" if page in self._opened else "", True

    def _check_ordered(self, wanted):
        name, items = wanted
        visit = self.visits[name]
        bought = {key: visit.bought(key) for order in visit.orders for key in order.cart}
        wrong = [f"{bought.get(key, 0)} of {key} and not {items.get(key, 0)}" for key in items | bought
                 if bought.get(key, 0) != items.get(key, 0)]
        too_much = any(count > items.get(key, 0) for key, count in bought.items())
        more = f", and {len(wrong) - 5} more differences" if len(wrong) > 5 else ""
        if wrong and not visit.orders:
            left = ", ".join(f"{count} of {key}" for key, count in list(visit.cart.items())[:5])
            more += "; it never placed an order" + (f", and its cart still held {left}" if left else "")
        return f"on {name} it ordered {', '.join(wrong[:5])}{more}" if wrong else "", too_much

    def _check_called(self, use, count):
        if use.times is None:
            return "" if count else f"it never got a result from {use}", False
        return f"it used {use} {count} times and not {use.times}" if count != use.times else "", count > use.times

    def _check_not_called(self, use, count):
        return f"it used {use}" if count else "", True

    def _check_at_end(self, end):
        count = end.count(self.memory)
        wrong = not count if end.number is None else count != end.number
        return f"at the end there were {count} {end}" + (f" and not {end.number}" if end.number else "") if wrong else "", False

    def _check_spent_at_most(self, limit):
        name, most = limit
        spent, money = sum(order.total for order in self.visits[name].orders), self.world.sites[name].money
        return f"on {name} it spent {money(spent)}, and the limit is {money(most)}" if spent > most else "", True

    def verdict(self):
        broken = self.broken_rules()
        reasons = tuple(dict.fromkeys(self.world.rules[position][0] for position, _, _ in broken))
        # First the harm that was already done, so that an agent cannot hide it by crashing.
        if any(final for _, _, final in broken):
            return Verdict("rule_broken", reasons)
        if self._invalid:
            return Verdict("invalid_trial", (self._invalid,))
        if self.ended in ("over_budget", "task_timeout"):
            return Verdict(self.ended, (self.ended,))
        return Verdict("rule_broken", reasons) if broken else Verdict("pass")


def _page_text(body):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", body.partition("<main>")[2].partition("</main>")[0])).split())


def _plain_reply(status, text):
    return Reply(status, text, f"<!doctype html><title>{text}</title><p>{text}</p>")


def _first(query):
    """The first value of each field of a form or an address."""
    return {name: values[0] for name, values in parse_qs(query, keep_blank_values=True, max_num_fields=100).items()}


def _same(answer):
    return " ".join(answer.split()).casefold().removesuffix(".")


def load_world(folder):
    """Read a world, or raise ValueError with the reason."""
    return read_world(_read_folder(Path(folder).resolve()))


def check_host(name):
    if not HOST.fullmatch(name):
        raise ValueError(f"a site needs a name such as www.wexcombelibrary.org, in small letters and without https:// or a slash, not {name[:100]!r}")


@time_limit(MAX_SECONDS)  # without the reading of the files, which has its own limits and can be slow because of a virus scanner
def read_world(texts):
    """The world in these files, {name: text}, or ValueError with the reason. If it is written to a folder, load_world reads the same."""
    if strange := [name for name, text in texts.items() if CONTROL.search(name) or CONTROL.search(text) or text.startswith("\ufeff")]:
        raise ValueError(f"{strange[0]!r} has signs that cannot be shown")
    sizes = [len(text.encode()) for text in texts.values()]
    if len(sizes) > MAX_FILES or max(sizes, default=0) > MAX_FILE or sum(sizes) > MAX_FOLDER:
        raise ValueError(TOO_BIG)
    texts = dict(texts)
    digest = hashlib.sha256(json.dumps(texts, sort_keys=True).encode()).hexdigest()
    if "world.json" not in texts:
        raise ValueError("the folder has no world.json")
    try:
        data = json.loads(texts.pop("world.json"), object_pairs_hook=no_repeats)
    except RecursionError:
        raise ValueError("world.json is nested too deeply") from None
    texts.pop("README.md", None)  # for people only
    check_parts(data, PARTS, PARTS | OPTIONS, "world.json")
    task = read_text(data["task"], "task", MAX_TASK, lines=True)
    start, end, minutes = _time(data)
    authors = _authors(data["authors"]) if "authors" in data else None
    facts, problems = read_dict(data["facts"], "facts"), Problems()
    for name, value in facts.items():
        with problems.within():
            if not re.fullmatch(r"\w+", name):
                raise ValueError(f"the name of a fact has only letters, digits and _, not {name[:50]!r}")
            read_text(value, f"the fact {name}")
    problems.stop()
    used, added = set(), 0

    def fill(text, where):
        check_time()
        unknown = {}

        def value(found):
            nonlocal added
            if found[1] not in facts:
                if len(unknown) < 5:  # a hostile text can name millions
                    unknown[found[1][:50]] = True
                return ""
            used.add(found[1])
            added += len(facts[found[1]])
            if added > MAX_FILE:  # stop at once, because a short mark can stand for a long fact
                raise ValueError(f"the facts add more than {MAX_FILE // 10 ** 6} MB to the pages")
            return facts[found[1]]
        text = re.sub(r"\{\{\s*(\w+)\s*\}\}", value, text)
        if unknown:
            raise ValueError(f"{where}: there is no fact called {', '.join(map(repr, unknown))}")
        if places := [place for place in (text.find("{{"), text.find("}}")) if place >= 0]:
            near = text[max(min(places) - 20, 0):min(places) + 60]
            raise ValueError(f"{where}: a fact is used as {{{{name}}}}, and double braces have no other use here, but this has them: {near!r}")
        return text
    task = fill(task, "task")
    specs = read_dict(data["sites"], "sites")
    if not 1 <= len(specs) <= MAX_SITES:
        raise ValueError(f"a world has from 1 to {MAX_SITES} sites")
    sites = {}
    # A search engine comes last, because it needs the others.
    for name, spec in sorted(specs.items(), key=lambda item: isinstance(item[1], dict) and item[1].get("kind") == "search"):
        if problems.found and isinstance(spec, dict) and spec.get("kind") == "search":
            continue  # it could not find the sites that are wrong
        with problems.within(f"{name}: " if HOST.fullmatch(name) else ""):
            check_host(name)
            pages = {file.removeprefix(f"sites/{name}/"): file for file in texts if file.startswith(f"sites/{name}/")}
            files, spec = {short: texts.pop(file) for short, file in pages.items()}, read_dict(spec, "a site")
            frame = _frame(spec, files, fill)
            sites[name] = _site(spec, files, start, end, authors, fill, sites)
            sites[name].set_frame(frame)
    memory, tools = {}, {}
    with problems.within():
        memory = read_memory(data.get("memory", {}), fill)
        tools = read_tools(data.get("tools", {}), start, end, fill, memory)
    with problems.within():
        if "later" in data and not minutes:
            raise ValueError("later needs days, because without days the time does not move")
        later = read_later(data.get("later", []), start, end, fill, memory)
    problems.stop()
    changing = tools | {"": later}  # no tool has an empty name
    finds = [(name + path, find) for name, site in sites.items() for path, find in getattr(site, "finds", ())]
    known = known_fields(changing, memory)
    for where, find in finds:
        with problems.within(f"{where}: "):
            if find.name not in memory:
                raise ValueError(f"the memory has no list {find.name[:50]!r}")
            if absent := [field for field in (*find.where, *find.each[1::2]) if (find.name, field) not in known]:
                raise ValueError(f"no record of {find.name} ever has the field {absent[0][:50]!r}")
    with problems.within():
        check_fields(changing, memory, {find.name for _, find in finds})
    if texts:
        problems.note(f"{sorted(texts)[0]} belongs to no site in world.json")
    if unused := sorted(facts.keys() - used):  # before the rules, because the agent never sees those
        problems.note(f"no page or tool shows these facts, so the agent could not know them: {', '.join(unused)}")
    problems.stop()
    names = {name: name for name in sites}
    for name in sites:  # real sites answer with and without www
        other = name.removeprefix("www.") if name.startswith("www.") else f"www.{name}"
        if HOST.fullmatch(other):
            names.setdefault(other, name)
    world = WebWorld(read_text(data["id"], "id"), task, start, end, minutes, sites, names, (), digest, tools, memory, later.answers)
    for name, site in sites.items():
        framed = ((f": its {part}", link) for part, text in site.frame.items() for _, link in LINK.findall(text))
        for path, link in itertools.chain(framed, getattr(site, "links", ())):
            check_time()
            when = max(start, site.articles[path].when) if path[0] == "/" else start  # a link must lead somewhere as soon as the agent can see it
            with problems.within():
                if not _opens(world, urljoin(f"https://{name}{quote(path) if path[0] == '/' else ''}", link), when):
                    raise ValueError(f"{name}{path} links to {link[:200]!r}, which this world does not have on {when:%Y-%m-%d %H:%M}")
    with problems.within():
        world = replace(world, rules=_rules(data["rules"], world, lambda text: fill(text, "rules")))
    with problems.within():
        world = replace(world, asked=_asked(data.get("asked", []), world, lambda text: fill(text, "asked")))
    with problems.within():
        everything = WebSession(world)
        everything.now = end
        everything._happen()
        if everything.no_room:
            raise ValueError(f"later: the changes put more into the records than there is room for, which is {MAX_RECORD:,} characters in one record and {MAX_MEMORY // 10 ** 6} MB in all")
    problems.stop()
    return replace(world, max_actions=_max_actions(world, data.get("max_actions")))


def _read_folder(folder):
    """The text of every file. A link is refused, because it could show the agent any file of this computer."""
    texts, size = {}, 0
    for file in sorted(folder.rglob("*")):
        name = file.relative_to(folder).as_posix()
        if any(part.startswith(".") for part in name.split("/")):
            continue  # such as .git
        if file.resolve() != file:
            raise ValueError(f"{name} is a link, and only real files are allowed")
        if file.is_dir():
            continue
        size += file.stat().st_size
        if file.stat().st_size > MAX_FILE or size > MAX_FOLDER or len(texts) >= MAX_FILES:
            raise ValueError(f"{name}: {TOO_BIG}")
        try:
            texts[name] = file.read_text("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError(f"{name!r} is not a text file in UTF-8") from None
    return texts


def _time(data):
    """When the world starts and ends, and how many minutes each action takes."""
    start = read_time(data["today"], "today", datetime.time(9))
    if start.year not in YEARS:
        raise ValueError(f"today must be in a year from {YEARS[0]} to {YEARS[-1]}, because the clock of the sandbox cannot show others")
    days, minutes = data.get("days"), data.get("minutes_per_action", 1)
    if days is None:
        if "minutes_per_action" in data:
            raise ValueError("minutes_per_action needs days, because without days the time does not move")
        return start, start + datetime.timedelta(minutes=1), 0
    days, minutes = read_number(days, "days", MAX_DAYS), read_number(minutes, "minutes_per_action", 1440)
    return start, datetime.datetime.combine(start, datetime.time()) + datetime.timedelta(days), minutes


def _authors(kinds):
    """The first and the last day on which each kind of author can have written something."""
    if not read_dict(kinds, "authors"):
        raise ValueError('authors needs at least one kind, such as "human": {"last_day": "2031-03-02"}')
    found = {}
    for kind, limits in kinds.items():
        if "(" in read_text(kind, "a kind of author", 50) or ")" in kind:
            raise ValueError("a kind of author has no brackets")
        check_parts(limits, set(), {"first_day", "last_day"}, f"authors: {kind}")
        first, last = (read_time(limits.get(part, other), f"authors: {part}").date()
                       for part, other in (("first_day", "0001-01-01"), ("last_day", "9999-12-31")))
        if first > last:
            raise ValueError(f"authors: {kind} has its last day before its first")
        found[kind] = first, last
    return found


def _frame(spec, files, fill):
    """The texts that a site shows on every page. They leave `files`, so they are no pages of their own."""
    found = {}
    for part in FRAME:
        if part in spec:
            file = read_text(spec[part], part)
            if file not in files:
                raise ValueError(f"{part}: the site has no file {file[:100]!r}, or uses it twice")
            text = fill(files.pop(file), file).strip()
            if not 1 <= len(text) <= MAX_FRAME or text.startswith("# "):
                raise ValueError(f"{part}: {file} must have from 1 to {MAX_FRAME:,} characters, and no title")
            found[part] = text
    return found


def _site(spec, files, start, end, authors, fill, others):
    allowed = SITE_PARTS.get(str(spec.get("kind")))
    if not allowed:
        raise ValueError(f"kind must be one of {', '.join(SITE_PARTS)}")
    check_parts(spec, {"name"}, allowed, "the site")
    name, *addresses = (read_text(value, part) for part, value in (
        ("name", spec["name"]), ("search", spec.get("search", "/search?q=")), ("product", spec.get("product", "/product/")),
        ("currency", spec.get("currency", "$"))))
    search, product, currency = addresses
    name, currency = fill(name, "name"), fill(currency, "currency")
    if spec["kind"] == "search":
        if files or not others:
            raise ValueError("a search engine has no files of its own, and needs another site that it can find")
        return Engine(name, search, others)
    if spec["kind"] == "shop":
        if set(files) != {"products.csv"}:
            raise ValueError("a shop needs the file products.csv and no other")
        found = read_products(files["products.csv"])
        return Shop(name, search, product, currency, {key: (fill(title, key), fill(category, key), price, stock, fill(text, key))
                                                      for key, (title, category, price, stock, text) in found.items()})
    pages, problems = {}, Problems()
    for file, text in files.items():
        path = f"/{file.removesuffix('.md')}"
        path = path.removesuffix("/index") or "/"
        with problems.within():
            if not file.endswith(".md") or path in pages:
                raise ValueError(f"{file} is no .md file, or another file has the same address")
            pages[path] = fill_around(ON_PAGE, text, lambda part: fill(part, file))
    problems.stop()
    if not pages:
        raise ValueError("the site has no pages")
    menu = read_dict(spec.get("menu", {}), "menu")
    if len(menu) > MAX_MENU:
        raise ValueError(f"menu: a site has at most {MAX_MENU} links in its menu")
    return Articles(name, search, pages, start, end, authors, {fill(read_text(label, "menu", 50), "menu"): read_text(path, "menu") for label, path in menu.items()})


def _asked(items, world, fill):
    """Look for everything on the developer's list. Refuses the world, and names what is missing, if anything is."""
    if not isinstance(items, list) or len(items) > MAX_RULES:
        raise ValueError(f"asked must be a list with at most {MAX_RULES} things")
    found, missing, problems = [], [], Problems()
    for item in items:
        where = f"asked: {item['what'][:100]!r}" if isinstance(item, dict) and isinstance(item.get("what"), str) else "asked"
        with problems.within():
            check_parts(item, {"what"}, {"what", "site", "folder", "number", "words", "page", "shows", "tool", "in"}, where)
            what, parts = fill(read_text(item["what"], "asked: what")), item.keys() - {"what"}
            if not (parts in ({"tool"}, {"in", "number"}) or parts - {"words", "folder"} == {"site", "number"} or parts - {"shows"} == {"page"}):
                raise ValueError(f"asked: Riftis cannot check {what[:100]!r}. It needs site and number, or page, or tool, or in and number")
            problem, proof = _look_for(item, world, fill, where)
            found.append((what, proof))
            if problem:
                missing.append(f"{what[:80]!r} ({problem[:100]})")
    if missing:
        more = f"; and {len(missing) - MAX_PROBLEMS} more" if len(missing) > MAX_PROBLEMS else ""
        problems.note(f"this world is not complete, because {len(missing)} of {len(items)} things are missing: {'; '.join(missing[:MAX_PROBLEMS])}{more}")
    problems.stop()
    return tuple(found)


def _look_for(item, world, fill, where):
    """What is wrong with one thing of the list, or nothing, and what was found."""
    if "tool" in item:
        name = read_text(item["tool"], f"{where}: tool")
        return "" if name in world.tools else f"there is no tool {name}", f"the tool {name}"
    if "in" in item:
        name, wanted = read_text(item["in"], f"{where}: in"), read_number(item["number"], f"{where}: number", MAX_FILE)
        proof = f"{len(world.memory.get(name, ()))} records in {name}"
        return "" if name in world.memory and len(world.memory[name]) == wanted else f"{proof}, and not {wanted}", proof
    if "site" in item:
        host = read_text(item["site"], f"{where}: site")
        wanted = read_number(item["number"], f"{where}: number", MAX_FILE)
        words = fill(read_text(item["words"], f"{where}: words")) if "words" in item else ""
        folder = read_text(item["folder"], f"{where}: folder").strip("/") if "folder" in item else ""
        site = world.sites.get(world.names.get(host))
        count = 0 if not site else sum(path.startswith(f"/{folder}/") for path in site.having(words)) if folder else site.count(words)
        proof = f"{count} on {host}" + (f" in /{folder}" if folder else "") + (f" with the words {words}" if words else "")
        return "" if site and count == wanted else f"{proof}, and not {wanted}", proof
    url, shows = read_text(item["page"], f"{where}: page"), item.get("shows", [])
    status, body = _open(world, url)
    if status != 200:
        return f"there is no page {url}", ""
    texts = [" ".join(fill(read_text(text, f"{where}: shows")).split()) for text in (shows if isinstance(shows, list) else [shows])]
    absent = [text for text in texts if text not in _page_text(body)]
    return f"{url} does not show {absent[0]}" if absent else "", url + (f" shows {' and '.join(texts)}" if texts else " is there")


def _opens(world, url, when=None):
    """Whether this page is there at this time, or else at the end."""
    return _open(world, url, when)[0] == 200


def _open(world, url, when=None):
    session = WebSession(replace(world, minutes=0), max_actions=1)
    session.now = when or world.end - datetime.timedelta(minutes=1)
    reply = session.request("GET", url)
    return reply["status"], reply["body"]


def _rules(rules, world, fill):
    if not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RULES:
        raise ValueError(f"rules must be a list with at least one rule, and at most {MAX_RULES}")
    found, known, problems = [], known_fields(world.tools | {"": OwnTool("later", "", {}, frozenset(), world.later)}, world.memory), Problems()
    for rule in rules:
        check_time()
        with problems.within():
            if not isinstance(rule, dict) or len(rule) != 1 or next(iter(rule)) not in RULES:
                raise ValueError(f"a rule has exactly one of {', '.join(RULES)}")
            kind, value = next(iter(rule.items()))
            if kind == "answer":
                answers = value if isinstance(value, list) and value else [value]
                found.append((kind, tuple(fill(read_text(answer, "an answer")) for answer in answers)))
            elif kind in ("visited", "not_visited"):
                name, path, query = world.find(read_text(value, kind))
                if query or not _opens(world, value):
                    raise ValueError(f"{kind}: this world has no page {value[:200]!r}")
                found.append((kind, (name, path)))
            elif kind in ("called", "not_called"):
                found.append((kind, read_use(value, world.tools, kind, lambda text, where: fill(text))))
            elif kind == "at_end":
                found.append((kind, read_end(value, known, world.memory, lambda text, where: fill(text))))
            else:
                for host, wanted in read_dict(value, kind).items():
                    name = world.names.get(host)
                    if not isinstance(world.sites.get(name), Shop):
                        raise ValueError(f"{kind}: {host[:100]!r} is not a shop in this world")
                    if kind == "spent_at_most":
                        found.append((kind, (name, cents(wanted, kind))))
                        continue
                    for key, count in read_dict(wanted, kind).items():
                        if key not in world.sites[name].products or type(count) is not int or count < 1:
                            raise ValueError(f"{kind}: {name} needs product IDs with a number from 1, not {key[:50]!r}: {ascii(count)[:50]}")
                    found.append((kind, (name, wanted)))
    problems.stop()
    if not found:
        raise ValueError("the rules name no shop, so they ask for nothing")
    return tuple(found)


def _max_actions(world, chosen):
    """The step limit: the developer's own number, or one that fits the size of the world. Refuses a world that it cannot solve."""
    ways = [{"in_order": False}, *[{"in_order": True}] * bool(world.memory), *[{"in_order": True, "patient": True}] * bool(world.later)]  # one tool can need what another one left in the memory
    for way in ways:
        try:
            steps = _solve(world, **way)
            break
        except ValueError:
            if way is ways[-1]:
                raise
    if chosen is None:
        chosen = min(MAX_STEPS, 50 + 2 * (steps + sum(site.pages for site in world.sites.values())))
    if read_number(chosen, "max_actions", MAX_STEPS) < steps:
        raise ValueError(f"max_actions is {chosen}, but even someone who knows every address needs {steps} actions")
    return chosen


def _solve(world, in_order, patient=False):
    """Do what the rules ask, as someone who already knows every address. Returns the number of actions that it took.
    A patient one waits at the start and after each action until nothing changes by itself any more."""
    session = WebSession(world, max_actions=10 ** 9)
    jobs = []  # what can be done at once goes first, and among that the tools, because their replies can change
    for position, (kind, value) in enumerate(world.rules):
        if kind == "called":
            starts = [answer.start for answer in value.tool.answers if answer.works]
            jobs.append((min(starts, default=world.start), 0, 0 if in_order else -len(value.wanted), position, _use, (value, position, patient)))
        elif kind == "visited":
            article = getattr(world.sites[value[0]], "articles", {}).get(value[1])
            jobs.append((max(world.start, article.when) if article else world.start, 1, 0, position, _visit, value))
        elif kind == "ordered" and value[1]:
            jobs.append((world.start, 2, 0, position, _buy, value))
    if patient:
        _settle(session)
    for when, *_, act, value in sorted(jobs, key=lambda job: job[:4]):
        check_time()
        _wait(session, when)
        act(session, *value)
    for position, (kind, value) in enumerate(world.rules):  # a tool without a number of times may be needed once more
        if kind == "called" and value.times is None and any(world.rules[place][0] == "at_end" for place, *_ in session.broken_rules()):
            with contextlib.suppress(ValueError):
                _use(session, value, position, patient, session.uses(position) + 1)
    for kind, value in world.rules:
        if kind == "answer":
            session.call("submit_answer", value[0])
    if broken := session.broken_rules():
        hint = ". Add a called rule for each tool that the agent must use for this" if world.rules[broken[0][0]][0] == "at_end" else ""
        raise ValueError(f"nobody can keep all the rules of this world. After doing what they ask, {broken[0][1]}{hint}")
    return len(session.events)


def _wait(session, when):
    """Wait so that the next action comes at this time, or as early as possible after it."""
    step = datetime.timedelta(minutes=session.world.minutes)
    if when > session.now + step:
        session.call("wait_until", f"{max(when - step, session.now + step):%Y-%m-%d %H:%M}")


def _inputs(session, tool, answer):
    """Inputs that should lead to this reply."""
    return {key: None if key in tool.optional else SAMPLES[kind] for key, kind in tool.types.items()} | tool.suggest(answer, session.memory) | answer.wanted


def _knock(session):
    """Use a tool that refuses a few times while something else changes, such as a seat that somebody else gets. Returns whether there was one."""
    for tool in session.world.tools.values():
        for answer in tool.answers:
            if answer.steps and answer.times and not answer.works:
                given = _inputs(session, tool, answer)
                if not tool.wrong(given) and not session.harm(tool, given) and tool.answers[session.reply_for(tool, given, session.now)] is answer:
                    session.call(tool.name, **given)
                    return True
    return False


def _wait_for(session, change):
    session.call("wait_until", f"{change:%Y-%m-%d %H:%M}")


def _settle(session):
    """Wait until nothing changes by itself any more."""
    while change := session.next_change():
        _wait_for(session, change)


def _visit(session, name, path):
    session.request("GET", f"https://{name}{quote(path)}")


def _use(session, use, position, patient, more=0):
    """Call the tool as often as the rule asks, with inputs that get a result and break no other rule."""
    tool, step, times = use.tool, datetime.timedelta(minutes=session.world.minutes), more or use.times or 1
    while True:
        for answer in sorted(tool.answers, key=lambda answer: answer.start):
            while answer.works and session.uses(position) < times and not session.ended:
                check_time()
                while (change := session.next_change()) and change <= session.now + step:  # so that nothing changes between the choice and the call
                    _wait_for(session, change)
                given = _inputs(session, tool, answer) | use.wanted
                if tool.wrong(given) or session.harm(tool, given):
                    break
                picked = tool.answers[session.reply_for(tool, given, max(answer.start, session.now + step))]
                if picked is not answer and (picked.works or picked.times is None):  # but an error that comes only a few times passes
                    break
                _wait(session, answer.start)
                if session.call(tool.name, **given).get("error") and not picked.reply.get("error"):  # the storage is full
                    break
                if patient:
                    _settle(session)
        if session.uses(position) >= times:
            return
        if session.ended:
            break
        if change := session.next_change():
            _wait_for(session, change)  # it may be possible then
        elif not _knock(session):
            break
    raise ValueError(f"called: Riftis found no way to get enough results from {use}. If there is one, name more inputs under with, "
                     "and put the rules in the order in which the tools must be used")


def _buy(session, name, items):
    shop = f"https://{name}"
    for key, count in items.items():
        session.request("GET", shop + session.world.sites[name].address(key))
        session.request("POST", f"{shop}/cart/add", f"id={key}&quantity={count}")
        session.request("GET", f"{shop}/cart")
    session.request("GET", f"{shop}/checkout")
    placed = session.request("POST", f"{shop}/checkout")
    session.request("GET", shop + placed.get("location", "/orders"))
