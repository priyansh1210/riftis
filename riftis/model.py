"""The only way from an agent to a language model. Riftis makes the calls, so the agent never sees the key or a network.

A cloud model can often search the web, open links or run code by itself. An agent could use that to get around the
simulated web, so only known fields with plain text and ordinary tools are passed on.
"""
import contextlib
import email.utils
import http.client
import json
import math
import queue
import re
import socket
import ssl
import threading
import time
from datetime import timezone
from urllib.parse import urlsplit

MAX_CALLS = 50
MAX_TOKENS = 100_000
OUTPUT_TOKENS = 8192  # for a request that sets no limit of its own
MAX_REPLY = 1024 * 1024
WAITS = (5, 30)  # seconds before each new try, if the service failed in a way that can pass
MAX_DEPTH = 20  # the report indents each level, so a deeply nested reply would grow a thousandfold in it
THIS_COMPUTER = {"127.0.0.1", "::1", "localhost"}
BOTH = {"messages", "tools", "tool_choice", "temperature", "top_p", "max_tokens"}
FIELDS = {
    "/v1/chat/completions": BOTH | {
        "max_completion_tokens", "parallel_tool_calls", "response_format", "seed", "stop", "presence_penalty",
        "frequency_penalty", "logit_bias", "logprobs", "top_logprobs", "reasoning_effort", "verbosity"},
    "/v1/messages": BOTH | {"system", "stop_sequences", "top_k", "thinking", "output_config", "cache_control"}}
ANSWER = {"/v1/chat/completions": "choices", "/v1/messages": "content"}
# What the openai and anthropic packages send. A service might act on any other field, such as an image address.
PARTS = {
    "text": {"text", "cache_control", "citations", "prompt_cache_breakpoint"}, "refusal": {"refusal"},
    "thinking": {"thinking", "signature"}, "redacted_thinking": {"data"},
    "tool_use": {"id", "name", "input", "cache_control", "caller", "toolset_name"},
    "tool_result": {"tool_use_id", "content", "is_error", "status", "cache_control", "toolset_name"}}
FUNCTION = {"name", "description", "parameters", "strict"}
TOOL = {"type", "name", "description", "input_schema", "cache_control", "strict", "defer_loading",
        "eager_input_streaming", "input_examples"}
TOOL_CALL = {"id", "type", "index", "function", "extra_content"}  # Google's service adds the last one
# Agents send whole replies back, so this includes what services add to them.
TEXTS = {"role", "name", "tool_call_id", "refusal", "reasoning", "reasoning_content"}
IN_MESSAGE = TEXTS | {"content", "tool_calls", "function_call", "annotations", "reasoning_details"}
REASONING = {"type", "id", "index", "format", "text", "summary", "data", "signature"}  # as OpenRouter returns it


class ModelFailed(Exception):
    """The model service did not work. That is not the agent's fault, so the run does not count."""


class Busy(ModelFailed):
    """The service may work again in a moment."""

    def __init__(self, message="", after=None):
        super().__init__(message)
        self.after = after


class BudgetSpent(Exception):
    pass


class TimeUp(Exception):
    """The run had no time left to wait for the model."""


class Model:
    def __init__(self, url, name, key=None, max_tokens=MAX_TOKENS, max_calls=MAX_CALLS):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment):
            raise ValueError("the model address must look like https://example.com/v1")
        if parts.scheme == "http" and parts.hostname not in THIS_COMPUTER:
            raise ValueError("a model on another computer needs https, or others could read the key and the prompts")
        if key and not (key.isascii() and key.isprintable() and " " not in key):
            raise ValueError("the model key contains characters that no key has")
        if not name or max_tokens < 1:
            raise ValueError("a model needs a name and a token limit above zero")
        self.name, self.host, self.external = name, parts.netloc, parts.hostname not in THIS_COMPUTER
        self.max_tokens, self.max_calls, self.tokens, self.calls = max_tokens, max_calls, 0, []
        self._scheme, self._address, self._path = parts.scheme, (parts.hostname, parts.port), parts.path.rstrip("/")
        self._key, self._lock = key, threading.Lock()

    def call(self, path, body, seconds, step=0, waits=()):
        """Pass on one request. Returns the status and the JSON body for the agent.

        `waits` are the pauses before new tries, if the service is busy. All of them together stay within `seconds`.
        """
        if len(self.calls) >= self.max_calls:
            raise BudgetSpent
        record = {"after_step": step, "path": path if path in FIELDS else "other", "status": None, "seconds": 0.0,
                  "input_tokens": 0, "output_tokens": 0}
        self.calls.append(record)
        body = {name: value for name, value in body.items() if value is not None and name != "model"}
        try:
            problem = _problem(path, body)
        except RecursionError:
            problem = "the request is nested too deeply"
        if problem:
            record |= {"status": 400, "problem": problem}
            return 400, _error(problem, "not_allowed")
        body = {"model": self.name} | {name: value for name, value in body.items() if name in FIELDS[path]}
        if self._left(body) < 1:
            record["problem"] = "token limit reached"
            raise BudgetSpent
        began = time.monotonic()
        try:
            for wait in (*waits, None):
                try:
                    return self._try(path, body, seconds - (time.monotonic() - began), record)
                except Busy as error:
                    pause = wait if error.after is None else error.after
                    # A broken answer costs tokens too. If none are left, that was the service and not the agent.
                    if wait is None or pause >= seconds - (time.monotonic() - began) or self._left(body) < 1:
                        raise
                    record.setdefault("failed_tries", []).append(str(error))
                    for name in ("problem", "reply"):
                        record.pop(name, None)
                    record["status"] = None
                time.sleep(pause)
        finally:
            record["seconds"] = round(time.monotonic() - began, 2)

    def _left(self, body):
        """The tokens that are left for an answer. A rough count, about four bytes a token, keeps one huge request from going far over the limit."""
        return self.max_tokens - self.tokens - len(json.dumps(body)) // 4

    def _try(self, path, body, seconds, record):
        limits = [name for name in ("max_tokens", "max_completion_tokens") if name in body]
        left = self._left(body)
        data = json.dumps(body | {name: min(body.get(name, OUTPUT_TOKENS), left) for name in limits or ["max_completion_tokens"]}).encode()
        try:
            status, reply, size, *rest = self._send(path, data, seconds)
        except TimeUp:
            record["problem"] = "no answer before the time was up"
            raise
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as error:
            if cut_off := isinstance(error, http.client.IncompleteRead):
                self._count(record, len(data) // 4, len(error.partial) // 4)
            record["problem"] = self._without_key(repr(error))[:300]
            can_pass = cut_off or isinstance(error, OSError) and not isinstance(error, ssl.SSLCertVerificationError)
            raise (Busy if can_pass else ModelFailed)(record["problem"]) from error
        record |= {"status": status, "reply": reply}
        if 200 <= status < 300 and isinstance(reply, dict) and isinstance(reply.get(ANSWER[path]), list):
            self._count(record, *_usage(reply, len(data), size))
            return 200, reply
        self._count(record, *_usage(reply, 0, 0))  # an error costs only what the service says
        detail = reply.get("error") if isinstance(reply, dict) else None
        code = (detail.get("code") or detail.get("type")) if isinstance(detail, dict) else None
        if status in (400, 413, 422):  # the request itself was wrong, which an agent may be able to repair
            # The full text can name the account, so it stays in the report.
            return 400, _error("the model service refused this request", str(code or "invalid_request")[:100])
        if 200 <= status < 300 and type(code) is int:  # some services say 200 and send only an error
            status = code
        # The openai and anthropic packages try again after the same ones.
        if status in (408, 409, 429) or 500 <= status < 600:
            raise Busy(f"status {status}", rest[0] if rest else None)
        raise ModelFailed(f"status {status}")

    def _count(self, record, sent, received):
        record["input_tokens"] += sent
        record["output_tokens"] += received
        with self._lock:  # `build` makes several calls at the same time
            self.tokens += sent + received

    def _send(self, path, data, seconds):
        """Make one request within `seconds` in all. A socket's own limit starts again with every byte."""
        kind = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        seconds = max(seconds, 0.1)
        connection = kind(*self._address, timeout=seconds + 1)  # this never follows a redirect
        sockets, answer = [], queue.SimpleQueue()

        def work():
            try:
                connection.connect()
                sockets.append(connection.sock)
                answer.put(self._exchange(connection, path, data))
            except Exception as error:
                answer.put(error)
            finally:
                connection.close()
        threading.Thread(target=work, daemon=True).start()
        try:
            result = answer.get(timeout=seconds)
        except queue.Empty:
            for opened in sockets:
                with contextlib.suppress(OSError):
                    opened.shutdown(socket.SHUT_RDWR)
            raise TimeUp from None
        if isinstance(result, Exception):
            raise result
        return result

    def _exchange(self, connection, path, data):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if path == "/v1/messages":
            headers |= {"anthropic-version": "2023-06-01"} | ({"x-api-key": self._key} if self._key else {})
        elif self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        connection.request("POST", self._path + path.removeprefix("/v1"), data, headers)
        with connection.getresponse() as response:
            try:
                raw = response.read(MAX_REPLY + 1)
            except ConnectionError as error:
                raise http.client.IncompleteRead(b"") from error
            if len(raw) > MAX_REPLY:
                raise ValueError("the reply is too long")
            if response.length:  # read() does not report this itself
                raise http.client.IncompleteRead(raw, response.length)
            try:
                reply = json.loads(self._without_key(json.dumps(json.loads(raw))))
                if _deeper(reply, MAX_DEPTH):
                    raise ValueError("the reply is nested too deeply")
            except ValueError:
                if response.status < 300:
                    raise
                reply = self._without_key(raw.decode("utf-8", "replace"))[:1000]
            return response.status, reply, len(raw), _retry_after(response.getheader("Retry-After"))

    def _without_key(self, text):
        for form in (json.dumps(self._key)[1:-1], self._key) if self._key else ():
            text = text.replace(form, "[key]")
        return text


def _problem(path, body):
    """Why this request may not be passed on, or None."""
    if path not in FIELDS:
        return "only /v1/chat/completions and /v1/messages are available"
    if body.get("stream"):
        return "streaming is not supported"
    if body.get("n", 1) != 1:
        return "only one answer per request is supported"
    unknown = sorted(set(body) - FIELDS[path] - {"stream", "n"})
    if unknown:
        return f"this field is not allowed: {unknown[0][:50]}"
    messages, tools = body.get("messages"), body.get("tools", [])
    if not isinstance(messages, list) or not all(isinstance(message, dict) for message in messages):
        return "messages must be a list of objects"
    for message in messages:
        odd = sorted(name for name, value in message.items() if value is not None and name not in IN_MESSAGE)
        if odd:
            return f"this field is not allowed in a message: {odd[0][:50]}"
        if not all(isinstance(message.get(name) or "", str) for name in TEXTS):
            return "a message field that holds text may hold nothing else"
        if message.get("annotations"):  # links and files that a service found by itself
            return "annotations are not allowed in a message"
        details = message.get("reasoning_details") or []
        if not isinstance(details, list) or not all(
                _only(part, REASONING) and not any(isinstance(item, (dict, list)) for item in part.values()) for part in details):
            return "only text is allowed in reasoning_details"
        if not _only(message.get("function_call") or {}, {"name", "arguments"}):
            return "only a name and arguments are allowed in function_call"
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or not all(
                _only(call, TOOL_CALL) and call.get("type") in (None, "function")
                and _only(call.get("function"), {"name", "arguments"}) for call in calls):
            return "only ordinary function calls are allowed in tool_calls"
    if not all(_plain(message.get("content"), PARTS) for message in messages) or not _plain(body.get("system"), {"text"}):
        return "only text and tool results are allowed in messages"
    kinds = ("function",) if path == "/v1/chat/completions" else (None, "custom")
    if not isinstance(tools, list) or not all(isinstance(tool, dict) and tool.get("type") in kinds for tool in tools):
        return "only the agent's own tools are allowed, not those of the model service"
    if not all(_only(tool, {"type", "function"}) and _only(tool.get("function"), FUNCTION)
               if path == "/v1/chat/completions" else _only(tool, TOOL) for tool in tools):
        return "a tool has a field that is not allowed"
    for name in ("max_tokens", "max_completion_tokens"):
        if name in body and (type(body[name]) is not int or body[name] < 1):
            return f"{name} must be a whole number above zero"
    if path == "/v1/messages" and "max_tokens" not in body:
        return "this format needs max_tokens"
    try:
        json.dumps(body, allow_nan=False)
    except ValueError:
        return "numbers must be finite"
    # A service might download a schema from another address. In JSON, text cannot look like this, because its quotes are escaped.
    schemas = json.dumps([tools, body.get("response_format"), body.get("output_config")])
    if re.search(r'"\$(ref|dynamicRef|recursiveRef)": "[^#"]', schemas):
        return "a schema may refer only to itself"
    return None


def _plain(content, kinds):
    """Whether this is text, or a list of parts of these kinds. A tool result may hold only text."""
    return content is None or isinstance(content, str) or isinstance(content, list) and all(
        isinstance(part, dict) and isinstance(part.get("type"), str) and part["type"] in kinds
        and _only(part, PARTS[part["type"]] | {"type"}) and isinstance(part.get("text", ""), str)
        and (part["type"] != "tool_result" or _plain(part.get("content"), {"text"})) for part in content)


def _only(value, names):
    """Whether this is an object with no other fields than these. Empty ones do not count."""
    return isinstance(value, dict) and all(name in names for name, item in value.items() if item is not None)


def _deeper(value, levels):
    inside = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return levels < 0 or any(_deeper(item, levels - 1) for item in inside if isinstance(item, (dict, list)))


def _usage(reply, sent, received):
    """Input and output tokens as the service counted them, or an estimate if it did not."""
    usage = reply.get("usage") if isinstance(reply, dict) else None
    usage = usage if isinstance(usage, dict) else {}

    def total(*names):
        return sum(usage[name] for name in names if type(usage.get(name)) is int and 0 < usage[name] < 10 ** 9)
    return (total("prompt_tokens", "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens") or sent // 4,
            total("completion_tokens", "output_tokens") or received // 4)


def _error(message, code):
    return {"error": {"message": message, "type": "invalid_request_error", "code": code}}


def _retry_after(header):
    """Parse a Retry-After header (seconds or HTTP-date), returning None for missing or hostile values."""
    if not header or not isinstance(header, str):
        return None
    text = header.strip()
    if not text:
        return None
    try:
        delay = float(text)
    except ValueError:
        delay = None
    if delay is not None:
        return delay if math.isfinite(delay) and delay >= 0 else None
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    try:
        delay = when.timestamp() - time.time()
    except (OverflowError, OSError, ValueError):
        return None
    return max(0.0, delay) if math.isfinite(delay) else None
