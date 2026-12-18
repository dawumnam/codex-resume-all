import json
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_resume_all.rpc import TIMEOUT, CodexError, Failure, Rpc
from codex_resume_all.server import current_login, initialize


class RpcTests(unittest.TestCase):
    def client(self, *responses):
        stream = iter(json.dumps(msg) for msg in responses)
        self.sent = []
        return Rpc(lambda line: self.sent.append(json.loads(line)), lambda _: next(stream))

    def test_batch_correlates_reordered_replies_and_never_answers_approvals(self):
        client = self.client(
            {"id": 1, "method": "item/commandExecution/requestApproval", "params": {}},
            {"method": "thread/started"},
            {"id": 2, "result": {"thread": {"id": "second"}}},
            {"id": 1, "error": {"message": "writer busy"}},
        )
        params = [{"threadId": "first"}, {"threadId": "second"}]
        answers = list(client.batch("thread/resume", params))
        self.assertEqual(
            answers,
            [
                (params[1], {"thread": {"id": "second"}}),
                (params[0], Failure("writer busy")),
            ],
        )
        self.assertEqual([req["method"] for req in self.sent], ["thread/resume", "thread/resume"])

    def test_notifications_do_not_extend_deadline(self):
        timeouts = []

        def receive(remaining):
            timeouts.append(remaining)
            return '{"method":"thread/started"}'

        client = Rpc(lambda _: None, receive)
        with (
            patch("codex_resume_all.rpc.time.monotonic", side_effect=[0, 0, 3, TIMEOUT]),
            self.assertRaisesRegex(CodexError, "Timed out waiting for thread/list"),
        ):
            client.call("thread/list", {})
        self.assertEqual(timeouts, [TIMEOUT, TIMEOUT - 3])

    def test_duplicate_id_and_unknown_response_do_not_consume_the_next_reply(self):
        for response_id in (1, 99, True, "2"):
            with self.subTest(response_id=response_id):
                client = self.client(
                    {"id": 1, "result": {}},
                    {"id": response_id, "result": {}},
                )
                with self.assertRaises(CodexError):
                    list(client.batch("thread/resume", [{}, {}]))

    def test_bad_wire_data_fails_without_printing_payload(self):
        for data in (
            b"",
            b"\xff",
            b"invalid private-data",
            b"[]",
            b"{}",
            b'{"id":1,"result":[]}',
            b'{"id":1,"error":"private-data"}',
            b'{"id":1,"result":{},"error":{}}',
        ):
            with self.subTest(data=data):
                client = Rpc(lambda _: None, lambda _, data=data: data)
                with self.assertRaises(CodexError) as raised:
                    client.call("test", {})
                self.assertNotIn("private-data", str(raised.exception))

    def test_oversized_frame_is_rejected_before_parsing(self):
        with (
            patch("codex_resume_all.rpc.MAX_FRAME", 8),
            self.assertRaisesRegex(CodexError, "size limit"),
        ):
            self.client({"id": 1, "result": {}}).call("test", {})

    def test_pagination_rejects_malformed_data_and_cycles(self):
        for result in ({"data": {}}, {}, {"data": [], "nextCursor": 45}):
            with self.subTest(result=result), self.assertRaises(CodexError):
                list(self.client({"id": 1, "result": result}).pages("thread/list"))
        client = self.client(
            {"id": 1, "result": {"data": [], "nextCursor": "a"}},
            {"id": 2, "result": {"data": [], "nextCursor": "b"}},
            {"id": 3, "result": {"data": [], "nextCursor": "a"}},
        )
        with self.assertRaisesRegex(CodexError, "repeated page"):
            list(client.pages("thread/list"))

    def test_server_cannot_redirect_discovery_to_another_profile(self):
        client = self.client({"id": 1, "result": {"codexHome": "/profiles/unexpected"}})
        with (
            patch("codex_resume_all.server.codex_home", return_value=Path("/profiles/expected")),
            self.assertRaisesRegex(CodexError, "CODEX_HOME"),
        ):
            initialize(client)
        self.assertEqual([req["method"] for req in self.sent], ["initialize"])

    def test_incomplete_chatgpt_identities_are_rejected(self):
        for fields in ({}, {"userId": "   "}, {"userId": "u", "workspaceRouting": {}}):
            with self.subTest(fields=fields):
                result = {"account": {"type": "chatgpt"}, **fields}
                with self.assertRaises(CodexError):
                    current_login(self.client({"id": 1, "result": result}))

    def test_email_fallback_is_compared_but_omitted_from_login_repr(self):
        result = {"account": {"type": "chatgpt", "email": "person@example.invalid"}}
        login = current_login(self.client({"id": 1, "result": result}))
        assert login is not None
        self.assertEqual(login.user, "person@example.invalid")
        self.assertNotIn("person@example.invalid", repr(login))

    def test_server_errors_cannot_inject_terminal_commands_or_add_lines(self):
        client = self.client({"id": 1, "error": {"message": "bad\n\x1b[31mred\r\u202evalue"}})
        with self.assertRaises(CodexError) as raised:
            client.call("account/read", {})
        message = str(raised.exception)
        self.assertIn("bad", message)
        self.assertTrue(message.isprintable())
