"""Start one Python process in a throwaway Linux container that shows nothing of this computer except its processor.

No folder is shared with the container, because Linux would show the agent its full path on this computer.
The files go in through the pipe instead.
"""
import contextlib
import hashlib
import io
import itertools
import re
import subprocess
import tarfile
import threading
import time
import uuid
from pathlib import Path

# Pinned, so that every run gets exactly the same environment.
IMAGE = "python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f"
# Without the DNS options, Docker would show the agent the name servers and domains of this network.
NETWORK = ["--network", "none", "--dns", "127.0.0.11", "--dns-search", ".", "--hostname", "server"]
LIMITS = ["--read-only", "--tmpfs", "/work:size=64m,mode=1777", "--workdir", "/work",
          "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
          "--security-opt", "seccomp=builtin", "--memory", "512m", "--memory-swap", "512m", "--cpus", "2",
          "--pids-limit", "64", "--env", "HOME=/work", "--log-driver", "none"]  # a log could fill the disk

# Every program in a world of websites sees the date of that world, because clock.c starts and watches them all. It is
# compiled once, without a network, by the compiler from the Debian snapshot that the image names itself.
CLOCK_DOCKERFILE = f"""FROM {IMAGE} AS build
RUN sed -i '/^URIs:/d; s/^# http:/URIs: http:/' /etc/apt/sources.list.d/debian.sources \\
    && apt-get update -o Acquire::Check-Valid-Until=false && apt-get install -y --no-install-recommends gcc libc6-dev
COPY clock.c /
RUN --network=none gcc -O2 -fwrapv -Wall -Wextra -Werror -o /init /clock.c
FROM {IMAGE}
COPY --from=build /init /sbin/init
"""

# Each website gets an address of its own, as on the real web, and a small name server knows them. It answers where Docker's
# own does, so the agent finds no list of the sites. Only this small container may set addresses, and it gives up that right
# before it reads anything. The agent's container joins its network, which leads nowhere, and cannot change it.
ADDRESSES = r"""
import collections, ctypes, fcntl, os, re, select, signal, socket, struct, sys
seconds, *pairs = sys.argv[1:]
names = dict(pair.split("=") for pair in pairs)
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as any_socket:
    for number, address in enumerate(dict.fromkeys(names.values())):
        for request, value in ((0x8916, socket.inet_aton(address)), (0x891C, b"\xff" * 4)):  # the address and its netmask
            fcntl.ioctl(any_socket, request, struct.pack("16sHH4s8x", f"lo:{number}".encode(), socket.AF_INET, 0, value))
server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
server.bind(("127.0.0.11", 53))
if ctypes.CDLL(None).capset(struct.pack("Ii", 0x20080522, 0), bytes(24)):
    sys.exit("the right to set addresses could not be given up")
signal.signal(signal.SIGALRM, lambda *_: os._exit(0))  # without this, the first process of a container ignores the alarm
signal.alarm(int(seconds))
print("ready", flush=True)
own, unknown = socket.gethostname(), {}
while True:
    if server not in select.select([server, 0], [], [])[0]:
        if os.read(0, 1):
            continue  # a sign that came too late
        break  # Riftis has closed the pipe, because the run is over
    asked, client = server.recvfrom(512)
    place, labels = 12, []
    while place < len(asked) and asked[place]:
        labels.append(asked[place + 1:place + 1 + asked[place]])
        place += 1 + asked[place]
    kind = asked[place + 1:place + 5]
    if len(kind) < 4:
        continue
    name = b".".join(labels).decode("latin-1").lower()
    address = names.get(name)
    # There are only IPv4 addresses, each good for 5 minutes. Any other name does not exist.
    found = b"\xc0\x0c\0\1\0\1\0\0\1\x2c\0\4" + socket.inet_aton(address) if address and kind == b"\0\1\0\1" else b""
    # Riftis hears which sites were looked for in vain. The agent can send anything, so only real names count, and only the first 50 are kept.
    # Every Python web server asks for the name of the container itself, also the one that shows the sites.
    if not address and name != own and kind in (b"\0\1\0\1", b"\0\x1c\0\1") and len(name) < 254 and re.fullmatch(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*", name):
        if name not in unknown and len(unknown) < 50:
            unknown[name] = collections.Counter()
            # The agent gets its answer only after Riftis has noted the step, so it cannot be a step further already.
            print("first", name, flush=True)
            if select.select([0], [], [], 1)[0]:
                os.read(0, 1)
        unknown.setdefault(name if name in unknown else "", collections.Counter())[kind] += 1
    server.sendto(asked[:2] + (b"\x81\x80" if address else b"\x81\x83") + struct.pack(">4H", 1, bool(found), 0, 0) + asked[12:place + 5] + found, client)
for name, kinds in unknown.items():
    print("often", max(kinds.values()), name, flush=True)  # most programs ask for both kinds of address at once, and that is one time
"""

# Packages are installed before the run, while there is a network but no agent. Only ready-made packages are allowed,
# because the others run their own code during the installation. They get a folder of their own, so that none of them
# can replace a part of Python.
DOCKERFILE = """COPY requirements.txt /requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action ignore --only-binary :all: \\
    --target /packages --requirement /requirements.txt \\
    && python -c "import site; open(site.getsitepackages()[0] + '/packages.pth', 'w').write('/packages')"
"""
FIRST = (23, 34, 52, 104, 151, 185)  # where the addresses of many real websites begin

# A name, versions, a condition and checksums. Options, links and paths could switch the rules above off.
# The `*+` never gives anything back, so a long line cannot take long.
REQUIREMENT = re.compile(r"[A-Z0-9][\w.-]*(\[[\w., -]*\])?(\s*(===|[=<>!~]=|[<>])\s*[\w.*+!-]+(\s*,)?)*(\s*;[\w\s.'\"<>=!~()]*+)?"
                         r"(\s*+(?<=\s)--hash=sha256:[0-9a-f]{64})*", re.ASCII | re.IGNORECASE)

# Docker's own filter misses one 32-bit call that opens a channel (VSOCK) to the machine that runs the containers.
# So before the agent exists, this adds a filter that allows only ordinary 64-bit calls. Nothing can remove it later.
BOOT = r"""
import ctypes, io, os, struct, sys, tarfile
rules = struct.pack("<" + "HBBI" * 5, 0x20, 0, 0, 4,       # load the architecture of the call
                    0x15, 2, 0, 0xC000003E,           # is it 64-bit x86? Then go to the last rule
                    0x15, 1, 0, 0xC00000B7,           # or 64-bit ARM?
                    6, 0, 0, 0x50001,                 # no: "operation not permitted"
                    6, 0, 0, 0x7FFF0000)              # yes: allow, if Docker's filter does too
buffer = ctypes.create_string_buffer(rules, len(rules))
program = ctypes.create_string_buffer(struct.pack("@HP", 5, ctypes.addressof(buffer)))
if ctypes.CDLL(None).prctl(22, ctypes.c_ulong(2), program, ctypes.c_ulong(0), ctypes.c_ulong(0)):
    sys.exit("the system call filter was refused")
seconds, size, *arguments = sys.argv[1:]
files = b""
while len(files) < int(size):
    files += os.read(0, int(size) - len(files)) or sys.exit("the files did not arrive")
tarfile.open(fileobj=io.BytesIO(files)).extractall(filter="data")
# Docker passes on the proxy settings of this computer, which can hold a password.
known = {name: os.environ[name] for name in ("HOME", "HOSTNAME", "LANG", "PATH", "PYTHON_SHA256", "PYTHON_VERSION") if name in os.environ}
clock = ["/sbin/init"] * os.path.exists("/sbin/init")  # only the image for worlds of websites has it
os.execvpe("timeout", ["timeout", "-s", "KILL", seconds, *clock, sys.executable, "-I", "-B", "-X", "utf8", *arguments], known)
"""


class Worker:
    """A running container and the three pipes that connect it to Riftis."""

    def __init__(self, name, client):
        self._name, self._client = name, client
        self.stdin, self.stdout, self.stderr = client.stdin, io.BufferedReader(client.stdout), io.BufferedReader(client.stderr)

    def kill(self):
        # Docker cannot finish removing the container while output is still waiting to be read.
        drain = threading.Thread(target=self._discard_output)
        drain.start()
        try:
            _docker("rm", "--force", self._name)  # it may be gone already
            self._client.wait(2)  # it still has to pass on the last output
        except (OSError, subprocess.TimeoutExpired):
            self._client.kill()  # Docker does not answer; the container ends at its own time limit
        drain.join()

    def _discard_output(self):
        with contextlib.suppress(OSError, ValueError):  # already closed
            while self.stdout.read1(65536):
                pass


def with_clock():
    """An image in which the date can be set. It is made once and then reused."""
    source = Path(__file__).with_name("clock.c").read_text(encoding="utf-8").encode()  # with the same line ends everywhere
    return _build("riftis-clock", CLOCK_DOCKERFILE, {"clock.c": source}, "the clock of the world could not be installed")


def with_packages(file, websites=False):
    """Install the packages listed in this requirements file. Returns an image for `start`, and reuses it next time."""
    text = re.sub(r"\\\r?\n", " ", Path(file).read_text(encoding="utf-8"))  # join continued lines
    lines = [line for line in (re.sub(r"(^|\s)#.*", "", line).strip() for line in text.splitlines()) if line]
    for line in lines:
        if not REQUIREMENT.fullmatch(line):
            raise ValueError(f"only package names and versions are allowed in {file}, not {line[:100]!r}")
    return _build("riftis-packages", f"FROM {with_clock() if websites else IMAGE}\n{DOCKERFILE}",
                  {"requirements.txt": ("\n".join(lines) + "\n").encode()}, f"the packages in {file} could not be installed")


def _build(name, dockerfile, files, problem):
    """The image that this Dockerfile makes. The tag names the content, so it is built only once."""
    image = f"{name}:{hashlib.sha256(dockerfile.encode() + b''.join(files.values())).hexdigest()[:32]}"
    _get_image()
    if _docker("image", "inspect", image).returncode:
        context = _archive({"Dockerfile": dockerfile.encode()} | files)
        # Docker shows its progress, and pip's reason if a package cannot be installed.
        if subprocess.run(["docker", "build", "--tag", image, "-"], input=context, stdout=subprocess.DEVNULL).returncode:
            raise OSError(problem)
    return image


@contextlib.contextmanager
def start(arguments, folder, seconds, image=None, hosts=(), missed=None):
    """Run Python with these arguments on a copy of the files in `folder`. It ends by itself soon after `seconds`.

    `hosts` are the names of the websites that the process itself answers for, each on its own address.
    `missed(site)` hears of the first 50 other sites that it looks for, each before the process gets its answer. At the end
    `missed(site, times)` hears how often it did that, and `missed("", times)` how often it looked for still others.
    """
    image = image or (with_clock() if hosts else IMAGE)
    _get_image()
    _forget_dead_runs()
    files = _archive({file.name: file.read_bytes() for file in Path(folder).iterdir()})
    name = _new_name(seconds)
    # The limit inside the container only matters if Riftis is killed and cannot stop the container itself.
    # -S matters: without it, Python would run a package's own start-up file before the filter exists.
    with contextlib.ExitStack() as cleanup:
        network = ["--network", f"container:{cleanup.enter_context(_addresses(hosts, seconds, missed))}"] if hosts else NETWORK
        _checked("create", "--rm", "--interactive", "--pull", "never", "--name", name, *network, *LIMITS, image,
                 "python", "-I", "-S", "-c", BOOT, str(seconds + 5), str(len(files)), *arguments)
        client = cleanup.enter_context(subprocess.Popen(
            ["docker", "start", "--attach", "--interactive", name], bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        worker = Worker(name, client)
        cleanup.callback(worker.kill)
        try:
            rest = memoryview(files)
            while rest:
                rest = rest[worker.stdin.write(rest):]
        except OSError:
            raise OSError(f"the container did not start: {worker.stderr.read().decode(errors='replace')}") from None
        yield worker


def _pick_addresses(hosts):
    """An address for each of these names. It looks like one of the real web and is the same in every run."""
    found = {}
    for host in hosts:
        site = host.removeprefix("www.")  # both names of a site lead to the same address
        for attempt in itertools.count():
            first, *middle, last = hashlib.sha256(f"{site} {attempt}".encode()).digest()[:4]
            address = ".".join(map(str, (FIRST[first % len(FIRST)], *middle, last % 254 + 1)))
            if found.setdefault(address, site) == site:
                break
    addresses = {site: address for address, site in found.items()}
    return {host: addresses[host.removeprefix("www.")] for host in hosts}


@contextlib.contextmanager
def _addresses(hosts, seconds, missed):
    """A container without any way out in which each of these websites has its own address. Gives its name. `start` explains `missed`."""
    addresses, name = _pick_addresses(hosts), _new_name(seconds)
    with subprocess.Popen(
            ["docker", "run", "--rm", "--interactive", "--pull", "never", "--name", name, *NETWORK, "--read-only", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN",
             "--security-opt", "no-new-privileges", "--security-opt", "seccomp=builtin", "--memory", "64m", "--cpus", "0.5", "--pids-limit", "8", "--log-driver", "none",
             IMAGE, "python", "-I", "-S", "-c", ADDRESSES, str(seconds + 30), *(f"{host}={address}" for host, address in addresses.items())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as client:
        def listen():
            for line in client.stdout:
                match line.decode().rstrip("\n").split(" "):
                    case ["first", site]:
                        missed(site)
                        with contextlib.suppress(OSError, ValueError):  # it is ending, and then nobody waits for this
                            client.stdin.write(b"\n")
                            client.stdin.flush()
                    case ["often", times, site]:
                        missed(site, int(times))
        reader = threading.Thread(target=listen)
        try:
            if client.stdout.readline() != b"ready\n":
                raise OSError(f"the websites got no addresses: {client.stderr.read().decode(errors='replace')}")
            reader.start()
            yield name
        finally:
            with contextlib.suppress(OSError):
                client.stdin.close()  # then it says how often it was asked for each name, and ends
            with contextlib.suppress(subprocess.TimeoutExpired):
                client.wait(5)
            with contextlib.suppress(OSError):  # then it ends at its own time limit
                if client.poll() is None:
                    _docker("rm", "--force", name)
            client.kill()
            if reader.ident:
                reader.join()


def _new_name(seconds):
    return f"riftis-{int(time.time() + seconds) + 60}-{uuid.uuid4().hex}"


def _archive(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mtime = len(content), int(time.time())  # and not 1970
            archive.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def _forget_dead_runs():
    """Remove containers that are long past their time, because their Riftis was killed and the agent stopped the timer."""
    for name in _docker("ps", "--all", "--filter", "name=riftis-", "--format", "{{.Names}}").stdout.split():
        ours = re.fullmatch(r"riftis-(\d+)-[0-9a-f]{32}", name)
        if ours and int(ours[1]) < time.time():
            _docker("rm", "--force", name)


def _get_image():
    found = _docker("image", "inspect", IMAGE)
    if found.returncode and "no such image" in found.stderr.lower():
        # Docker Desktop stops its engine after a few idle minutes. Until something wakes it, it says this about every image.
        # Removing a container that does not exist wakes it. A download would too, but it takes longer and needs the internet.
        _docker("rm", "--force", _new_name(0))
        found = _docker("image", "inspect", IMAGE)
    if found.returncode and "no such image" in found.stderr.lower():
        # Once, before any agent runs. Docker shows its progress.
        if subprocess.run(["docker", "pull", IMAGE], stdout=subprocess.DEVNULL).returncode:
            raise OSError("Docker could not download the Python image")
    elif found.returncode:
        raise OSError(f"Docker is not ready. Start it, or use --sandbox windows. {found.stderr.strip()}")


def _checked(*arguments):
    result = _docker(*arguments)
    if result.returncode:
        raise OSError(f"Docker refused: {result.stderr.strip()}")


def _docker(*arguments):
    try:
        return subprocess.run(["docker", *arguments], capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    except FileNotFoundError:
        raise OSError("Docker is not installed. Install it, or use --sandbox windows.") from None
    except subprocess.TimeoutExpired:
        raise OSError("Docker does not answer") from None
