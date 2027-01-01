"""The channel to a language model, against a pretend cloud service on this computer. No real model or key is used."""
import contextlib
import email.utils
import http.server
import json
import socket
import ssl
import struct
import threading
import time
import unittest
from unittest import mock

from riftis import model as channel
from riftis.model import BudgetSpent, Busy, Model, ModelFailed, TimeUp

KEY = "sk-test/7f3a+KEY"
CHAT, MESSAGES = "/v1/chat/completions", "/v1/messages"
HELLO = {"messages": [{"role": "user", "content": "hello"}]}
LIMITED = HELLO | {"max_tokens": 9}


def says(text="hi", **more):
    """An answer in both formats at once."""
    return {"choices": [{"message": {"role": "assistant", "content": text}}], "content": [{"type": "text", "text": text}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}} | more


class Cloud:
    """Answers every request with `answer`, which may be a (status, headers, body) or a function of the request."""

    def __init__(self, answer):
        self.answer, self.seen, outer = answer, [], self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append((self.path, dict(self.headers), body))
                answer = outer.answer(self, body) if callable(outer.answer) else outer.answer
                if answer is None:
                    return  # the function has already replied
                status, headers, reply = answer if isinstance(answer, tuple) else (200, {}, answer)
                reply = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(status)
                for name, value in ({"Content-Length": str(len(reply))} | headers).items():
                    self.send_header(name, value)
                self.end_headers()
                with contextlib.suppress(OSError):
                    self.wfile.write(reply)

            do_GET = do_POST

            def log_message(self, *arguments):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,))
        self.thread.start()
        return self

    def __exit__(self, *error):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def model(self, key=KEY, **options):
        return Model(self.url, "test-model", key, **options)


class Requests(unittest.TestCase):
    def test_every_token_limit_in_a_request_is_capped(self):
        with Cloud(says()) as cloud:
            cloud.model(max_tokens=500).call(CHAT, HELLO | {"max_tokens": 10 ** 6, "max_completion_tokens": 10 ** 6}, 5)
            body = cloud.seen[0][2]
        self.assertLess(max(body["max_tokens"], body["max_completion_tokens"]), 500)

    def test_a_key_with_quotes_is_hidden_too(self):
        key = 'sk-"quoted"\\key'
        with Cloud(lambda request, body: says(request.headers["Authorization"])) as cloud:
            model = cloud.model(key=key)
            _, reply = model.call(CHAT, HELLO, 5)
            self.assertEqual(cloud.seen[0][1]["Authorization"], f"Bearer {key}")
        self.assertEqual(reply["choices"][0]["message"]["content"], "Bearer [key]")
        self.assertEqual(model.calls[0]["reply"], reply)

    def test_a_request_goes_through_with_the_key_and_the_chosen_model(self):
        with Cloud(says()) as cloud:
            model = cloud.model()
            self.assertEqual(model.call(CHAT, HELLO | {"model": "expensive", "stream": False, "n": 1, "stop": None}, 5, step=2), (200, says()))
            model.call(MESSAGES, HELLO | {"max_tokens": 5, "tools": [{"name": "mine"}, {"type": "custom", "name": "mine"}]}, 5)
            (path, headers, body), (second_path, second_headers, second_body) = cloud.seen
        self.assertEqual((path, second_path), (CHAT, MESSAGES))
        self.assertEqual(body, {"model": "test-model", "max_completion_tokens": channel.OUTPUT_TOKENS} | HELLO)
        self.assertEqual((second_body["model"], second_body["max_tokens"]), ("test-model", 5))
        self.assertEqual((headers["Authorization"], headers.get("x-api-key")), (f"Bearer {KEY}", None))
        self.assertEqual((second_headers["x-api-key"], second_headers.get("Authorization")), (KEY, None))
        self.assertEqual({name: model.calls[0][name] for name in ("after_step", "path", "status", "input_tokens", "output_tokens")},
                         {"after_step": 2, "path": CHAT, "status": 200, "input_tokens": 7, "output_tokens": 3})
        self.assertEqual(model.tokens, 20)

    def test_nothing_that_could_reach_the_internet_is_passed_on(self):
        def part(**content):
            return {"messages": [{"role": "user", "content": [content]}]}
        deep, deeper = {"type": "text"}, {}
        for _ in range(400):
            deep = {"type": "tool_result", "content": [deep]}
        for _ in range(100_000):
            deeper = {"a": deeper}
        cases = [
            (CHAT, HELLO | {"web_search_options": {}}), (CHAT, HELLO | {"tools": [{"type": "web_search"}]}),
            (CHAT, HELLO | {"tools": [{"type": "function", "function": {}}, {"type": "mcp", "server_url": "https://example.com"}]}),
            (CHAT, HELLO | {"tools": [{"type": "function", "function": deeper}]}), (CHAT, HELLO | {"tools": [{"function": {}}]}), (CHAT, HELLO | {"tools": {"type": "function"}}),
            (CHAT, part(type="image_url", image_url={"url": "https://example.com/?secret"})),
            (CHAT, part(type="file", file={"file_id": "1"})), (CHAT, part(type=["text"])), (CHAT, part(text="no type")),
            (CHAT, {"messages": [{"role": "user", "content": {"type": "text"}}]}), (CHAT, {"messages": "hello"}), (CHAT, {"messages": ["hello"]}),
            (CHAT, {}), (CHAT, {"messages": [{"role": "assistant", "audio": {"id": "1"}}]}), (CHAT, part(**deep)), (CHAT, HELLO | {"stream": True}), (CHAT, HELLO | {"n": 5}), (CHAT, HELLO | {"store": True}),
            (CHAT, HELLO | {"temperature": float("nan")}), (CHAT, HELLO | {"max_tokens": -1}), (CHAT, HELLO | {"max_tokens": True}),
            (CHAT, HELLO | {"max_completion_tokens": "9"}),
            (MESSAGES, LIMITED | {"tools": [{"type": "web_fetch_20260318", "name": "web_fetch"}]}),
            (MESSAGES, HELLO), (MESSAGES, LIMITED | {"tools": [{"type": "function"}]}), (MESSAGES, LIMITED | {"mcp_servers": [{"url": "https://example.com"}]}),
            (MESSAGES, LIMITED | {"container": "x"}), (MESSAGES, LIMITED | {"system": [{"type": "document"}]}), (MESSAGES, LIMITED | {"system": [{"type": "tool_result"}]}),
            (MESSAGES, {"max_tokens": 9} | part(type="image", source={"type": "url", "url": "https://example.com"})),
            (MESSAGES, {"max_tokens": 9} | part(type="tool_result", content=[{"type": "document", "source": {"type": "url"}}])),
            (MESSAGES, {"max_tokens": 9} | part(type="server_tool_use", name="web_search")),
            # Unknown fields of a known part, tool or call. A service may act on them, whatever the type says.
            (CHAT, part(type="text", text="x", image_url={"url": "https://example.com"})), (CHAT, part(type="text", text={"url": "https://example.com"})),
            (MESSAGES, {"max_tokens": 9} | part(type="tool_result", content=[{"type": "text", "text": "x", "source": {"type": "url"}}])),
            (MESSAGES, {"max_tokens": 9} | part(type="tool_use", id="1", name="f", input={}, server_url="https://example.com")),
            (MESSAGES, LIMITED | {"system": [{"type": "text", "text": "x", "file_id": "1"}]}), (MESSAGES, LIMITED | {"tools": [{"name": "f", "server_url": "https://example.com"}]}),
            (CHAT, HELLO | {"tools": [{"type": "function", "function": {"name": "f"}, "server_url": "https://example.com"}]}),
            (CHAT, HELLO | {"tools": [{"type": "function", "function": {"name": "f", "url": "https://example.com"}}]}),
            *((CHAT, {"messages": [{"role": "assistant", "tool_calls": calls}]}) for calls in (
                5, "x", ["x"], [{"type": "mcp", "function": {}}], [{"type": "function"}], [{"type": "function", "function": {"name": "f", "url": "x"}}],
                [{"type": "function", "function": {"name": "f"}, "server_url": "x"}])),
            *((CHAT, {"messages": [{"role": "assistant", "content": "x"} | more]}) for more in (
                {"annotations": [{"type": "file", "file": {"content": [{"type": "image_url", "image_url": {"url": "https://example.com"}}]}}]},
                *({name: {"url": "https://example.com"}} for name in ("role", "name", "tool_call_id", "refusal", "reasoning", "reasoning_content")),
                {"reasoning_details": 5}, {"reasoning_details": "x"}, {"reasoning_details": [{"type": "x", "url": "https://example.com"}]},
                {"reasoning_details": [{"type": "x", "text": {"url": "https://example.com"}}]}, {"reasoning_details": [{"type": "x", "data": ["x"]}]},
                {"function_call": {"name": "f", "url": "https://example.com"}}, {"function_call": "x"})),
            *((path, HELLO | {"max_tokens": 9} | more) for name in ("$ref", "$dynamicRef", "$recursiveRef") for path, more in (
                (CHAT, {"tools": [{"type": "function", "function": {"name": "f", "parameters": {"items": {name: "https://example.com/x"}}}}]}),
                (CHAT, {"response_format": {"type": "json_schema", "json_schema": {"schema": {name: "other.json"}}}}),
                (MESSAGES, {"tools": [{"name": "f", "input_schema": {name: "file:///c:/x"}}]}),
                (MESSAGES, {"output_config": {"format": {"type": "json_schema", "schema": {name: "https://example.com/x"}}}}))),
            ("/v1/responses", HELLO), ("/v1/files", {}), ("/v1/../admin", HELLO), ("//example.com/v1/messages", HELLO), ("", HELLO),
            ("https://example.com/v1/chat/completions", HELLO), (CHAT + "?a=b", HELLO), (CHAT + "\r\nX: y", HELLO)]
        with Cloud(says()) as cloud:
            for number, (path, body) in enumerate(cases):
                with self.subTest(path=path, number=number, fields=list(body)):
                    model = cloud.model()
                    status, reply = model.call(path, body, 5)
                    self.assertEqual((status, reply["error"]["code"]), (400, "not_allowed"))
                    self.assertEqual(model.calls[0]["status"], 400)
                    self.assertEqual(model.calls[0]["path"], path if path in (CHAT, MESSAGES) else "other")  # an agent could send a huge one
                    json.dumps(model.calls)
            self.assertEqual(cloud.seen, [])

    def test_a_whole_conversation_can_be_sent_back(self):
        chat = {"messages": [
            {"role": "system", "content": "hi"}, {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": None, "refusal": None, "audio": None, "annotations": [], "reasoning_content": "hm",
             "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "done"}], "tools": [{"type": "function", "function": {"name": "f"}}]}
        messages = {"max_tokens": 9, "system": [{"type": "text", "text": "hi"}], "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "hm", "signature": "x"}, {"type": "tool_use", "id": "1", "name": "f", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": "done"}]}]}]}
        with Cloud(says()) as cloud:
            for path, body in ((CHAT, chat), (MESSAGES, messages)):
                self.assertEqual(cloud.model().call(path, body, 5)[0], 200)
                self.assertEqual(cloud.seen[-1][2]["messages"], body["messages"])

    def test_every_field_of_the_official_packages_is_passed_on(self):
        # As defined by openai 3.76.1 and anthropic 2.25.0. Fields without a value are sent along by some agents.
        chat = {"messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi", "prompt_cache_breakpoint": {}, "image_url": None}]},
            {"role": "assistant", "content": [{"type": "refusal", "refusal": "no"}], "function_call": {"name": "f", "arguments": "{}"}, "name": "x", "reasoning": "hm",
             "reasoning_details": [{"type": "reasoning.text", "id": None, "index": 0, "format": "x", "text": "hm", "summary": "x", "data": "x", "signature": "x"}], "tool_calls": [
                {"id": "1", "type": "function", "index": 0, "extra_content": {"google": {"thought_signature": "x"}}, "function": {"name": "f", "arguments": "{}"}}]}],
            "tools": [{"type": "function", "function": {"name": "f", "description": '{"$ref": "https://example.com"}', "strict": True,
                "parameters": {"$schema": "https://json-schema.org/draft/2020-12/schema", "$ref": "#/$defs/a", "$defs": {"a": {"type": "object"}}}}}]}
        cache = {"cache_control": {"type": "ephemeral"}}
        messages = {"max_tokens": 9, "tools": [{"type": "custom", "name": "f", "description": "d", "input_schema": {"type": "object"}, "strict": True,
                                                "defer_loading": False, "eager_input_streaming": True, "input_examples": [{}]} | cache], "messages": [
            {"role": "assistant", "content": [
                {"type": "text", "text": "hi", "citations": [{"type": "char_location", "cited_text": "x"}]} | cache, {"type": "redacted_thinking", "data": "x"},
                {"type": "tool_use", "id": "1", "name": "f", "input": {"url": "x"}, "caller": {"type": "direct"}, "toolset_name": "t"} | cache]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "is_error": False, "status": "x", "toolset_name": "t", "content": "done"} | cache]}]}
        with Cloud(says()) as cloud:
            for path, body in ((CHAT, chat), (MESSAGES, messages)):
                self.assertEqual(cloud.model().call(path, body, 5), (200, says()))
                self.assertEqual({name: cloud.seen[-1][2][name] for name in body}, body)

    def test_a_redirect_is_not_followed(self):
        with Cloud(says()) as other, Cloud((307, {"Location": other.url + "/chat/completions"}, b"{}")) as cloud:
            with self.assertRaises(ModelFailed):
                cloud.model().call(CHAT, HELLO, 5)
            self.assertEqual((len(cloud.seen), other.seen), (1, []))

    def test_only_safe_addresses_are_accepted(self):
        for good in ("https://api.example.com/v1", "http://127.0.0.1:8080/v1", "http://localhost:1/v1/", "http://[::1]:1/v1"):
            self.assertEqual(Model(good, "m").external, "example" in good)
        for bad in ("http://api.example.com/v1", "http://192.168.1.5/v1", "http://127.0.0.1.example.com/v1", "ftp://127.0.0.1/", "file:///c:/x",
                    "127.0.0.1:8080", "", "https://", "https://user:pass@example.com/v1", "https://example.com/v1?key=1", "https://example.com/v1#key", "https://example.com:x/"):
            with self.subTest(bad), self.assertRaises(ValueError):
                Model(bad, "m")
        for options in ({"key": "a\r\nX: y"}, {"key": "a b"}, {"key": "é"}, {"name": ""}, {"max_tokens": 0}):
            with self.subTest(options), self.assertRaises(ValueError):
                Model(**{"url": "https://example.com/v1", "name": "m"} | options)


class Replies(unittest.TestCase):
    def test_the_key_never_comes_back(self):
        # The service repeats the key, once plainly and once with the slash written differently.
        plain, escaped = json.dumps(says(KEY, **{KEY: 1})).encode(), json.dumps(says(KEY)).replace("/", "\\/").encode()
        for status in (200, 400, 401, 500):
            for text in (plain, escaped, b"not json " + KEY.encode()):
                with self.subTest(status=status, text=text), Cloud((status, {}, text)) as cloud:
                    model = cloud.model()
                    try:
                        reply = model.call(CHAT, HELLO, 5)
                    except ModelFailed:
                        reply = None
                    self.assertNotIn(KEY, json.dumps([reply, model.calls]).replace("\\/", "/"))

    def test_a_service_that_does_not_work_is_not_the_agents_fault(self):
        answers = {"401": (401, {}, {"error": "bad key"}), "404": (404, {}, {}), "429": (429, {}, {}), "500": (500, {}, b"oops"),
                   "not json": (200, {}, b"hello"), "a list": (200, {}, []), "an error inside": (200, {}, {"error": {"code": 502}}), "no answer": (200, {}, {"choices": None}), "empty": (200, {}, b""), "deep": (200, {}, b"[" * 100_000),
                   "too long": (200, {}, json.dumps(says("x" * channel.MAX_REPLY)).encode()), "cut off": (200, {"Content-Length": "999"}, b"{}")}
        for name, answer in answers.items():
            with self.subTest(name), Cloud(answer) as cloud:
                model = cloud.model()
                with self.assertRaises(ModelFailed):
                    model.call(CHAT, HELLO, 2)
                self.assertEqual(len(model.calls), 1)
                json.dumps(model.calls)
                if name in ("too long", "cut off"):
                    self.assertIn({"cut off": "IncompleteRead(2 bytes read, 997 more expected)"}.get(name, name), model.calls[0]["problem"])
        with socket.create_server(("127.0.0.1", 0)) as closed:
            address = f"http://127.0.0.1:{closed.getsockname()[1]}/v1"
        model = Model(address, "m")
        with self.assertRaises(ModelFailed):
            model.call(CHAT, HELLO, 5)
        self.assertIn("Refused", model.calls[0]["problem"])

    def test_a_reply_cannot_blow_up_the_report(self):
        def nested(levels):
            value = "x"
            for _ in range(levels):
                value = [value]
            return says(more=value)
        for levels, good in ((20, True), (21, False), (900, False)):
            with self.subTest(levels), Cloud(nested(levels)) as cloud:
                model = cloud.model()
                with contextlib.nullcontext() if good else self.assertRaises(ModelFailed):
                    model.call(CHAT, HELLO, 5)
                self.assertEqual("reply" in model.calls[0], good)
                self.assertLess(len(json.dumps(model.calls, indent=2)), 2000)

    def test_a_refused_request_gives_the_agent_a_code_but_not_the_account(self):
        refusal = {"error": {"message": "too long for organization org-SECRET", "type": "invalid_request_error", "code": "context_length_exceeded"}}
        with Cloud((400, {}, refusal)) as cloud:
            model = cloud.model()
            status, reply = model.call(CHAT, HELLO, 5)
        self.assertEqual((status, reply["error"]["code"]), (400, "context_length_exceeded"))
        self.assertNotIn("org-SECRET", json.dumps(reply))
        self.assertIn("org-SECRET", json.dumps(model.calls))  # the developer does see it
        for odd in ([], {"error": "text"}, {"error": {"code": ["x"] * 999}}, b"text"):
            with self.subTest(odd), Cloud((400, {}, odd)) as cloud:
                self.assertLessEqual(len(cloud.model().call(CHAT, HELLO, 5)[1]["error"]["code"]), 100)

    def test_a_slow_service_cannot_hold_the_run(self):
        def drip(first):
            def answer(request, body):
                with contextlib.suppress(OSError):
                    request.wfile.write(first)
                    for _ in range(100):
                        request.wfile.write(b" ")
                        time.sleep(0.05)
            return answer
        slow = {"the body": drip(b"HTTP/1.1 200 OK\r\n\r\n"), "the headers": drip(b"HTTP/1.1 200 OK\r\nX: "),
                "nothing at all": lambda request, body: time.sleep(2)}
        for name, answer in slow.items():
            with self.subTest(name), Cloud(answer) as cloud:
                model, before, began = cloud.model(), threading.active_count(), time.monotonic()
                with self.assertRaises(TimeUp):
                    model.call(CHAT, HELLO, 0.5)
                self.assertLess(time.monotonic() - began, 1)
                self.assertEqual(len(model.calls), 1)
                while threading.active_count() > before and time.monotonic() - began < 4:
                    time.sleep(0.05)
                self.assertEqual(threading.active_count(), before, "the waiting call was left behind")


def hang_up(reset, first=b""):
    """The service closes the connection after these bytes, or breaks it off."""
    def answer(request, body):
        request.wfile.write(first)
        request.wfile.flush()
        if reset:
            time.sleep(.1)  # so that the first bytes arrive before
            request.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
            request.connection.close()
        request.close_connection = True
    return answer


HALF = b"HTTP/1.1 200 OK\r\nContent-Length: 999\r\n\r\n" + b"x" * 400


class TryingAgain(unittest.TestCase):
    def ask(self, *answers, waits=(.01, .01), seconds=5, body=HELLO, **options):
        """Ask a service that gives these answers one after the other, and then the last one again and again."""
        with Cloud(lambda request, body: (one(request, body) if callable(one := answers[min(len(cloud.seen), len(answers)) - 1]) else one)) as cloud:
            self.model, self.cloud = cloud.model(**options), cloud
            return self.model.call(CHAT, body, seconds, waits=waits)

    def test_a_failure_that_can_pass_is_tried_again(self):
        failures = {f"status {status}": (status, {}, {"error": {"message": "wait", "code": "busy"}}) for status in (408, 409, 429, 500, 502, 503, 504, 520, 529)}
        failures |= {"status 502": (200, {}, {"error": {"code": 502}}), "RemoteDisconnected": hang_up(False), "IncompleteRead(400": hang_up(False, HALF),
                     "IncompleteRead(0": hang_up(True, HALF)}
        for reason, failure in failures.items():
            for times in (1, 2):
                with self.subTest(reason, times=times):
                    self.assertEqual(self.ask(*[failure] * times, says()), (200, says()))
                    record, = self.model.calls  # for the agent it was one call
                    self.assertEqual((record["status"], record["reply"], len(record["failed_tries"]), len(self.cloud.seen)), (200, says(), times, times + 1))
                    self.assertNotIn("problem", record)
                    self.assertTrue(all(reason in one for one in record["failed_tries"]), record)
                    self.assertEqual([(path, body["messages"]) for path, _, body in self.cloud.seen], [(CHAT, HELLO["messages"])] * (times + 1))
            with self.subTest(reason, times="always"), self.assertRaises(Busy):
                self.ask(failure)
            self.assertEqual((len(self.cloud.seen), len(self.model.calls), len(self.model.calls[0]["failed_tries"])), (3, 1, 2))

    def test_a_service_that_starts_late_is_found(self):
        with socket.create_server(("127.0.0.1", 0)) as closed:
            address = f"http://127.0.0.1:{closed.getsockname()[1]}/v1"
        model = Model(address, "m")
        with self.assertRaises(Busy):
            model.call(CHAT, HELLO, 9, waits=(.01,))
        self.assertIn("Refused", model.calls[0]["failed_tries"][0])
        self.assertIn("Refused", model.calls[0]["problem"])
        self.assertEqual(model.tokens, 0)

    def test_a_failure_that_stays_is_not_tried_again(self):
        failures = {status: (status, {}, {"error": "no"}) for status in (401, 402, 403, 404, 405, 307, 600)}
        failures |= {"an error inside": (200, {}, {"error": {"code": 401}}), "no answer": (200, {}, {"choices": None}), "a list": (200, {}, []),
                     "an odd code": (200, {}, {"error": {"code": [502]}}), "a text": (200, {}, {"error": "502"}), "a truth": (200, {}, {"error": {"code": True}}),
                     "a huge code": (200, {}, {"error": {"code": 10 ** 4000}}), "not json": (200, {}, b"<h1>Sign in</h1>"), "deep": (200, {}, b"[" * 100_000)}
        for name, failure in failures.items():
            with self.subTest(name):
                with self.assertRaises(ModelFailed) as caught:
                    self.ask(failure)
                self.assertNotIsInstance(caught.exception, Busy)
                self.assertEqual(len(self.cloud.seen), 1)
                self.assertNotIn("failed_tries", self.model.calls[0])
        self.assertEqual((self.ask((400, {}, {"error": "no"}))[0], len(self.cloud.seen)), (400, 1))  # the agent has to repair it
        with mock.patch.object(Model, "_send", side_effect=ssl.SSLCertVerificationError("wrong name")) as sent, self.assertRaises(ModelFailed) as caught:
            Model("https://example.com/v1", "m").call(CHAT, HELLO, 5, waits=(.01,))
        self.assertEqual((sent.call_count, type(caught.exception)), (1, ModelFailed))

    def test_nobody_waits_without_asking_for_it(self):
        # `check` and `build` have tries of their own, and would otherwise ask nine times.
        with self.assertRaises(ModelFailed):
            self.ask((503, {}, {}), waits=())
        self.assertEqual(len(self.cloud.seen), 1)

    def test_all_tries_together_keep_to_the_time(self):
        began = time.monotonic()
        with self.assertRaises(Busy):  # there is no time for the pause, so it does not even begin
            self.ask((503, {}, {}), waits=(3,), seconds=2)
        self.assertLess(time.monotonic() - began, 1)
        self.assertEqual(len(self.cloud.seen), 1)
        began = time.monotonic()
        with self.assertRaises(TimeUp):
            self.ask((503, {}, {}), lambda request, body: time.sleep(3), waits=(.5, .5), seconds=1)
        self.assertLess(time.monotonic() - began, 2)
        self.assertTrue(.9 < self.model.calls[0]["seconds"] < 1.4, self.model.calls)

    def test_every_answer_that_cost_tokens_counts(self):
        used = {"usage": {"prompt_tokens": 100, "completion_tokens": 20}}
        for failure, sent, received in (((500, {}, used), 100, 20), ((500, {}, {}), 0, 0), ((200, {}, {"error": {"code": 502}} | used), 100, 20), ((200, {}, {"error": {"code": 502}}), 0, 0),
                                        (hang_up(False), 0, 0), (hang_up(False, HALF), None, 100), (hang_up(True, HALF), None, 0)):
            with self.subTest(sent=sent, received=received):
                self.ask(failure, failure, says(), body={"messages": [{"role": "user", "content": "x" * 4000}]})
                record, = self.model.calls
                if sent is None:  # estimated from the size of the request, once for each try
                    self.assertTrue(2000 < record["input_tokens"] - 7 < 2100, record)
                else:
                    self.assertEqual(record["input_tokens"], 2 * sent + 7)
                self.assertEqual(record["output_tokens"], 2 * received + 3)
                self.assertEqual(self.model.tokens, record["input_tokens"] + record["output_tokens"])

    def test_a_new_try_may_only_use_the_tokens_that_are_left(self):
        failure = (500, {}, {"usage": {"prompt_tokens": 400, "completion_tokens": 100}})
        self.ask(failure, says(), max_tokens=1200)
        first, second = (body["max_completion_tokens"] for _, _, body in self.cloud.seen)
        self.assertEqual(first - second, 500)

    def test_tokens_that_the_service_wasted_are_not_the_agents_failure(self):
        failure = (500, {}, {"usage": {"prompt_tokens": 400, "completion_tokens": 100}})
        with self.assertRaises(ModelFailed):  # and not BudgetSpent, which would count against the agent
            self.ask(failure, says(), max_tokens=500)
        self.assertEqual(len(self.cloud.seen), 1)

    def test_the_key_stays_out_of_the_failed_tries(self):
        with mock.patch.object(Model, "_send", side_effect=[OSError(f"no way to {KEY}" + "x" * 999), (200, says(), 9)]):
            model = Model("https://example.com/v1", "m", KEY)
            model.call(CHAT, HELLO, 5, waits=(.01,))
        text, = model.calls[0]["failed_tries"]
        self.assertNotIn(KEY, text)
        self.assertIn("no way to [key]", text)
        self.assertLessEqual(len(text), 300)

    def test_retry_after_seconds_and_http_date_override_default_wait(self):
        # Seconds shorter than default wait: sleeps for the requested duration, not the default wait.
        with mock.patch("riftis.model.time.sleep") as slept:
            self.assertEqual(
                self.ask((429, {"Retry-After": "1"}, {}), says(), waits=(5, 30), seconds=10),
                (200, says()),
            )
        slept.assert_called_once_with(1.0)

        # Seconds longer than default wait: still waits as long as requested if within run budget.
        with mock.patch("riftis.model.time.sleep") as slept:
            self.assertEqual(
                self.ask((429, {"Retry-After": "8"}, {}), says(), waits=(1, 2), seconds=15),
                (200, says()),
            )
        slept.assert_called_once_with(8.0)

        # HTTP-date header is parsed relative to current time.
        future = email.utils.formatdate(time.time() + 3, usegmt=True)
        with mock.patch("riftis.model.time.sleep") as slept:
            self.assertEqual(
                self.ask((503, {"Retry-After": future}, {}), says(), waits=(5, 30), seconds=15),
                (200, says()),
            )
        self.assertEqual(slept.call_count, 1)
        self.assertTrue(1.0 <= slept.call_args[0][0] <= 4.0, slept.call_args)

    def test_retry_after_too_long_ends_immediately_and_hostile_values_fall_back(self):
        # A pause that exceeds remaining time ends immediately without sleeping.
        with mock.patch("riftis.model.time.sleep") as slept, self.assertRaises(Busy):
            self.ask((429, {"Retry-After": "10"}, {}), says(), waits=(0.01,), seconds=2)
        slept.assert_not_called()
        self.assertEqual(len(self.cloud.seen), 1)

        # Hostile values fall back to the configured default wait without crashing or holding up.
        for bad in ("-5", "nan", "inf", "1e400", "not-a-date", "Mon, 99 Xxx 9999 99:99:99 GMT"):
            with self.subTest(bad=bad), mock.patch("riftis.model.time.sleep") as slept:
                self.assertEqual(
                    self.ask((429, {"Retry-After": bad}, {}), says(), waits=(0.25,), seconds=5),
                    (200, says()),
                )
                slept.assert_called_once_with(0.25)


class Budget(unittest.TestCase):
    def test_the_token_limit(self):
        with Cloud(says(usage={"prompt_tokens": 400, "completion_tokens": 100})) as cloud:
            model = cloud.model(max_tokens=1200)
            for _ in range(3):
                model.call(CHAT, HELLO | {"max_tokens": 5000}, 5)
            with self.assertRaises(BudgetSpent):
                model.call(CHAT, HELLO, 5)
            asked = [body["max_tokens"] for _, _, body in cloud.seen]
        self.assertEqual((len(asked), model.tokens), (3, 1500))
        self.assertTrue(1200 > asked[0] > 1100 and 700 > asked[1] > 600 and 200 > asked[2] > 100, asked)

    def test_one_huge_request_is_stopped_before_it_costs_anything(self):
        with Cloud(says()) as cloud:
            model = cloud.model()
            with self.assertRaises(BudgetSpent):
                model.call(CHAT, {"messages": [{"role": "user", "content": "x" * 500_000}]}, 5)
            self.assertEqual((cloud.seen, model.calls[0]["problem"]), ([], "token limit reached"))

    def test_the_number_of_calls_also_counts_refused_ones(self):
        with Cloud(says()) as cloud:
            model = cloud.model()
            for number in range(channel.MAX_CALLS):
                model.call(CHAT if number % 2 else "/v1/other", HELLO, 5)
            with self.assertRaises(BudgetSpent):
                model.call(CHAT, HELLO, 5)
        self.assertEqual(len(model.calls), channel.MAX_CALLS)

    def test_a_bigger_world_may_need_more_calls(self):
        with Cloud(says()) as cloud:
            model = cloud.model(max_calls=channel.MAX_CALLS + 2)
            for _ in range(channel.MAX_CALLS + 2):
                self.assertEqual(model.call(CHAT, HELLO, 5)[0], 200)
            with self.assertRaises(BudgetSpent):
                model.call(CHAT, HELLO, 5)

    def test_a_missing_or_strange_count_is_estimated(self):
        for usage in (None, [], {}, {"prompt_tokens": -5, "completion_tokens": "9"}, {"prompt_tokens": True, "completion_tokens": 1.5},
                      {"prompt_tokens": 10 ** 9, "completion_tokens": 10 ** 9}, {"prompt_tokens": 10 ** 4300 - 1, "input_tokens": 10 ** 4300 - 1}):
            with self.subTest(usage), Cloud(says("x" * 4000, usage=usage)) as cloud:
                model = cloud.model()
                model.call(CHAT, HELLO, 5)
                self.assertGreater(model.calls[0]["input_tokens"], 10)
                self.assertGreater(model.calls[0]["output_tokens"], 1000)
                self.assertLess(model.tokens, 5000)
                json.dumps(model.calls)
        with Cloud(says(usage={"input_tokens": 1, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 300, "output_tokens": 4000})) as cloud:
            model = cloud.model()
            model.call(MESSAGES, HELLO | {"max_tokens": 9}, 5)
        self.assertEqual((model.calls[0]["input_tokens"], model.calls[0]["output_tokens"]), (321, 4000))


if __name__ == "__main__":
    unittest.main()
