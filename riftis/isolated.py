"""Run an agent file in the sandbox. Riftis keeps the world, the facts and the score on this side."""
import functools
import json
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import container
from .model import WAITS, BudgetSpent, ModelFailed, TimeUp

MAX_LINE = 1024 * 1024  # every model request repeats the whole conversation
MAX_LOG = 64 * 1024


def run_isolated(session, agent_file, function="agent", seconds=60, start=container.start, model=None):
    """Let `function(task, tools)` from one Python file act in this session. Returns what it printed.

    `start` picks the sandbox: `container.start` or `sandbox.start` (Windows only).
    `model` is the `Model` that the agent may use, if any.
    """
    if session.hosts:
        start = functools.partial(start, hosts=session.hosts, missed=session.missed)
    with tempfile.TemporaryDirectory(prefix="riftis-") as folder:
        shutil.copy(Path(__file__).with_name("worker.py"), folder)
        shutil.copy(agent_file, Path(folder) / "agent.py")
        log, late = bytearray(), threading.Event()
        with start(["worker.py", function], folder, seconds) as worker:
            reader = threading.Thread(target=_collect, args=(worker.stderr, log))
            reader.start()
            timer = threading.Timer(seconds, lambda: (late.set(), worker.kill()))
            timer.start()
            try:
                problem = _serve(session, worker, model, time.monotonic() + seconds, late)
            finally:
                timer.cancel()
                worker.kill()
                reader.join()
                timer.join()
    if problem:
        session.invalidate("time_limit" if late.is_set() else problem)
    return log.decode("utf-8", "replace")


def _serve(session, worker, model, deadline, late):
    """Answer tool calls until the run ends. Returns the reason if the run broke, otherwise None."""
    if not _send(worker, {"task": session.task, "tools": list(session.tools()), "model": model is not None,
                          "hosts": list(session.hosts), "definitions": session.definitions()} | session.clock()):
        return "worker_stopped"
    while not session.ended:
        try:
            line = worker.stdout.readline(MAX_LINE)  # a longer line is cut, which breaks it
        except OSError:
            line = b""
        if not line or late.is_set():  # stopping the sandbox takes a moment, in which the agent can still write
            return "worker_stopped"
        # Everything from the worker is untrusted, including text that is not valid JSON at all.
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            message = None
        match message:
            case {"tool": str(tool), "args": list(args), "kwargs": dict(kwargs)}:
                reply = session.call(tool, *args, **kwargs) | session.clock()
                if not session.ended and not _send(worker, reply):
                    return "worker_stopped"
            case {"web": str(method), "url": str(url), "body": str(body)} if session.hosts:
                reply = session.request(method, url, body) | session.clock()
                if not session.ended and not _send(worker, reply):
                    return "worker_stopped"
            case {"model": str(path), "body": dict(body)} if model:
                try:
                    status, reply = model.call(path, body, deadline - time.monotonic(), len(session.events), WAITS)
                except BudgetSpent:
                    session.ended = "over_budget"
                    return None
                except ModelFailed:
                    return "model_failed"
                except TimeUp:
                    return "time_limit"
                if not _send(worker, {"status": status, "body": reply}):
                    return "worker_stopped"
            case {"end": "finished", "said": str() | None as said}:
                session.said = said
                return None
            case {"end": "agent_crashed"}:
                return "agent_crashed"
            case _:
                return "bad_message"
    return None


def _send(worker, message):
    data = memoryview(json.dumps(message).encode() + b"\n")
    try:
        while data:
            data = data[worker.stdin.write(data):]
        return True
    except OSError:
        return False


def _collect(stream, log):
    """Keep the first part of what the agent prints and discard the rest, so it can never block or fill memory."""
    while chunk := stream.read1(8192):
        log += chunk[:MAX_LOG - len(log)]
