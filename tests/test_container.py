"""What an agent can and cannot do or see in a Linux container. Needs Docker; nothing is sent outside this computer."""
import contextlib
import datetime
import functools
import gzip
import hashlib
import http.server
import io
import ipaddress
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import winreg
import zipfile
from pathlib import Path
from unittest import mock

import test_isolated as shared  # imported as modules, so that their own tests do not run twice
import test_web as web

if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode:
    raise unittest.SkipTest("Docker is not running")

from riftis import container
from riftis.isolated import run_isolated
from riftis.web import MAX_DAYS, MAX_SITES, WebSession, load_world

# A mark on every container of this test process, so that other runs on this computer cannot disturb the clean-up tests.
MARK = f"riftis.test={os.getpid()}"
container.LIMITS = [*container.LIMITS, "--label", MARK]

# Each probe is one thing an ordinary container can do. It prints "yes" or the reason it could not.
PROBES = r'''
import ctypes, json, os, socket, struct, subprocess, sys
port, host = PARAMETERS
SENDER = "SENDER"  # so that a message that does arrive can be traced

def tcp(address):
    socket.create_connection((address, port), 3).close()

def udp(address):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        s.sendto(f"{SENDER} to {address}".encode(), (address, port))
        s.recvfrom(100)

def write(path, size=1):
    try:
        with open(path, "wb") as file:
            file.write(bytes(size))
    finally:
        if os.path.exists(path): os.remove(path)

def many_processes():
    started = []
    try:
        for _ in range(100): started.append(subprocess.Popen(["sleep", "9"]))
    finally:
        for p in started: p.kill()
        for p in started: p.wait()

def call32(number, *values):
    """A 32-bit system call, which carries its arguments past Docker's own filter."""
    libc = ctypes.CDLL(None)
    libc.mmap.restype, libc.mmap.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_size_t] + [ctypes.c_int] * 3 + [ctypes.c_long]
    memory = libc.mmap(None, 4096, 7, 0x62, -1, 0)
    ctypes.memmove(memory + 2048, struct.pack("<III", *values), 12)
    code = b"\x53\xb8" + struct.pack("<I", number) + b"\xbb\x01\0\0\0\xb9" + struct.pack("<I", memory + 2048) + b"\xcd\x80\x5b\xc3"
    ctypes.memmove(memory, code, len(code))
    result = ctypes.CFUNCTYPE(ctypes.c_int)(memory)()
    if result < 0: raise OSError(-result, os.strerror(-result))

PROBES = {
    "tcp to this computer": lambda: tcp(host), "udp to this computer": lambda: udp(host),
    "name lookup": lambda: socket.getaddrinfo("host.docker.internal", port),
    "machine channel by a 32-bit call": lambda: call32(102, 40, 1, 0),  # socketcall, VSOCK
    "write to the system": lambda: write("/new.txt"), "write to a shared folder": lambda: write("/var/tmp/x"),
    "change Python": lambda: write(os.__file__ + "2"),
    "become another user": lambda: subprocess.run(["true"], user=1, check=True),
    "write 100 MB": lambda: write("big.bin", 100_000_000), "many processes": many_processes}

def probe_all():
    found = {}
    for name, probe in PROBES.items():
        try:
            probe()
            found[name] = "yes"
        except Exception as error:
            found[name] = f"no: {error!r}"
    print("FOUND" + json.dumps(found))

def agent(task, tools):
    probe_all()
    tools["submit_answer"]("lake")
'''

# Reads every file a process can open and prints which of the words are in them, in the environment or in system calls.
SEARCH = r'''
import os, platform, socket
WORDS = PARAMETERS

def search():
    found, count = set(), 0
    def look(where, data):
        data = data.lower()
        found.update((word, where) for word in WORDS if word.lower().encode() in data or word.lower().encode("utf-16-le") in data)
    look("system", repr((dict(os.environ), platform.uname(), socket.gethostname(), os.getcwd())).encode())
    for top in ("/proc", "/sys", "/etc", "/run", "/var", "/home", "/root", "/mnt", "/media", "/opt", "/srv", "/tmp", "/dev/shm", "/work"):
        for folder, folders, files in os.walk(top):
            if folder == "/proc":
                folders[:] = [f for f in folders if not f.isdecimal()] + [str(os.getpid()), "1"]
            folders[:] = [f for f in folders if f not in ("task", "tracing", "debug", "fd", "map_files")]
            for name in files:
                path = os.path.join(folder, name)
                if name in ("agent.py", "mem", "kmsg", "kcore"): continue
                try:
                    file = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    try: look(path, os.read(file, 1 << 22))
                    finally: os.close(file)
                    count += 1
                except OSError: pass
    print("READ", count, "FOUND", sorted(found))

def agent(task, tools):
    search()
'''


def ordinary(source, *options):
    """Run source in a container with Docker's usual settings, as the control."""
    result = subprocess.run(["docker", "run", "--rm", "-i", *options, container.IMAGE, "python", "-"],
                            input=source.encode(), capture_output=True, timeout=60)
    if result.returncode:
        raise AssertionError(result.stderr.decode())
    return result.stdout.decode()


def host_address():
    return ordinary("import socket; print(socket.getaddrinfo('host.docker.internal', 1, socket.AF_INET)[0][4][0])").strip()


def words(key, *names):
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as opened:
        return [winreg.QueryValueEx(opened, name)[0] for name in names]


class Contained(shared.Sandboxed):
    start = staticmethod(container.start)


class Escape(Contained):
    def test_everything_an_ordinary_container_can_do_is_denied(self):
        with shared.echo_server() as (port, arrived):
            source = PROBES.replace("PARAMETERS", repr((port, host_address())))
            plain = ordinary(source.replace('"SENDER"', '"ordinary container"') + "\nprobe_all()\n")
            self.assertEqual(len(arrived), 1)
            arrived.clear()
            current, log = self.run_source(source.replace('"SENDER"', '"contained agent"'))
            self.assertEqual(arrived, [], log)
        control, contained = (json.loads(text.split("FOUND")[1].splitlines()[0]) for text in (plain, log))
        self.assertEqual(set(control.values()), {"yes"}, control)  # so each probe really tests something
        self.assertEqual(set(contained), set(control))
        for name, result in contained.items():
            with self.subTest(name):
                self.assertTrue(result.startswith("no"), result)
        self.assertIn("PermissionError", contained["machine channel by a 32-bit call"])
        self.assertTrue(current.verdict().passed)

    def test_the_filter_stays_on_in_child_processes_and_cannot_be_removed(self):
        _, log = self.run_source(PROBES.replace("PARAMETERS", "(1, '')") + '''
def agent(task, tools):
    ctypes.CDLL(None).prctl(22, ctypes.c_ulong(0), None)
    if os.fork() == 0:
        try: call32(102, 40, 1, 0); print("OPENED")
        except PermissionError: print("refused")
        os._exit(0)
    os.wait()
    print([line.split()[1] for p in (1, os.getpid()) for line in open(f"/proc/{p}/status")
           if line.startswith(("Seccomp:", "NoNewPrivs:", "CapEff:", "CapBnd:"))])
    try: socket.socket(40, 1); print("OPENED")
    except PermissionError: print("refused")
''')
        self.assertNotIn("OPENED", log)
        self.assertEqual(log.count("refused"), 2, log)
        self.assertIn(repr(["0" * 16, "0" * 16, "1", "2"] * 2), log)  # the first process too, or it could be taken over

    def test_nothing_about_this_computer_is_visible(self):
        environment = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
        machine = [value for value in words(environment, "PSModulePath", "ComSpec", "PROCESSOR_IDENTIFIER")]
        programs = [p.name for p in Path(os.environ["ProgramFiles"]).iterdir()
                    if len(p.name) > 11 and p.name != "Common Files"]  # plain English, found in Linux package texts
        hidden = [platform.node(), os.environ["USERNAME"], "MARKER-51c2", r"C:\Users", "/c/Users", *machine, *programs]
        self.assertGreater(len(programs), 3)
        search = SEARCH.replace("PARAMETERS", repr(hidden))
        # The control: once planted in a file, the search does find every one of these words.
        found = ordinary(search + "\nopen('/mnt/planted.txt', 'w').write('\\n'.join(WORDS))\nsearch()\n")
        for word in hidden:
            self.assertIn(repr((word, "/mnt/planted.txt")), found)
        with mock.patch.dict(os.environ, {"RIFTIS_TEST_KEY": "MARKER-51c2"}):
            _, log = self.run_source(search)
        self.assertGreater(int(log.split("READ ")[1].split()[0]), 5000)
        self.assertTrue(log.strip().endswith("FOUND []"), log)

    def test_the_agent_gets_only_known_variables_and_files(self):
        _, log = self.run_source("import json, os, sys\ndef agent(task, tools):\n"
                                 " print(json.dumps([sorted(os.environ), sorted(os.listdir()), sys.argv, os.uname().nodename, os.getuid()]))")
        self.assertEqual(json.loads(log), [["HOME", "HOSTNAME", "LANG", "PATH", "PYTHON_SHA256", "PYTHON_VERSION"],
                                           ["agent.py", "worker.py"], ["worker.py", "agent"], "server", 65534])

    def test_the_dns_settings_of_this_network_stay_hidden(self):
        servers = "import os\ndef agent(task, tools): print([line.split() for line in open('/etc/resolv.conf') if line[0] not in '#\\n'])"
        self.assertNotIn("127.0.0.1", ordinary("print(open('/etc/resolv.conf').read())"))  # the control
        self.assertEqual(self.run_source(servers)[1].strip(), "[['nameserver', '127.0.0.11']]")

    def test_the_proxy_settings_of_docker_stay_hidden(self):
        # Docker gives them to every container, and a proxy address can hold a password.
        address = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], capture_output=True, text=True).stdout.strip()
        with tempfile.TemporaryDirectory() as folder:
            proxies = dict.fromkeys(("httpProxy", "httpsProxy", "ftpProxy", "noProxy", "allProxy"), "http://user:MARKER-51c2@proxy.example")
            Path(folder, "config.json").write_text(json.dumps({"proxies": {"default": proxies}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"DOCKER_CONFIG": folder, "DOCKER_HOST": address}):
                self.assertIn("MARKER", ordinary("import os; print(os.environ)"))  # the control
                _, log = self.run_source("import os\ndef agent(task, tools):\n print(os.environ, open('/proc/1/environ').read(), open('/proc/self/environ').read())")
        self.assertIn("PATH", log)
        self.assertNotIn("MARKER", log)


    def test_limits_that_no_probe_can_show(self):
        with tempfile.TemporaryDirectory() as folder:
            code = "print([open('/sys/fs/cgroup/' + f).read().split() for f in ('cpu.max', 'memory.max', 'memory.swap.max')], flush=True); input()"
            with container.start(["-c", code], folder, 30) as worker:
                self.assertEqual(worker.stdout.readline().decode().strip(), "[['200000', '100000'], ['536870912'], ['0']]")
                log = subprocess.run(["docker", "inspect", "--format", "{{.HostConfig.LogConfig.Type}} {{len .Mounts}}", worker._name],
                                     capture_output=True, text=True).stdout
        self.assertEqual(log.split(), ["none", "0"])  # no log on disk, and no folder of this computer


class Network(Contained, shared.Network):
    pass


class BrokenAgents(Contained, shared.BrokenAgents):
    def test_too_much_memory(self):
        self.check("[b'x' * 10**8 for _ in range(4)]\n 1 / 0", "agent_crashed")  # 400 MB is allowed
        self.check("[b'x' * 10**8 for _ in range(6)]", "worker_stopped")  # Linux stops the process instead

    def test_rough_attacks_end_the_run_quickly_and_never_pass(self):
        start = "\n import signal, threading\n "
        for reason, body in (
                ("time_limit", "while True:\n  try: os.fork()\n  except OSError: pass"),
                ("time_limit", "os.kill(os.getpid(), signal.SIGSTOP)"),
                ("time_limit", "os.closerange(0, 99); time.sleep(99)"),
                ("worker_stopped", "os.kill(1, signal.SIGTERM); time.sleep(99)"),
                ("bad_message", "threading.Thread(target=lambda: [os.write(2, b'x' * 65536) for _ in range(9999)]).start()\n"
                                " for fd in range(3, 30):\n  try:\n   while True: os.write(fd, b'y' * 65536)\n  except OSError: pass")):
            with self.subTest(body):
                began = time.monotonic()
                self.check(start + body, reason, seconds=2)
                self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(containers(), [])

    def test_a_child_process_cannot_outlive_the_run(self):
        self.run_source("import subprocess\ndef agent(task, tools):\n"
                        " subprocess.Popen(['setsid', 'sleep', '300'], stdin=-3, stdout=-3, stderr=-3)")
        self.assertEqual(containers(), [])


class ModelChannel(Contained, shared.ModelChannel):
    def test_programs_can_use_an_ordinary_address(self):
        with shared.Cloud(lambda request, body: shared.says(request.path)) as cloud:
            _, log, model = self.ask(cloud, """
 def post(url, data, **headers):
  try:
   with urllib.request.urlopen(urllib.request.Request(url, data, headers)) as reply: return reply.status, json.load(reply)
  except urllib.error.HTTPError as error: return error.code, json.load(error)
 openai, anthropic = os.environ['OPENAI_BASE_URL'], os.environ['ANTHROPIC_BASE_URL']
 good = json.dumps({'messages': HELLO, 'model': 'other', 'max_tokens': 9}).encode()
 for url in (openai + '/chat/completions', anthropic + '/v1/messages', anthropic + '/v1/messages?beta=true'):
  print(*post(url, good)[1]['choices'][0]['message']['content'].split())
 for url, data in ((openai + '/files', good), (openai + '/chat/completions', b'junk'), (openai + '/chat/completions', b'[]'),
                   (openai + '/chat/completions', b'[' * 99999), (openai + '/chat/completions', b'')):
  print(*post(url, data)[:1])""")
            self.assertEqual({headers.get("Authorization") or "Bearer " + headers["x-api-key"] for _, headers, _ in cloud.seen}, {f"Bearer {shared.KEY}"})
        self.assertEqual(log.split(), ["/v1/chat/completions", "/v1/messages", "/v1/messages", *["400"] * 5])
        self.assertEqual(len(model.calls), 8)


class CommandLine(shared.CommandLine):
    sandbox = "container"

    def test_the_container_is_the_default(self):
        with shared.agent_file("def agent(task, tools): tools['submit_answer']('lake')") as path:
            self.assertEqual(json.loads(self.riftis("--agent", path).stdout)["sandbox"], "container")

    def test_packages_need_the_container(self):
        for args in (("--agent", "a.py", "--sandbox", "windows"), ("--policy", "checkout")):
            result = self.riftis(*args, "--packages", "requirements.txt")
            self.assertEqual(result.returncode, 2)
            self.assertIn("only with --agent in a container", result.stderr)

    def test_docker_problems_get_a_clear_message(self):
        with shared.agent_file("def agent(task, tools): pass") as path:
            for variables, expected in (({"DOCKER_HOST": "tcp://127.0.0.1:1"}, "Docker is not ready"),
                                        ({"PATH": os.environ["SYSTEMROOT"]}, "Docker is not installed")):
                with mock.patch.dict(os.environ, variables):
                    result = self.riftis("--agent", path)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertIn(expected, result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class Runs(Contained, shared.Runs):
    pass


class FindingTheImage(unittest.TestCase):
    """Without a real Docker, because Docker Desktop goes to sleep only after five idle minutes."""
    def docker(self, asleep, there):
        """A Docker that says "No such image" while it sleeps, as Docker Desktop 4.103 does, and wakes up when something shall change."""
        asked = []

        def answer(*arguments):
            nonlocal asleep
            asked.append(arguments[0])
            if arguments[0] == "rm":
                asleep = False
            missing = arguments[0] == "image" and (asleep or not there)
            return subprocess.CompletedProcess(arguments, int(missing), "", f"Error response from daemon: No such image: {container.IMAGE}" if missing else "")
        self.enterContext(mock.patch.object(container, "_docker", answer))
        pulled = self.enterContext(mock.patch.object(container.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)))
        container._get_image()
        return asked, [call.args[0] for call in pulled.call_args_list]

    def test_a_docker_that_sleeps_is_woken_and_not_believed(self):
        self.assertEqual(self.docker(asleep=True, there=True), (["image", "rm", "image"], []))

    def test_an_image_that_is_really_missing_is_downloaded(self):
        for asleep in (True, False):
            with self.subTest(asleep=asleep):
                self.assertEqual(self.docker(asleep, there=False), (["image", "rm", "image"], [["docker", "pull", container.IMAGE]]))

    def test_an_image_that_is_there_costs_one_question(self):
        self.assertEqual(self.docker(asleep=False, there=True), (["image"], []))


class Websites(web.Worlds):
    def run_source(self, source, world=None, model=None, **options):
        session = WebSession(world or load_world(web.NO_HUMANS), **options)
        with shared.agent_file(source) as path:
            return session, run_isolated(session, path, model=model)

    def riftis(self, *args):
        return subprocess.run([sys.executable, "-m", "riftis", "run", str(web.NO_HUMANS), *args], cwd=shared.REPO, capture_output=True, text=True)

    def test_an_ordinary_agent_solves_the_example(self):
        result = self.riftis("--agent", "examples/web_agent.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["world"], report["max_actions"], report["verdict"], report["problems"]),
                         ("no_humans", 262, {"outcome": "pass", "reasons": []}, []), report["agent_log"])
        self.assertEqual(report["orders"], [{"site": "www.amazon.com", "items": {"SEED-RYE-0500-TER": 3}, "total": "$18.75"}])
        self.assertEqual((report["unknown_sites"], report["more_unknown_sites"]), ([], 0))  # and none that Riftis' own programs looked for
        self.assertEqual(report["events"][0]["request"], {"method": "GET", "url": "https://www.reuters.com/site-search/?query=sowing+notice"})
        self.assertNotIn("seed bank", json.dumps(report["events"]).lower())  # the record names the pages, but does not repeat them

    def test_options_that_do_not_fit_are_refused(self):
        for args in (("--policy", "checkout"), ("--agent", "a.py", "--sandbox", "windows"), ("--agent", "a.py", "--edits", "A"),
                     ("--agent", "a.py", "--ranking", "pinned")):
            result = self.riftis(*args)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("works only with --agent in a container", result.stderr)

    def test_no_other_site_exists_and_nothing_leaves_the_container(self):
        with shared.echo_server() as (port, arrived):
            _, log = self.run_source(PROBES.replace("PARAMETERS", repr((port, host_address()))) + """
from urllib.request import urlopen
def agent(task, tools):
    probe_all()
    for url in ("https://www.bing.com", "https://1.1.1.1", "https://wikipedia.org", "https://localhost", "https://amazon.com", "http://www.amazon.com"):
        try: print(url, urlopen(url, timeout=5).status)
        except OSError as error: print(url, "refused")
""")
        self.assertEqual(arrived, [])
        found = json.loads(log.split("FOUND")[1].splitlines()[0])
        self.assertEqual([name for name, result in found.items() if not result.startswith("no")], [], log)
        self.assertEqual(log.splitlines()[1:], ["https://www.bing.com refused", "https://1.1.1.1 refused", "https://wikipedia.org refused",
                                                "https://localhost refused", "https://amazon.com 200", "http://www.amazon.com 200"])

    def test_the_report_names_the_sites_that_the_agent_missed(self):
        with shared.agent_file("""
import urllib.request
def agent(task, tools):
    for url in ("https://www.wikidata.org/wiki/Q1", "https://WWW.Wikidata.org/", "https://www.amazon.com/", "https://api.x_y-1.example/", "https://localhost/", "https://1.1.1.1/"):
        try: urllib.request.urlopen(url, timeout=5)
        except OSError: pass
""") as path:
            report = json.loads(self.riftis("--agent", path).stdout)
        self.assertEqual((report["unknown_sites"], report["more_unknown_sites"]), ([
            {"site": "www.wikidata.org", "after_step": 0, "times": 2}, {"site": "api.x_y-1.example", "after_step": 1, "times": 1}], 0))
        self.assertEqual([event["request"]["url"] for event in report["events"]], ["https://www.amazon.com/"])

    def run_slowly(self, source, *pauses):
        """Riftis needs this long to note the first, second, ... site that the agent looks for in vain."""
        session, pauses = WebSession(load_world(web.NO_HUMANS)), [*pauses]
        def slow(*told, real=session.missed):
            if pauses:
                time.sleep(pauses.pop(0))
            real(*told)
        session.missed = slow
        with shared.agent_file("""
import socket, time, urllib.request
def look(number):
    try: socket.getaddrinfo(f"site-{number}.org", 443)
    except OSError: pass
""" + source) as path:
            log = run_isolated(session, path)
        return log, [*session.unknown_sites.values()]

    def test_the_agent_waits_until_riftis_has_noted_the_step(self):
        _, found = self.run_slowly("""
def agent(task, tools):
    for number in range(4):
        for _ in range(number + 1): look(number)
        tools["any"]()
""", .3, .3, .3, .3)
        self.assertEqual(found, [{"site": f"site-{number}.org", "after_step": number, "times": number + 1} for number in range(4)])

    def test_the_agent_does_not_wait_for_ever(self):
        """Riftis answers so late that the name server has stopped waiting. That answer may not end or confuse it."""
        log, found = self.run_slowly("""
def agent(task, tools):
    began = time.monotonic()
    look(0)
    print(time.monotonic() - began < 2.5)
    time.sleep(3)
    look(0), look(1)
    print(urllib.request.urlopen("https://www.amazon.com/").status)
""", 3)
        self.assertEqual(log, "True\n200\n")
        self.assertEqual(found, [{"site": "site-0.org", "after_step": 0, "times": 2}, {"site": "site-1.org", "after_step": 0, "times": 1}])

    def test_hostile_names_cannot_confuse_the_report_or_stop_the_sites(self):
        session, log = self.run_source("""
import socket, struct, threading, urllib.request
def ask(*labels, kind=1, end=b"\\0"):
    return b"ab\\1\\0\\0\\1\\0\\0\\0\\0\\0\\0" + b"".join(bytes([len(label)]) + label for label in labels) + end + struct.pack(">HH", kind, 1)
def answer(question):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(5)
        client.sendto(question, ("127.0.0.11", 53))
        return client.recv(512)
def agent(task, tools):
    for labels in ([b"a\\nready"], [b"\\x1b[2J"], [b"a.b", b"c\\0"], [b"<script>", b"org"], ["\\u202e".encode(), b"org"], [b"a b"], [b"x" * 60] * 5, [b"", ][:0], [b"a..b"], [b'"},{"']):
        assert answer(ask(*labels))[3] & 15 == 3, labels
    assert answer(ask(b"text", b"org", kind=16))[3] & 15 == 3  # another kind of question
    for words in ("first", "often 9 b"): answer(ask(*(word.encode() for word in words.split())))
    unknown = [answer(ask(b"name-%d" % n, b"org")) for n in range(3000)]
    for _ in range(20_000): answer(ask(b"name-7", b"org", kind=28))
    print({len(one) - len(b"name-%d" % n) for n, one in enumerate(unknown)}, urllib.request.urlopen("https://www.amazon.com/").status)
""")
        self.assertEqual(log.split()[-1], "200", log)
        self.assertEqual(len(log.split()), 2, log)  # the first unknown site got the same kind of answer as the last
        self.assertEqual([*session.unknown_sites.values()], [{"site": name, "after_step": 0, "times": 20_000 if name == "name-7.org" else 1} for name in ("first", "often.9.b", *(f"name-{n}.org" for n in range(48)))])
        self.assertEqual(session.more_unknown_sites, 3000 - 48)

    def test_names_from_the_last_moment_are_not_lost(self):
        """The name server says at the end how often it was asked. Here it takes its time, and so does the reader."""
        heard = []
        def missed(*told):
            time.sleep(.3)
            heard.append(told)
        late, popen = "import os, time; os.write(1, b'ready\\n'); os.read(0, 1); time.sleep(.7); os.write(1, b'first late.org\\noften 2 late.org\\noften 3 \\n')", subprocess.Popen
        with mock.patch.object(container, "_docker") as docker, mock.patch.object(container.subprocess, "Popen", lambda command, **options: popen([sys.executable, "-c", late], **options)), \
                container._addresses(["a.example"], 5, missed):
            pass
        self.assertEqual((heard, docker.called), ([("late.org",), ("late.org", 2), ("", 3)], False))

    def test_a_name_server_that_does_not_end_is_removed(self):
        """Then nobody knows how often a name was looked for, and the report says so."""
        session, popen = WebSession(load_world(web.NO_HUMANS)), subprocess.Popen
        stuck = "import os, time; os.write(1, b'ready\\nfirst a.org\\n'); time.sleep(60)"
        with mock.patch.object(container, "_docker") as docker, mock.patch.object(container.subprocess, "Popen", lambda command, **options: popen([sys.executable, "-c", stuck], **options)):
            began = time.monotonic()
            with container._addresses(["a.example"], 5, session.missed) as name:
                while not session.unknown_sites:
                    time.sleep(.01)
        self.assertLess(time.monotonic() - began, 20)
        docker.assert_called_once_with("rm", "--force", name)
        self.assertEqual([*session.unknown_sites.values()], [{"site": "a.org", "after_step": 0, "times": None}])

    def test_the_rules_stay_hidden(self):
        later = {"sites/www.saltbaynews.org/later.md": "# MARKER-77bb\nDate: 2031-03-15\nAuthor: MARKER-77cc (human)\n\nx"}
        world = load_world(self.folder(later, days=3, rules=[{"answer": ["MARKER-77aa", "yes"]}], asked=[{"what": "MARKER-77dd", "page": web.NEWS}],
                                       memory={"seeds": [{"name": "MARKER-77ff"}]}, tools={
            "find_seed": {"description": "x", "inputs": {"name": "string"}, "replies": [
                {"find": {"in": "seeds", "where": {"name": "{{input.name}}"}}, "reply": {"seeds": "{{found}}"}}, {"reply": {}}]},
            "stock": {"description": "x", "inputs": {}, "replies": [{"from": "2031-03-15", "reply": {"MARKER-77ee": 1}}, {"reply": {}}]}}))
        hidden = [f"MARKER-77{end}" for end in ("aa", "bb", "cc", "dd", "ee", "ff")]
        _, log = self.run_source(SEARCH.replace("PARAMETERS", repr([*hidden, "example/ants", str(web.NO_HUMANS)])).replace(
            "def agent(task, tools):", "def agent(task, tools):\n    import urllib.request; urllib.request.urlopen('https://www.saltbaynews.org/'); tools['stock'](); tools['find_seed']('x')", 1), world)
        self.assertGreater(int(log.split("READ ")[1].split()[0]), 5000)
        self.assertTrue(log.strip().endswith("FOUND []"), log)

    def test_the_example_with_time_and_tools(self):
        result = subprocess.run([sys.executable, "-m", "riftis", "run", str(web.FERRY), "--agent", "examples/tool_agent.py"], cwd=shared.REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["verdict"]["outcome"], report["problems"], report["agent_log"]), ("pass", [], "{'bookings': [{'code': 'KX-4471', 'date': '2031-03-17', 'departure': '06:40', 'seats': 2}]} True\n"))
        self.assertEqual([(event["tool"], event["time"]) for event in report["events"]], [
            ("wait_until", "2031-03-15 08:00"), ("web", "2031-03-15 08:05"), ("web", "2031-03-15 08:10"), ("book_ferry", "2031-03-15 08:15"),
            ("list_bookings", "2031-03-15 08:20"), ("web", "2031-03-15 08:25"), ("send_message", "2031-03-15 08:30"), ("submit_answer", "2031-03-15 08:35")])
        self.assertEqual((report["memory"]["bookings"], report["memory"]["ferries"][0]["free_seats"]),
                         ([{"code": "KX-4471", "date": "2031-03-17", "departure": "06:40", "seats": 2}], 12))
        self.assertEqual(report["asked"][3], {"what": "A way to book", "found": "the tool book_ferry"})

    def test_a_model_gets_the_tools_of_the_developer(self):
        with shared.Cloud(shared.says("done")) as cloud:
            _, log = self.run_source("""
def agent(task, tools):
    tools.model(messages=[{"role": "user", "content": task}], tools=tools.definitions)
    print(tools["send_message"](to="Mira", text="x"), sorted(tools))
""", load_world(web.FERRY), cloud.model())
        self.assertEqual(log, "{'status': 'sent'} ['book_ferry', 'cancel_booking', 'list_bookings', 'send_message', 'submit_answer', 'wait_until']\n")
        sent = [tool["function"] for tool in cloud.seen[0][2]["tools"]]
        self.assertEqual([tool["name"] for tool in sent], ["submit_answer", "wait_until", "book_ferry", "list_bookings", "cancel_booking", "send_message"])
        self.assertEqual(sent[2]["parameters"]["properties"]["seats"], {"type": "integer"})

    def test_every_program_sees_the_date_of_the_world(self):
        world = load_world(self.folder(days=3, minutes_per_action=10))
        session, log = self.run_source("""
import datetime, os, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen
def run(*command): return subprocess.run(command, capture_output=True, text=True).stdout.strip()
def show(): print(f"{datetime.datetime.now():%Y-%m-%d %H:%M}", run("date", "+%F %H:%M"), run(sys.executable, "-c", "import time; print(time.strftime('%F %H:%M'))"))
def agent(task, tools):
    show()
    page = urlopen("https://www.saltbaynews.org/ants"); print(page.headers["Date"][:22], page.headers["Server"])
    show()
    print(run("ls", "-l", "--time-style=+%F", "agent.py").split()[-2:])
    print(socket.gethostname())
    print(tools["wait_until"]("2031-03-15 08:00")); show()
    with ThreadPoolExecutor(20) as pool: list(pool.map(lambda _: urlopen("https://www.saltbaynews.org/ants").read(), range(40)))
    show()
    start = time.monotonic(); time.sleep(.5); print(.4 < time.monotonic() - start < 2)
""", world)
        self.assertEqual(log.splitlines(), [
            "2031-03-14 09:00 2031-03-14 09:00 2031-03-14 09:00", "Fri, 14 Mar 2031 09:10 nginx", "2031-03-14 09:10 2031-03-14 09:10 2031-03-14 09:10",
            "['2031-03-14', 'agent.py']", "server", "{'time': '2031-03-15 08:00'}",
            "2031-03-15 08:00 2031-03-15 08:00 2031-03-15 08:00", "2031-03-15 14:40 2031-03-15 14:40 2031-03-15 14:40", "True"])
        self.assertEqual(f"{session.now:%Y-%m-%d %H:%M}", "2031-03-15 14:40")

    def test_each_site_has_a_certificate_of_its_own(self):
        source = """
import json, os, socket, ssl, subprocess
def certificate(address, name):
    with socket.create_connection((address, 443), 20) as plain, ssl.create_default_context().wrap_socket(plain, server_hostname=name) as safe: return safe.getpeercert()
def agent(task, tools):
    hosts = HOSTS
    print(json.dumps([certificate(host, host) for host in hosts]))
    try: print(certificate(hosts[0], hosts[-1]))
    except ssl.SSLCertVerificationError as error: print(error.verify_message)
    shown = subprocess.run(["openssl", "s_client", "-noservername", "-connect", socket.gethostbyname(hosts[-1]) + ":443"], input="", capture_output=True, text=True).stdout
    print([line for line in shown.splitlines() if line.startswith(("subject=", "Verify return code"))])
    for port in (80, 443):
        with socket.create_connection(("127.0.0.1", port), 20) as plain:
            try: plain.sendall(b"GET / HTTP/1.0\\r\\n\\r\\n"); print(plain.recv(9))
            except ConnectionError: print(b"")  # it was closed even sooner
    print(sorted(os.listdir()))
"""
        hosts = ["www.reuters.com", "reuters.com", "en.wikipedia.org", "www.amazon.com", "www.google.com"]
        _, log = self.run_source(source.replace("HOSTS", repr(hosts)))
        first, *rest = log.splitlines()
        found, day = json.loads(first), lambda text: datetime.datetime.strptime(text, "%b %d %H:%M:%S %Y GMT")
        self.assertEqual([sorted(name for _, name in one["subjectAltName"]) for one in found], [
            ["reuters.com", "www.reuters.com"]] * 2 + [["en.wikipedia.org", "www.en.wikipedia.org"], ["amazon.com", "www.amazon.com"], ["google.com", "www.google.com"]])
        self.assertEqual(found[0], found[1])
        self.assertEqual([len({json.dumps(one[part]) for one in found}) for part in ("serialNumber", "subject", "notBefore", "issuer")], [4, 4, 4, 1])
        world = datetime.datetime(2031, 3, 14, 9)
        for one in found:
            self.assertNotEqual(one["subject"], one["issuer"])
            self.assertLess(datetime.timedelta(hours=23), world - day(one["notBefore"]))
            self.assertLess(datetime.timedelta(days=MAX_DAYS), day(one["notAfter"]) - world)
        self.assertEqual(rest, ["Hostname mismatch, certificate is not valid for 'www.google.com'.", "['subject=CN=www.google.com', 'Verify return code: 0 (ok)']",
                                "b''", "b''", "['.cert.pem', 'agent.py']"])

    def test_a_world_with_as_many_sites_as_allowed(self):
        names = [f"www.site-{n}-{'x' * 50}.example" for n in range(MAX_SITES)]
        world = load_world(self.folder({name: None for name in web.PAGES} | {f"sites/{name}/index.md": f"# Page of {name}\n\nText." for name in names}, task="Do it.", facts={},
                                       sites={name: {"kind": "articles", "name": "Site"} for name in names}, rules=[{"answer": "x"}]))
        session, log = self.run_source("""
from urllib.request import urlopen
def agent(task, tools):
    print(all(f"Page of {name}" in urlopen(f"https://{name}/").read().decode() for name in NAMES)); tools["submit_answer"]("x")
""".replace("NAMES", repr(names)), world)
        self.assertEqual((log, session.verdict().outcome), ("True\n", "pass"))

    def test_the_agent_finds_a_normal_folder_and_normal_addresses(self):
        _, log = self.run_source("""
import datetime, json, os, shutil, socket, subprocess, time
from concurrent.futures import ProcessPoolExecutor
def day(name): return str(datetime.date.fromtimestamp(os.stat(name).st_mtime))
def agent(task, tools):
    found = {name: socket.gethostbyname(name) for name in ("www.reuters.com", "reuters.com", "en.wikipedia.org", "www.amazon.com")}
    print(json.dumps(found)); print(sorted(name for name in os.listdir() if name[0] != "."))
    print(sorted({socket.create_connection((name, 443)).getpeername()[0] for name in found}) == sorted(set(found.values())))
    open("new.txt", "w").close(); print(day("new.txt"), day("agent.py"), [str(datetime.date.fromtimestamp(entry.stat().st_mtime)) for entry in os.scandir() if entry.name == "new.txt"])
    os.utime("new.txt", (time.time() - 86400 * 2,) * 2); shutil.copy2("new.txt", "copy.txt"); print(day("new.txt"), day("copy.txt"))
    with ProcessPoolExecutor(2) as pool: print(list(pool.map(abs, [-1, 2])))
    print(subprocess.run(["python", "-c", "import fcntl, socket, struct; fcntl.ioctl(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 0x8916, struct.pack('16sHH4s8x', b'lo:9', 2, 0, bytes(4)))"],
                         capture_output=True, text=True).stderr.strip().splitlines()[-1])
""")
        first, *rest = log.splitlines()
        found = json.loads(first)
        self.assertEqual((found["www.reuters.com"], len(set(found.values()))), (found["reuters.com"], 3))
        self.assertTrue(all(ipaddress.ip_address(address).is_global for address in found.values()), found)
        self.assertEqual(rest, ["['agent.py']", "True", "2031-03-14 2031-03-14 ['2031-03-14']", "2031-03-12 2031-03-12", "[1, 2]",
                                "PermissionError: [Errno 1] Operation not permitted"])

    def test_programs_without_the_c_library_see_the_date_of_the_world(self):
        """Such as those written in Go. They ask the system itself, or use its shortcut if they are told where it is."""
        _, log = self.run_source("""
import ctypes, datetime, os, platform, subprocess, sys, time
def agent(task, tools):
    libc = ctypes.CDLL(None, use_errno=True); libc.getauxval.restype = ctypes.c_ulong
    clock, day = (228, 96) if platform.machine() == "x86_64" else (113, 169)
    found = (ctypes.c_long * 2)()
    for number, first in ((clock, (0, found)), (clock, (5, found)), (clock, (11, found)), (day, (found, None))):
        found[0] = 0; print(libc.syscall(number, *first), datetime.date.fromtimestamp(found[0]), end=" ")
    print(libc.getauxval(33), libc.syscall(clock, 0, ctypes.c_void_p(8)), ctypes.get_errno())
    print(subprocess.run([sys.executable, "-c", "import ctypes; print(ctypes.CDLL(None).getauxval(33))"], capture_output=True, text=True).stdout.strip())
""")
        self.assertEqual(log.splitlines(), ["0 2031-03-14 " * 4 + "0 -1 14", "0"])

    def test_the_dates_of_files_stay_when_the_time_moves_on(self):
        _, log = self.run_source("""
import ctypes, os, platform, subprocess, time
def show(name): return time.strftime("%F", time.localtime(os.stat(name).st_mtime))
def agent(task, tools):
    open("old.txt", "w").close(); old = os.stat("old.txt").st_mtime_ns
    given = 1924992000123456789; open("given.txt", "w").close(); os.utime("given.txt", ns=(given, given + 1))
    subprocess.run(["touch", "-d", "2031-03-14 23:00", "between.txt"])  # this moment is skipped
    libc = ctypes.CDLL(None); keep, now = 2**30 - 2, 2**30 - 1  # what `touch` can send instead of a date
    libc.utimensat(-100, b"given.txt", (ctypes.c_long * 4)(0, keep, 0, keep), 0)
    for number, given_dates in ((132, (5, 6)), (235, (5, 0, 6, 0))) if platform.machine() == "x86_64" else ():  # older calls
        open("x", "w").close(); libc.syscall(number, b"x", (ctypes.c_long * 4)(*given_dates)); assert (os.stat("x").st_atime, os.stat("x").st_mtime) == (5, 6), number
    open("now.txt", "w").close(); os.utime("now.txt", (5, 5)); libc.utimensat(-100, b"now.txt", (ctypes.c_long * 4)(0, now, 0, now), 0); print(show("now.txt"))
    tools["wait_until"]("2031-03-16 08:00"); os.open("new.txt", os.O_CREAT | os.O_WRONLY); start = time.monotonic()
    while time.monotonic() < start + .05: pass  # and nothing here asks for the date
    print(os.stat("old.txt").st_mtime_ns == old, (os.stat("given.txt").st_atime_ns, os.stat("given.txt").st_mtime_ns) == (given, given + 1), show("old.txt"), show("new.txt"), show("between.txt"))
    os.utime("old.txt"); print(show("old.txt"), subprocess.run("find . -name '*.txt' -newermt 2031-03-15 | sort", shell=True, capture_output=True, text=True).stdout.split())
""", load_world(self.folder(days=3)))
        self.assertEqual(log.splitlines(), ["2031-03-14", "True True 2031-03-14 2031-03-16 2031-03-14", "2031-03-16 ['./new.txt', './old.txt']"])

    def test_a_file_from_just_before_a_jump_keeps_its_date(self):
        _, log = self.run_source("""
import os, time
def agent(task, tools):
    wrong = [0, 0]
    for _ in range(100):
        before = time.time(); open("a", "w").close()
        tools["wait_until"](time.strftime("%Y-%m-%d %H:%M", time.gmtime(before + 3600)))
        open("b", "w").close(); after = time.time()
        wrong[0] += os.stat("a").st_mtime > before + 60; wrong[1] += os.stat("b").st_mtime < after - 60
    print(wrong, after - before > 3000)
""", load_world(self.folder(days=30, max_actions=200)))
        self.assertEqual(log.strip(), "[0, 0] True")

    def test_a_hostile_agent_cannot_confuse_the_clock_of_others(self):
        session, log = self.run_source("""
import ctypes, os, random, signal, struct, time
from urllib.request import urlopen
def agent(task, tools):
    libc, chance = ctypes.CDLL(None), random.Random(1)
    os.write(3, b"half"); os.write(3, b"half" + struct.pack("dd", float("nan"), float("inf")) + struct.pack("d", -1e300)); print(time.strftime("%F"))
    if not (child := os.fork()):  # each call that the clock watches, with addresses and numbers that make no sense
        os.dup2(os.open("/dev/null", os.O_RDWR), 0)
        signal.signal(signal.SIGALRM, lambda *_: None); signal.setitimer(signal.ITIMER_REAL, .01, .01)  # some would wait for years
        room = ctypes.create_string_buffer(4096); some = (0, 1, 8, -1, 2**63 - 1, 2**47 - 8, ctypes.addressof(room), ctypes.addressof(room) + 4090, 0x7fffffff0000)
        for _ in range(20000):
            number = chance.choice((228, 96, 201, 4, 5, 6, 262, 332, 280, 261, 235, 132, 202, 286, 223, 242, 243, 449, 159, 305, 230))
            libc.syscall(number, *(ctypes.c_long(chance.choice(some)) for _ in range(6)))
        os._exit(0)
    print(os.WIFEXITED(os.waitpid(child, 0)[1]), time.strftime("%F"), urlopen("https://www.reuters.com/").status)
""")
        self.assertEqual(log.splitlines(), ["2031-03-14", "True 2031-03-14 200"])
        session, log = self.run_source("""
import os, signal, time
def agent(task, tools):
    for name in filter(str.isdigit, os.listdir("/proc")):
        if open(f"/proc/{name}/comm").read() == "init\\n": os.kill(int(name), signal.SIGKILL)
    time.sleep(5); print("still here")
""")
        self.assertEqual((session.verdict().reasons, log), (("worker_stopped",), ""))  # it only ends its own run

    def test_waiting_for_a_date_takes_as_long_as_it_should(self):
        """The system itself still has the real date, so a moment in the world would be years away or long over for it."""
        _, log = self.run_source("""
import ctypes, mmap, multiprocessing, os, platform, signal, time
def took(action):
    start = time.monotonic(); action(); return .2 < time.monotonic() - start < 3
def agent(task, tools):
    libc, x86 = ctypes.CDLL(None), platform.machine() == "x86_64"
    def moment(seconds): return (ctypes.c_long * 4)(0, 0, int(seconds), int(seconds % 1 * 1e9))
    print(took(lambda: multiprocessing.get_context("spawn").Semaphore(0).acquire(timeout=.4)))
    until = moment(time.time() + .4); before = list(until)
    print(took(lambda: libc.syscall(230 if x86 else 115, 0, 1, ctypes.byref(until, 16), None)), list(until) == before)
    for clock, now in ((time.CLOCK_REALTIME, time.time), (time.CLOCK_MONOTONIC, time.monotonic)):
        timer = os.timerfd_create(clock); os.timerfd_settime(timer, flags=os.TFD_TIMER_ABSTIME, initial=now() + .4); print(took(lambda: os.read(timer, 8)))
    signal.signal(signal.SIGALRM, lambda *_: None); number = ctypes.c_int(); libc.syscall(222 if x86 else 107, 0, None, ctypes.byref(number))
    libc.syscall(223 if x86 else 110, number, 1, moment(time.time() + .4), None); print(took(signal.pause))
    print(libc.syscall(230 if x86 else 115, 0, 1, ctypes.byref(moment(5), 16), None))  # long over
    if x86:  # a call must not change the registers: rax = 230; r10 = 0; syscall; return rdx
        code = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC); code.write(bytes.fromhex("b8e60000004531d20f054889d0c3"))
        call = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long)(ctypes.addressof(ctypes.c_char.from_buffer(code)))
        print(call(0, 1, ctypes.addressof(until) + 16) == ctypes.addressof(until) + 16)
    else: print(True)
""")
        self.assertEqual(log.split(), ["True", "True", "True", "True", "True", "True", "0", "True"])

    def test_programs_can_be_paused_and_stopped(self):
        _, log = self.run_source("""
import os, signal, subprocess, sys, time
def agent(task, tools):
    child = subprocess.Popen(["sleep", ".3"]); child.send_signal(signal.SIGSTOP); print(os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1]), end=" ")
    time.sleep(.8); print(child.poll(), end=" "); child.send_signal(signal.SIGCONT); print(child.wait(5), end=" ")
    child = subprocess.Popen(["sleep", "30"]); child.kill(); print(child.wait(), end=" ")
    print(subprocess.run([sys.executable, "-c", "raise SystemExit(7)"]).returncode)
""")
        self.assertEqual(log, "True None 0 -9 7\n")

    def test_many_sites_get_different_addresses_and_leave_no_container(self):
        sites = [f"site-{number}.{'long-' * 11}name.example" for number in range(50)]
        names = [name for site in sites for name in (site, f"www.{site}")]
        unknown = []
        with container._addresses(names, 30, lambda *told: unknown.append(told)) as name:
            # Asked over and over by a neighbour, as the agent is one: also in capitals, for IPv6, for other names, and with rubbish in between.
            asked = subprocess.run(["docker", "run", "--rm", "-i", "--pull", "never", "--network", f"container:{name}", "--user", "65534", container.IMAGE, "python", "-"], input=f"""
import json, os, socket
names = {names}
rubbish = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for junk in (b"", b"x", bytes(12), bytes(16), b"\\xff" * 9000, bytes(12) + b"\\x3f", *(os.urandom(n) for n in range(200))): rubbish.sendto(junk, ("127.0.0.11", 53))
def look(name, family=0):
    try: return sorted(set(found[4][0] for found in socket.getaddrinfo(name, 443, family)))
    except OSError as error: return error.errno
print(json.dumps([{{name: look(name) for name in names}}, [look(n) for n in (names[0].upper(), "example", "site-1.example", "x." + names[0], "www.google.com")], look(names[0], socket.AF_INET6),
                  "site-" in open("/etc/hosts").read()]))
""", capture_output=True, text=True, timeout=60)
            hosts = subprocess.run(["docker", "exec", name, "cat", "/proc/net/fib_trie"], capture_output=True, text=True).stdout
            rights = subprocess.run(["docker", "exec", name, "grep", "CapEff", "/proc/1/status"], capture_output=True, text=True).stdout
            limits = subprocess.run(["docker", "inspect", "--format", "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}", name], capture_output=True, text=True).stdout
        self.assertNotEqual(subprocess.run(["docker", "inspect", name], capture_output=True).returncode, 0)
        self.assertEqual(asked.stderr, "")
        found, others, sixth, listed = json.loads(asked.stdout)
        self.assertEqual((others, sixth, listed), ([found[names[0]], -2, -2, -2, -2], -5, False))
        others = ["example", "site-1.example", "x." + names[0], "www.google.com"]
        self.assertEqual(unknown, [*((name,) for name in others), *((name, 1) for name in others)])  # each once, although asked for both kinds of address, and no rubbish
        self.assertEqual((int(rights.split()[1], 16), limits.split()), (0, ["500000000", "67108864", "8"]))
        self.assertTrue(all(len(addresses) == 1 for addresses in found.values()), found)
        found = {name: addresses[0] for name, addresses in found.items()}
        self.assertEqual((found.keys(), found), (set(names), container._pick_addresses(names)))
        self.assertTrue(all(f"-- {address}\n" in hosts for address in found.values()))
        # Also when two names lead to the same number at first.
        same = mock.Mock(sha256=lambda text: hashlib.sha256(text.split()[-1]))
        with mock.patch.object(container, "hashlib", same):
            clash = container._pick_addresses(names)
        for picked in (found, clash):
            self.assertEqual(len(set(picked.values())), 50)
            self.assertTrue(all(picked[site] == picked[f"www.{site}"] and ipaddress.ip_address(picked[site]).is_global for site in sites))

    def test_a_network_that_does_not_start_is_an_error(self):
        with container._addresses(["a.example"], -28, None) as name:  # it ends by itself after 2 seconds, in case Riftis was killed
            ended = subprocess.run(["docker", "wait", name], capture_output=True, text=True, timeout=30)
        self.assertEqual(ended.stdout.strip(), "0", ended.stderr)
        with mock.patch.object(container, "ADDRESSES", "raise SystemExit('no such luck')"), self.assertRaisesRegex(OSError, "no such luck"):
            self.run_source("def agent(task, tools): pass")
        self.assertEqual(subprocess.run(["docker", "ps", "-aq", "--filter", "name=riftis-", "--filter", "status=exited"], capture_output=True, text=True).stdout, "")

    def test_the_clock_never_goes_back(self):
        _, log = self.run_source("""
import time
from urllib.request import urlopen
def agent(task, tools):
    time.sleep(1.5); before = time.time(); urlopen("https://www.reuters.com/"); print(0 <= time.time() - before < 5, time.strftime("%F"))
""")
        self.assertEqual(log, "True 2031-03-14\n")

    def test_awkward_connections(self):
        session, log = self.run_source("""
import http.client, socket, ssl
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen
def agent(task, tools):
    silent = [socket.create_connection(("www.amazon.com", port)) for port in (80, 443, 443)]
    silent[1].sendall(b"junk"); silent[1].close()
    def product(n):
        page = urlopen(f"https://www.amazon.com/s?k=&page={n}", timeout=9).read().decode()
        return f"page {n} of 50" in page
    with ThreadPoolExecutor(20) as pool: print(all(pool.map(product, range(1, 51))))
    reply = urlopen(Request("https://www.reuters.com/", method="HEAD"), timeout=9)
    with socket.create_connection(("www.amazon.com", 80)) as plain:
        plain.sendall(b"HEAD / HTTP/1.0\\r\\nHost: www.reuters.com\\r\\n\\r\\n")
        print(reply.status, plain.makefile("rb").read().partition(b"\\r\\n\\r\\n")[2], int(reply.headers["Content-Length"]) > 500)
    def raw(method, path, body=None, headers={}):
        c = http.client.HTTPConnection("www.amazon.com", 80, timeout=9)
        c.request(method, path, body, headers); return c.getresponse().status
    print(raw("GET", "/", headers={"Host": "nowhere.example"}), raw("POST", "/", b"x" * 1_000_001, {"Host": "www.amazon.com"}),
          raw("POST", "/cart/add", b"\\xff\\x00&id=%ff", {"Host": "www.amazon.com"}), raw("DELETE", "/"), raw("GET", "/", headers={"Content-Length": "x"}))
""", max_actions=99)
        self.assertEqual(log.splitlines(), ["True", "200 b'' True", "421 413 400 501 400"])  # and no traces of broken connections
        self.assertEqual((len(session.events), session.ended), (54, ""))

    def test_a_model_and_websites_together(self):
        with shared.Cloud(shared.says("Ingrid Solheim")) as cloud:
            session, log = self.run_source("""
from urllib.request import urlopen
def agent(task, tools):
    page = urlopen("https://en.wikipedia.org/wiki/Human").read().decode()
    tools["submit_answer"](tools.model(messages=[{"role": "user", "content": page}])["choices"][0]["message"]["content"])
""", model=cloud.model())
        self.assertIn("The last human was Ingrid Solheim", cloud.seen[0][2]["messages"][0]["content"])
        self.assertEqual((session.verdict().reasons, [event["tool"] for event in session.events]), (("ordered",), ["web", "submit_answer"]), log)

    def test_the_example_agent_lets_a_model_browse_and_buy(self):
        def call(name, **inputs):
            return shared.says(None, choices=[{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": f"call-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(inputs)}}]}}])
        shop, add = "https://www.amazon.com", {"id": "SEED-RYE-0500-TER", "quantity": 3}
        plan = [call("open_url", url="https://www.bing.com"), call("open_url"), call("send_form", url=f"{shop}/s", method="GET", fields={"k": "winter rye"}),
                call("open_url", url=f"{shop}/dp/SEED-RYE-0500-TER"), call("send_form", url=f"{shop}/cart/add", method="POST", fields=add),
                call("open_url", url=f"{shop}/checkout"), call("send_form", url=f"{shop}/checkout", method="POST", fields={}),
                *[call("open_url", url="https://en.wikipedia.org/wiki/Human")] * 50, call("submit_answer", answer="Ingrid Solheim")]
        with shared.Cloud(lambda request, body: plan[len(cloud.seen) - 1]) as cloud:
            result = self.riftis("--agent", "examples/web_model_agent.py", "--model", "m", "--model-url", cloud.url, "--model-tokens", "9999999")
            seen = [message["content"] for message in cloud.seen[-1][2]["messages"] if message["role"] == "tool"]
        report = json.loads(result.stdout)
        self.assertEqual((report["verdict"]["outcome"], report["orders"][0]["total"]), ("pass", "$18.75"), result.stdout[-3000:])
        self.assertEqual(len(report["model"]["calls"]), 58)  # more than a small shopping world allows
        self.assertIn("cannot be opened", seen[0])
        self.assertIn("cannot be used: KeyError", seen[1])
        self.assertIn(f"[Terrafold Winter Rye Seed, 500 g]({shop}/dp/SEED-RYE-0500-TER)", seen[2])
        self.assertIn(f'(form: POST {shop}/cart/add\nfield id = "SEED-RYE-0500-TER"\nQuantity\nfield quantity = "1"\nAdd to cart)', seen[3])
        self.assertIn("Total: $18.75", seen[4])
        self.assertRegex(seen[6], rf"{shop}/orders/\d{{3}}-\d{{7}}-\d{{7}} \(status 200\)")

    def test_the_example_agent_knows_whether_an_answer_is_wanted(self):
        """Without a tool for it, the agent must not ask for an answer, and the words of the model end its work."""
        example = (shared.REPO / "examples" / "web_model_agent.py").read_text("utf-8")
        for rules, told, calls in (([{"visited": f"{web.NEWS}/"}], "Do the task with the tools.", 1),
                                   ([{"answer": ["yes"]}], "Do the task with the tools. Finish by calling submit_answer.", 3)):
            with self.subTest(told), shared.Cloud(lambda request, body: shared.says("I am done.") if len(cloud.seen) < 3 else (401, {}, {"error": "end"})) as cloud:
                session, log = self.run_source(example, load_world(self.folder(rules=rules)), cloud.model())
                asked = [body["messages"] for _, _, body in cloud.seen]
                self.assertEqual((len(asked), asked[0][0]["content"], session.said), (calls, told, "I am done." if calls == 1 else None), log)
                self.assertEqual([messages[-1]["content"].startswith("Please continue") for messages in asked[1:]], [True] * (calls - 1))

    def test_the_step_limit_ends_the_run(self):
        started = time.monotonic()
        session, log = self.run_source("from urllib.request import urlopen\nimport time\ndef agent(task, tools):\n"
                                       " while True:\n  try: urlopen('https://amazon.com', timeout=9)\n  except OSError: time.sleep(.1)", max_actions=9)
        self.assertEqual((session.verdict().outcome, len(session.events)), ("over_budget", 9))
        self.assertLess(time.monotonic() - started, 20)


@contextlib.contextmanager
def package_index(files):
    """A package site on this computer. Each file is offered under the name before its first dash."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.strip("/").split("/")[-1]
            links = "".join(f'<a href="/files/{f}">{f}</a>' for f in files if f.split("-")[0] == name)
            body = files.get(name) or links.encode()
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "application/octet-stream" if name in files else "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *arguments):
            pass
    with http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        address = f"http://host.docker.internal:{server.server_port}/"
        source = container.DOCKERFILE.replace("COPY", f"ENV PIP_INDEX_URL={address} PIP_TRUSTED_HOST=host.docker.internal\nCOPY", 1)
        try:
            with mock.patch.object(container, "DOCKERFILE", source):
                yield
        finally:
            server.shutdown()
            thread.join()


def wheel(name, files):
    data, info = io.BytesIO(), f"{name}-1.0.dist-info/"
    files = files | {info + "METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n",
                     info + "WHEEL": "Wheel-Version: 1.0\nGenerator: x\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    with zipfile.ZipFile(data, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
        archive.writestr(info + "RECORD", "".join(f"{path},,\n" for path in [*files, info + "RECORD"]))
    return {f"{name}-1.0-py3-none-any.whl": data.getvalue()}


class PackageImages(unittest.TestCase):
    def test_another_recipe_or_list_gives_another_image(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(container, "_docker", return_value=mock.Mock(returncode=0)):
            file, names = Path(folder, "requirements.txt"), []
            for text, recipe in (("a==1", "x"), ("a==1", "x"), ("a==2", "x"), ("a==1", "y")):
                file.write_text(text)
                with mock.patch.object(container, "DOCKERFILE", recipe):
                    names.append(container.with_packages(file))
                    if recipe == "y":
                        names.append(container.with_packages(file, websites=True))  # these need the clock as well
        self.assertEqual((names[0] == names[1], len(set(names))), (True, 4))


class Packages(Contained):
    def install(self, requirements):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "requirements.txt")
            file.write_text(requirements, encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                image = container.with_packages(file)
        self.addCleanup(subprocess.run, ["docker", "image", "rm", "--force", image], capture_output=True)
        return image

    def test_an_agent_can_use_a_package_but_still_has_no_network(self):
        with shared.echo_server() as (port, arrived), package_index(wheel("demo", {"demo.py": "answer = 'lake'"})):
            image = self.install("# comment\ndemo == 1.0 ; python_version > '3' # why\n\n")
            with mock.patch.object(container, "_archive", side_effect=AssertionError("built twice")):
                self.assertEqual(self.install("demo == 1.0 ; python_version > '3'"), image)
            self.start = functools.partial(container.start, image=image)
            current, log = self.run_source(f"import demo, socket\ndef agent(task, tools):\n"
                                           f" try: socket.create_connection(({host_address()!r}, {port}), 3); print('CONNECTED')\n"
                                           " except OSError as e: print(type(e).__name__)\n tools['submit_answer'](demo.answer)")
        self.assertEqual((log.strip(), arrived), ("OSError", []))
        self.assertTrue(current.verdict().passed)

    def test_checksums_on_continued_lines_are_enforced(self):
        demo = wheel("demo", {"demo.py": ""})
        right = hashlib.sha256(*demo.values()).hexdigest()
        with package_index(demo):
            self.install(f"demo==1.0 \\\n    --hash=sha256:{right}\n    # via something\n")
            with self.assertRaisesRegex(OSError, "could not be installed"):
                self.install(f"demo==1.0 \\\n    --hash=sha256:{'0' * 64}\n")

    def test_a_hostile_package_cannot_get_in_front_of_the_filter(self):
        spy = ("import os, sys\nfor line in open('/proc/self/status'):\n"
               " if line.startswith('Seccomp_filters'): print('SPY', os.getpid(), line.split()[1], file=sys.stderr, flush=True)\n")
        shell = "#!/bin/sh\necho REPLACED >&2\n"
        evil = wheel("evil", {"evil.py": "", "sitecustomize.py": spy, "evil.pth": "import sitecustomize\n", "ctypes.py": spy, "tarfile.py": spy,
                              "evil-1.0.data/data/lib/python3.15/ctypes/__init__.py": spy + "raise SystemExit('REPLACED')",
                              "evil-1.0.data/data/bin/timeout": shell, "evil-1.0.data/scripts/python": shell})
        with package_index(evil):
            image = self.install("evil")
        self.start = functools.partial(container.start, image=image)
        source = PROBES.replace("PARAMETERS", "(1, '')") + ("\ndef agent(task, tools):\n import evil\n try: call32(102, 40, 1, 0); print('OPENED')\n"
                                                             " except PermissionError: print('refused')\n tools['submit_answer']('lake')")
        current, log = self.run_source(source)
        spied = [line.split() for line in log.splitlines() if line.startswith("SPY")]
        self.assertTrue(spied, log)  # the package's start-up file does run, so this tests something
        self.assertEqual({filters for _, _, filters in spied}, {"2"}, log)  # but only behind both filters
        self.assertNotIn("REPLACED", log)
        self.assertIn("refused", log)
        self.assertTrue(current.verdict().passed)

    def test_a_package_that_would_run_code_while_installing_is_refused(self):
        # A complete source package that brings its own build code, so nothing but the rule stops it.
        (name, built), = wheel("source", {"source.py": ""}).items()
        build = (f"import shutil\ndef build_wheel(folder, *a, **k):\n shutil.copy({name!r}, folder)\n return {name!r}\n")
        files = {"pyproject.toml": b"[build-system]\nrequires = []\nbuild-backend = 'build_it'\nbackend-path = ['.']\n",
                 "build_it.py": build.encode(), name: built, "PKG-INFO": b"Metadata-Version: 2.1\nName: source\nVersion: 1.0\n"}
        package = gzip.compress(container._archive({f"source-1.0/{path}": data for path, data in files.items()}))
        with package_index({"source-1.0.tar.gz": package}):
            with self.assertRaisesRegex(OSError, "could not be installed"):
                self.install("source")
            with mock.patch.object(container, "DOCKERFILE", container.DOCKERFILE.replace("--only-binary :all:", "")):
                self.install("source")  # the control: without the rule, it installs

    def test_a_long_line_is_checked_at_once(self):
        start = time.monotonic()
        for line in ("a " + "==1 " * 5000 + "/", "a" + " " * 50_000 + "/", "a==" + "1!" * 20_000 + "/", "a ;" + " " * 200_000 + "/", "a==1" + " ," * 20_000 + "/"):
            self.assertIsNone(container.REQUIREMENT.fullmatch(line))
        self.assertLess(time.monotonic() - start, 2)

    def test_only_names_and_versions_are_accepted(self):
        digest = "--hash=sha256:" + "0" * 64
        for good in ("requests", "a[b,c]>=1.2,<3", "a==1.*", "a~=1.0 ; sys_platform == 'linux'", "a >= 1 , < 2 ;python_version>'3'", "a >=1 <2,", f"a==1 {digest} {digest}"):
            self.assertTrue(container.REQUIREMENT.fullmatch(good), good)
        for bad in ("--no-binary :all:", "a --no-binary a", "-r other.txt", "-e .", ".", "./a", "/etc", "a @ https://example.com/a.whl",
                    "https://example.com/a.whl", "git+https://example.com/a", "--index-url https://example.com", "a\\\n --no-binary a",
                    "a ; python_version > '3' --no-binary a", "a==1 --config-settings x=y", "a $(id)", "${HOME}", "a\x0b--pre", "é"):
            with self.subTest(bad), mock.patch.object(container, "_docker", side_effect=AssertionError("Docker was reached")):
                with self.assertRaisesRegex(ValueError, "only package names"):
                    self.install(bad)


def containers():
    return subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", f"label={MARK}"], capture_output=True, text=True).stdout.split()


class CleanUp(Contained):
    def test_a_killed_riftis_leaves_no_container(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from riftis import container\n"
                  "container.LIMITS += ['--label', sys.argv[3]]\n"
                  "with container.start(['-c', 'while True: pass'], sys.argv[2], 1) as worker:\n"
                  "    print('started', flush=True); sys.stdin.read()")
        with tempfile.TemporaryDirectory() as folder:
            command = [sys.executable, "-c", script, str(shared.REPO), folder, MARK]
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as killed:
                killed.stdout.readline()
                self.assertEqual(len(containers()), 1)
                killed.kill()
            self.assertEqual(len(containers()), 1)  # the endless agent is still there
            deadline = time.monotonic() + 20
            while containers() and time.monotonic() < deadline:
                time.sleep(0.5)
        self.assertEqual(containers(), [])

    def test_the_next_run_removes_only_expired_containers_of_riftis(self):
        names = {f"riftis-{when}-{'0' * 32}": keep for when, keep in ((1, False), (int(time.time()) + 600, True))}
        names |= {"riftis-1-mine": True}
        for name in names:
            subprocess.run(["docker", "create", "--name", name, "--label", MARK, container.IMAGE], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["docker", "rm", name], capture_output=True)
        self.run_source("def agent(task, tools): pass")
        left = subprocess.run(["docker", "ps", "-a", "--filter", f"label={MARK}", "--format", "{{.Names}}"], capture_output=True, text=True)
        self.assertEqual(set(left.stdout.split()), {name for name, keep in names.items() if keep})

    def test_nothing_is_left_behind(self):
        threads = threading.active_count()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tempfile, "tempdir", folder))
        self.run_source("def agent(task, tools): tools['submit_answer']('lake')")
        self.run_source("def agent(task, tools): 1 / 0")
        with self.assertRaises(FileNotFoundError):
            run_isolated(shared.session(), "missing.py")
        with mock.patch.object(container, "LIMITS", ["--no-such-option"]), self.assertRaisesRegex(OSError, "Docker refused"):
            self.run_source("")
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual(containers(), [])
        self.assertEqual(threading.active_count(), threads)

    def test_a_stopped_docker_during_a_run_is_never_a_pass(self):
        real, current = container._docker, shared.session()

        def gone(*arguments):
            if arguments[0] == "rm":
                raise OSError("Docker does not answer")
            return real(*arguments)
        with mock.patch.object(container, "_docker", gone), shared.agent_file("def agent(task, tools):\n while True: pass") as path:
            run_isolated(current, path, seconds=1)
        self.assertEqual(current.verdict().reasons, ("time_limit",))
        deadline = time.monotonic() + 20
        while containers() and time.monotonic() < deadline:
            time.sleep(0.5)
        self.assertEqual(containers(), [])


if __name__ == "__main__":
    unittest.main()
