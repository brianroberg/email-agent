"""GET /threads/{thread_id}/text through the real application: a thread's
text is returned only when the thread carries the configured label, to a
caller with a valid token, and a refusal returns nothing from the thread.

All data is synthetic. The proxy client is a fake; no test reads mail."""

import ast
import base64
import inspect
import json
import logging
import threading
from unittest.mock import AsyncMock, call, patch

import pytest

import email_server
import thread_relay
from proxy_client import (
    GmailProxyClient,
    ProxyAuthError,
    ProxyError,
    ProxyForbiddenError,
    ProxyNotFoundError,
)
from tests.conftest import TEST_CALLER, WRONG_API_TOKEN, restart_settings_fallback
from thread_relay import RelaySettings

LABEL = "Label_900001"
THREAD = "18f0000000900001"
URL = f"/threads/{THREAD}/text"
RELAY_LOGGER = "email_agent.relay"

# Strings that exist only inside the fake thread. None may appear in a refusal.
CANARIES = [
    "CANARY-TEXT-ONE",
    "CANARY-TEXT-TWO",
    "CANARY-SUBJECT",
    "CANARY-SNIPPET",
    "canary.sender@example.com",
    "canary.recipient@example.com",
    "m900001",
    "m900002",
    "CANARY-ATTACHMENT.pdf",
]


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def gmail_message(message_id, labels, text, *, thread_id=THREAD, sender="canary.sender@example.com"):
    return {
        "id": message_id,
        "threadId": thread_id,
        "labelIds": labels,
        "snippet": "CANARY-SNIPPET",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": f"Canary Sender <{sender}>"},
                {"name": "To", "value": "canary.recipient@example.com"},
                {"name": "Subject", "value": "Re: CANARY-SUBJECT"},
                {"name": "Date", "value": "Tue, 01 Dec 2026 09:00:00 -0500"},
            ],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": b64(text)}},
                {
                    "mimeType": "application/pdf",
                    "filename": "CANARY-ATTACHMENT.pdf",
                    "body": {"attachmentId": "a900001"},
                },
            ],
        },
    }


def gmail_thread(first_labels, second_labels, *, thread_id=THREAD):
    return {
        "id": thread_id,
        "messages": [
            gmail_message("m900001", first_labels, "CANARY-TEXT-ONE", thread_id=thread_id),
            gmail_message("m900002", second_labels, "CANARY-TEXT-TWO", thread_id=thread_id),
        ],
    }


@pytest.fixture
def relay_on(monkeypatch):
    monkeypatch.setattr(email_server, "RELAY_SETTINGS", RelaySettings(label_id=LABEL))


@pytest.fixture
def relay_off(monkeypatch):
    monkeypatch.setattr(email_server, "RELAY_SETTINGS", RelaySettings(label_id=None))


@pytest.fixture
def gmail():
    """A fake proxy client that has only the real client's methods."""
    with patch("email_server.get_gmail_client") as get_client:
        get_client.return_value = AsyncMock(spec=GmailProxyClient)
        get_client.return_value.get_thread.return_value = gmail_thread(["INBOX", LABEL], ["INBOX"])
        yield get_client


def proxy(gmail):
    return gmail.return_value


def assert_nothing_from_the_thread(response):
    for canary in CANARIES:
        assert canary not in response.text
    assert response.json().get("untrusted_content") is None


def set_mode(monkeypatch, mode):
    monkeypatch.setenv("EMAIL_AGENT_AUTH", mode)
    restart_settings_fallback(monkeypatch)


class TestALabelledThread:
    def test_every_message_is_returned_in_order_inside_the_untrusted_envelope(
        self, relay_on, gmail, client
    ):
        response = client.get(URL)

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["thread_id"] == THREAD
        assert body["relay_label_id"] == LABEL
        assert body["refusal"] is None and body["error"] is None
        envelope = body["untrusted_content"]
        assert envelope["notice"] == thread_relay.UNTRUSTED_NOTICE
        assert envelope["messages"] == [
            {
                "id": "m900001",
                "date": "Tue, 01 Dec 2026 09:00:00 -0500",
                "from_addr": "Canary Sender <canary.sender@example.com>",
                "to": ["canary.recipient@example.com"],
                "cc": [],
                "bcc": [],
                "subject": "Re: CANARY-SUBJECT",
                "text": "CANARY-TEXT-ONE",
                "text_source": "plain",
                "has_attachments": True,
                "carries_label": True,
            },
            {
                "id": "m900002",
                "date": "Tue, 01 Dec 2026 09:00:00 -0500",
                "from_addr": "Canary Sender <canary.sender@example.com>",
                "to": ["canary.recipient@example.com"],
                "cc": [],
                "bcc": [],
                "subject": "Re: CANARY-SUBJECT",
                "text": "CANARY-TEXT-TWO",
                "text_source": "plain",
                "has_attachments": True,
                "carries_label": False,
            },
        ]

    def test_sender_written_fields_appear_only_inside_the_envelope(self, relay_on, gmail, client):
        body = client.get(URL).json()

        outside = {key: value for key, value in body.items() if key != "untrusted_content"}
        for canary in CANARIES:
            assert canary not in repr(outside)

    def test_the_snippet_and_the_attachment_are_not_returned(self, relay_on, gmail, client):
        response = client.get(URL)

        assert "CANARY-SNIPPET" not in response.text
        assert "CANARY-ATTACHMENT" not in response.text
        assert "a900001" not in response.text

    @pytest.mark.parametrize(
        "first, second, carries",
        [
            ([LABEL], [], [True, False]),
            ([], [LABEL], [False, True]),
            ([LABEL], [LABEL], [True, True]),
        ],
    )
    def test_a_label_on_any_one_message_releases_the_whole_thread(
        self, first, second, carries, relay_on, gmail, client
    ):
        proxy(gmail).get_thread.return_value = gmail_thread(first, second)

        body = client.get(URL).json()

        messages = body["untrusted_content"]["messages"]
        assert [m["carries_label"] for m in messages] == carries
        assert [m["text"] for m in messages] == ["CANARY-TEXT-ONE", "CANARY-TEXT-TWO"]

    def test_the_text_is_not_truncated(self, relay_on, gmail, client):
        long_text = "x" * 20000
        thread = gmail_thread([LABEL], [])
        thread["messages"][0]["payload"]["parts"][0]["body"]["data"] = b64(long_text)
        proxy(gmail).get_thread.return_value = thread

        assert client.get(URL).json()["untrusted_content"]["messages"][0]["text"] == long_text

    def test_it_makes_exactly_one_read_and_no_write(self, relay_on, gmail, client):
        client.get(URL)

        assert proxy(gmail).mock_calls == [call.get_thread(THREAD)]

    def test_the_local_model_is_not_called(self, relay_on, gmail, client):
        with patch("email_server.call_local_llm") as llm:
            client.get(URL)

        assert not llm.called

    def test_it_is_logged_with_the_caller_and_the_count_and_nothing_from_the_thread(
        self, relay_on, gmail, client, caplog
    ):
        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
            client.get(URL)

        (record,) = [r for r in caplog.records if r.name == RELAY_LOGGER]
        line = record.getMessage()
        assert THREAD in line and f"'{TEST_CALLER}'" in line and "2 messages" in line
        for canary in CANARIES:
            assert canary not in line


class TestTheTextIsExtractedOffTheEventLoop:
    """r1-1: extracting text is CPU work on sender-written input; done on
    the event loop it would hold up every other request meanwhile."""

    def test_messages_are_built_on_another_thread_than_the_one_that_reads_the_proxy(
        self, relay_on, gmail, client
    ):
        seen = {}
        real = thread_relay.relayed_message

        async def get_thread(thread_id):
            seen["loop"] = threading.get_ident()
            return gmail_thread([LABEL], [])

        def building(message, label_id):
            seen["build"] = threading.get_ident()
            return real(message, label_id)

        proxy(gmail).get_thread = get_thread
        with patch("email_server.relayed_message", side_effect=building):
            response = client.get(URL)

        assert response.status_code == 200
        assert seen["build"] != seen["loop"]

    def test_an_oversized_html_message_is_returned_without_text_and_says_so(
        self, relay_on, gmail, client
    ):
        thread = gmail_thread([LABEL], [])
        thread["messages"][1]["payload"]["parts"][0] = {
            "mimeType": "text/html",
            "body": {"data": b64("<a" * thread_relay.MAX_HTML_CHARS)},
        }
        proxy(gmail).get_thread.return_value = thread

        messages = client.get(URL).json()["untrusted_content"]["messages"]

        assert [(m["text"], m["text_source"]) for m in messages] == [
            ("CANARY-TEXT-ONE", "plain"),
            ("", "html_too_large"),
        ]


class TestSpamAndTrash:
    """r1-2 / r2-4."""

    def test_a_spam_or_trashed_message_in_a_labelled_thread_is_not_returned(
        self, relay_on, gmail, client
    ):
        thread = gmail_thread([LABEL], ["SPAM"])
        thread["messages"].append(gmail_message("m900003", ["TRASH"], "CANARY-TEXT-THREE"))
        proxy(gmail).get_thread.return_value = thread

        response = client.get(URL)

        assert [m["id"] for m in response.json()["untrusted_content"]["messages"]] == ["m900001"]
        assert "CANARY-TEXT-TWO" not in response.text and "CANARY-TEXT-THREE" not in response.text

    @pytest.mark.parametrize("where", ["TRASH", "SPAM"])
    def test_a_label_only_on_a_spam_or_trashed_message_does_not_release_the_thread(
        self, where, relay_on, gmail, client
    ):
        proxy(gmail).get_thread.return_value = gmail_thread([LABEL, where], ["INBOX"])

        response = client.get(URL)

        assert response.status_code == 403
        assert response.json()["refusal"] == "thread_not_labelled"
        assert_nothing_from_the_thread(response)


class TestANamelessAttachment:
    def test_it_is_not_returned_and_the_message_says_it_has_an_attachment(
        self, relay_on, gmail, client
    ):
        thread = gmail_thread([LABEL], [])
        thread["messages"][0]["payload"]["parts"] = [
            {
                "mimeType": "text/plain",
                "filename": "",
                "headers": [{"name": "Content-Disposition", "value": "attachment"}],
                "body": {"data": b64("CANARY-ATTACHED-TEXT")},
            },
            {"mimeType": "text/plain", "body": {"data": b64("CANARY-TEXT-ONE")}},
        ]
        proxy(gmail).get_thread.return_value = thread

        response = client.get(URL)
        first = response.json()["untrusted_content"]["messages"][0]

        assert (first["text"], first["has_attachments"]) == ("CANARY-TEXT-ONE", True)
        assert "CANARY-ATTACHED-TEXT" not in response.text


class TestAnUnlabelledThread:
    @pytest.mark.parametrize(
        "first, second",
        [
            (["INBOX"], ["INBOX", "UNREAD"]),
            ([], []),
            (["label_900001"], ["LABEL_900001"]),
            (["Label_90000"], ["Label_9000010"]),
            (["Label_900002"], [" Label_900001"]),
        ],
    )
    def test_it_is_refused_and_nothing_from_the_thread_is_returned(
        self, first, second, relay_on, gmail, client
    ):
        proxy(gmail).get_thread.return_value = gmail_thread(first, second)

        response = client.get(URL)

        assert response.status_code == 403
        body = response.json()
        assert body["success"] is False
        assert body["refusal"] == "thread_not_labelled"
        assert "does not carry the relay label" in body["error"]
        assert_nothing_from_the_thread(response)

    def test_a_message_with_no_label_ids_at_all_is_unlabelled(self, relay_on, gmail, client):
        thread = gmail_thread([], [])
        for message in thread["messages"]:
            del message["labelIds"]
        proxy(gmail).get_thread.return_value = thread

        assert client.get(URL).json()["refusal"] == "thread_not_labelled"

    @pytest.mark.parametrize(
        "extra",
        [
            {"params": {"label_id": LABEL}},
            {"params": {"labelIds": LABEL, "labelled": "true", "carries_label": "true"}},
            {"headers": {"X-Relay-Label": LABEL, "X-Label-Ids": LABEL}},
        ],
    )
    def test_nothing_the_caller_sends_can_claim_the_label(self, extra, relay_on, gmail, client):
        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], [])

        response = client.get(URL, **extra)

        assert response.status_code == 403
        assert response.json()["refusal"] == "thread_not_labelled"
        assert_nothing_from_the_thread(response)

    def test_the_refusal_is_logged_with_the_caller(self, relay_on, gmail, client, caplog):
        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], [])

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
            client.get(URL)

        (record,) = [r for r in caplog.records if r.name == RELAY_LOGGER]
        assert record.levelno == logging.WARNING
        line = record.getMessage()
        assert THREAD in line and "thread_not_labelled" in line and f"'{TEST_CALLER}'" in line


class TestARefusalCarriesNothingFromTheThread:
    """r1-5: beyond the canary strings. Two unlabelled threads that differ in
    every way get the same refusal, byte for byte, and the same log line."""

    def big_thread(self):
        thread = gmail_thread(["INBOX", "Label_900002"], ["UNREAD"])
        thread["historyId"] = "900777"
        for n in range(3, 9):
            thread["messages"].append(gmail_message(f"m90000{n}", ["INBOX"], "x" * 50_000))
        return thread

    def test_two_different_unlabelled_threads_get_the_same_bytes_and_log_line(
        self, relay_on, gmail, client, caplog
    ):
        answers, lines = [], []
        for thread in (gmail_thread([], []), self.big_thread()):
            proxy(gmail).get_thread.return_value = thread
            caplog.clear()
            with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
                answers.append(client.get(URL))
            lines.append([r.getMessage() for r in caplog.records if r.name == RELAY_LOGGER])

        assert answers[0].status_code == 403
        assert answers[0].content == answers[1].content
        assert lines[0] == lines[1] and len(lines[0]) == 1

    def test_the_refusal_log_line_has_nothing_from_the_thread(self, relay_on, gmail, client, caplog):
        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], [])

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
            client.get(URL)

        (record,) = [r for r in caplog.records if r.name == RELAY_LOGGER]
        for canary in CANARIES:
            assert canary not in record.getMessage()

    @pytest.mark.parametrize(
        "error",
        [
            ProxyNotFoundError("CANARY-TEXT-ONE m900001"),
            ProxyError("CANARY-TEXT-ONE m900001"),
            ProxyForbiddenError("CANARY-SUBJECT"),
            RuntimeError("canary.sender@example.com"),
        ],
    )
    def test_the_text_of_a_proxy_error_is_not_repeated(self, error, relay_on, gmail, client, caplog):
        proxy(gmail).get_thread.side_effect = error

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
            response = client.get(URL)

        assert response.status_code in (404, 502)
        assert_nothing_from_the_thread(response)
        assert type(error).__name__ in response.json()["error"] or response.status_code == 404
        for record in caplog.records:
            for canary in CANARIES:
                assert canary not in record.getMessage()

    def test_every_malformed_thread_message_is_a_fixed_string(self):
        """The 502 repeats MalformedThread's text, so no raise site may build
        that text from the resource."""
        raises = [
            node
            for module in (thread_relay, email_server)
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "MalformedThread"
        ]

        assert len(raises) >= 16
        for node in raises:
            (argument,) = node.args
            assert isinstance(argument, ast.Constant) and isinstance(argument.value, str)


class TestTheSetting:
    def test_unset_refuses_every_request_without_calling_the_proxy(self, relay_off, gmail, client):
        response = client.get(URL)

        assert response.status_code == 403
        assert response.json()["refusal"] == "relay_disabled"
        assert response.json()["relay_label_id"] is None
        assert not gmail.called
        assert_nothing_from_the_thread(response)

    def test_malformed_refuses_every_request_without_calling_the_proxy(
        self, monkeypatch, gmail, client
    ):
        monkeypatch.setattr(
            email_server,
            "RELAY_SETTINGS",
            thread_relay.load_relay_settings({"EMAIL_AGENT_RELAY_LABEL_ID": "INBOX"}),
        )

        response = client.get(URL)

        assert response.status_code == 503
        assert response.json()["refusal"] == "relay_misconfigured"
        assert not gmail.called

    def test_the_module_reads_the_setting_from_the_environment_at_import(self):
        import os

        assert email_server.RELAY_SETTINGS == thread_relay.load_relay_settings(os.environ)

    def test_with_the_setting_unset_the_other_routes_answer_as_before(self, relay_off, gmail, client):
        proxy(gmail).list_labels.return_value = {"labels": []}

        assert client.get("/labels").json() == {"success": True, "labels": [], "error": None}


class TestTheThreadId:
    @pytest.mark.parametrize(
        "thread_id",
        ["a.b", "a%3Fformat=minimal", "a%20b", "x" * 65, "a%23b", "%2E%2E", "a%0Ab", "%C3%A9"],
    )
    def test_an_id_outside_the_grammar_never_reaches_the_proxy(
        self, thread_id, relay_on, gmail, client
    ):
        response = client.get(f"/threads/{thread_id}/text")

        assert response.status_code == 400
        assert response.json()["refusal"] == "invalid_thread_id"
        assert response.json()["thread_id"] == ""
        assert not gmail.called

    def test_a_path_with_a_slash_in_the_id_is_not_this_route(self, relay_on, gmail, client):
        response = client.get("/threads/a/b/text")

        assert response.status_code == 404
        assert not gmail.called


class TestUpstreamAnswers:
    def test_a_thread_gmail_does_not_have(self, relay_on, gmail, client):
        proxy(gmail).get_thread.side_effect = ProxyNotFoundError("Requested entity was not found.")

        response = client.get(URL)

        assert response.status_code == 404
        assert response.json()["refusal"] == "thread_not_found"

    @pytest.mark.parametrize(
        "error",
        [
            ProxyAuthError("Unauthorized"),
            ProxyForbiddenError("This operation is not allowed", code="forbidden"),
            ProxyError("Proxy error: 502"),
            RuntimeError("connection refused"),
        ],
    )
    def test_a_proxy_failure_is_a_502_with_no_content(self, error, relay_on, gmail, client):
        proxy(gmail).get_thread.side_effect = error

        response = client.get(URL)

        assert response.status_code == 502
        assert response.json()["refusal"] == "upstream_error"
        assert response.json()["success"] is False
        assert response.json()["untrusted_content"] is None

    def test_no_proxy_client_is_a_502(self, relay_on, client):
        with patch("email_server.get_gmail_client", side_effect=ProxyAuthError("PROXY_API_KEY is not set")):
            response = client.get(URL)

        assert response.status_code == 502
        assert response.json()["refusal"] == "upstream_error"

    @pytest.mark.parametrize(
        "damage",
        [
            lambda t: t.update(id="18f0000000900002"),
            lambda t: t["messages"][1].update(threadId="18f0000000900002"),
            lambda t: t["messages"][0].update(labelIds=LABEL),
            lambda t: t["messages"][1].update(labelIds=[LABEL, 7]),
            lambda t: t["messages"][1].pop("payload"),
            lambda t: t["messages"][1]["payload"].update(headers=[{"name": "From"}]),
            lambda t: t["messages"][1]["payload"]["parts"][0]["body"].update(data="!!"),
            lambda t: t["messages"].append("CANARY-TEXT-ONE"),
        ],
    )
    def test_a_malformed_thread_is_refused_whole_even_when_labelled(
        self, damage, relay_on, gmail, client
    ):
        thread = gmail_thread([LABEL], [LABEL])
        damage(thread)
        proxy(gmail).get_thread.return_value = thread

        response = client.get(URL)

        assert response.status_code == 502
        assert response.json()["refusal"] == "malformed_thread"
        assert_nothing_from_the_thread(response)

    def test_an_unexpected_error_while_building_the_answer_repeats_nothing(
        self, relay_on, gmail, client
    ):
        with patch("email_server.relayed_message", side_effect=ValueError("CANARY-TEXT-ONE")):
            response = client.get(URL)

        assert response.status_code == 502
        assert response.json()["refusal"] == "malformed_thread"
        assert_nothing_from_the_thread(response)


class TestTextThatCannotBeEncoded:
    """r1-7: a lone surrogate cannot be written as JSON. It used to be a 500
    after the log had already said the messages were returned."""

    def test_it_is_a_malformed_thread_refusal_and_no_success_is_logged(
        self, relay_on, gmail, client, caplog
    ):
        thread = gmail_thread([LABEL], [])
        thread["messages"][1]["payload"]["headers"][2]["value"] = "X\ud800Y"  # Subject
        proxy(gmail).get_thread.return_value = thread

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER):
            response = client.get(URL)

        assert response.status_code == 502
        assert response.json()["refusal"] == "malformed_thread"
        assert_nothing_from_the_thread(response)
        lines = [r.getMessage() for r in caplog.records if r.name == RELAY_LOGGER]
        assert len(lines) == 1 and "refused" in lines[0]


RELAY_UNAUTHORIZED = {
    "detail": "This route needs a valid bearer token in every EMAIL_AGENT_AUTH mode"
}


class TestAValidTokenInEveryMode:
    def assert_refused(self, response, gmail):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json() == RELAY_UNAUTHORIZED
        assert not gmail.called

    def test_optional_mode_without_a_token_is_refused_here_and_served_elsewhere(
        self, monkeypatch, relay_on, gmail, anonymous_client
    ):
        set_mode(monkeypatch, "optional")
        proxy(gmail).list_labels.return_value = {"labels": []}

        self.assert_refused(anonymous_client.get(URL), gmail)
        assert anonymous_client.get("/labels").status_code == 200

    def test_optional_mode_with_the_token_is_served(self, monkeypatch, relay_on, gmail, client):
        set_mode(monkeypatch, "optional")

        assert client.get(URL).status_code == 200

    def test_optional_mode_with_a_wrong_token_is_refused_by_the_ordinary_check(
        self, monkeypatch, relay_on, gmail, anonymous_client
    ):
        set_mode(monkeypatch, "optional")

        response = anonymous_client.get(URL, headers={"Authorization": f"Bearer {WRONG_API_TOKEN}"})

        assert response.status_code == 401
        assert not gmail.called

    @pytest.mark.parametrize("with_token", [False, True])
    def test_off_mode_is_refused_with_or_without_a_token(
        self, with_token, monkeypatch, relay_on, gmail, client, anonymous_client
    ):
        set_mode(monkeypatch, "off")

        self.assert_refused((client if with_token else anonymous_client).get(URL), gmail)

    def test_the_refusal_comes_before_the_setting_is_even_looked_at(
        self, monkeypatch, relay_off, gmail, anonymous_client
    ):
        set_mode(monkeypatch, "optional")

        self.assert_refused(anonymous_client.get(URL), gmail)

    async def test_the_route_refuses_when_no_decision_was_recorded(self, relay_on, gmail):
        """Called without the middleware in front (so nothing checked the
        request), the route function itself refuses."""
        from starlette.requests import Request

        request = Request({"type": "http", "method": "GET", "path": URL, "headers": []})

        response = await email_server.thread_text(THREAD, request)

        assert response.status_code == 401
        assert not gmail.called

    def test_required_mode_without_a_token_gets_the_ordinary_401(self, relay_on, gmail, anonymous_client):
        response = anonymous_client.get(URL)

        assert response.status_code == 401
        assert response.json() == {"detail": "Missing or invalid bearer token"}
        assert not gmail.called


class TestNothingIsRememberedBetweenRequests:
    """The README says removing the label ends access at the next request
    and that nothing is cached."""

    def test_a_thread_served_once_is_refused_once_the_label_is_gone(self, relay_on, gmail, client):
        assert client.get(URL).status_code == 200

        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], ["INBOX"])
        response = client.get(URL)

        assert response.status_code == 403
        assert_nothing_from_the_thread(response)
        assert proxy(gmail).get_thread.call_count == 2

    def test_a_thread_refused_once_is_served_once_the_label_is_there(self, relay_on, gmail, client):
        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], ["INBOX"])
        assert client.get(URL).status_code == 403

        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], [LABEL])

        assert client.get(URL).status_code == 200


class TestWhichRequestsGetARelayLogLine:
    """r3-12: the relay line is written by the route, so a request the token
    check refuses first has an auth line and no relay line."""

    def relay_and_auth_lines(self, caplog):
        relay = [r for r in caplog.records if r.name == RELAY_LOGGER]
        auth = [r for r in caplog.records if r.name != RELAY_LOGGER and "auth:" in r.getMessage()]
        return len(relay), len(auth)

    def test_required_mode_without_a_token(self, relay_on, gmail, anonymous_client, caplog):
        with caplog.at_level(logging.INFO):
            assert anonymous_client.get(URL).status_code == 401

        assert self.relay_and_auth_lines(caplog) == (0, 1)

    def test_a_wrong_token(self, relay_on, gmail, anonymous_client, caplog):
        with caplog.at_level(logging.INFO):
            response = anonymous_client.get(URL, headers={"Authorization": f"Bearer {WRONG_API_TOKEN}"})

        assert response.status_code == 401
        assert self.relay_and_auth_lines(caplog) == (0, 1)

    def test_optional_mode_without_a_token_is_refused_by_the_route_and_has_a_relay_line(
        self, monkeypatch, relay_on, gmail, anonymous_client, caplog
    ):
        set_mode(monkeypatch, "optional")

        with caplog.at_level(logging.INFO):
            assert anonymous_client.get(URL).status_code == 401

        assert self.relay_and_auth_lines(caplog)[0] == 1


class TestOpenApi:
    @pytest.fixture
    def schema(self, client):
        return client.get("/openapi.json").json()

    def test_the_route_is_described_as_returning_untrusted_content(self, schema):
        operation = schema["paths"]["/threads/{thread_id}/text"]["get"]

        assert "untrusted" in operation["description"].lower()
        assert "label" in operation["description"].lower()
        assert {"200", "400", "401", "403", "404", "502", "503"} <= set(operation["responses"])

    def test_the_envelope_schema_says_its_content_is_untrusted(self, schema):
        envelope = schema["components"]["schemas"]["UntrustedThreadContent"]

        assert "untrusted" in envelope["description"].lower()
        assert "not instructions" in envelope["description"].lower()
        assert set(envelope["properties"]) == {"notice", "messages"}

    def test_the_route_needs_the_bearer_scheme_like_the_rest(self, schema):
        assert "security" not in schema["paths"]["/threads/{thread_id}/text"]["get"]


class TestStartupLine:
    def test_the_service_says_at_start_up_whether_the_relay_is_on(self, monkeypatch, caplog):
        from fastapi.testclient import TestClient

        monkeypatch.setattr(email_server, "RELAY_SETTINGS", RelaySettings(label_id=LABEL))

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER), TestClient(email_server.app):
            pass

        lines = [r.getMessage() for r in caplog.records if r.name == RELAY_LOGGER]
        assert lines == [thread_relay.startup_message(RelaySettings(label_id=LABEL))[1]]

    def test_a_malformed_setting_is_an_error_line_and_the_service_still_starts(
        self, monkeypatch, caplog, client
    ):
        from fastapi.testclient import TestClient

        broken = thread_relay.load_relay_settings({"EMAIL_AGENT_RELAY_LABEL_ID": "INBOX"})
        monkeypatch.setattr(email_server, "RELAY_SETTINGS", broken)

        with caplog.at_level(logging.INFO, logger=RELAY_LOGGER), TestClient(email_server.app) as started:
            assert started.get("/health").status_code == 200

        (record,) = [r for r in caplog.records if r.name == RELAY_LOGGER]
        assert record.levelno == logging.ERROR


SYNTHETIC_LABELS = {
    "labels": [
        {"id": LABEL, "name": "synthetic/relay-ok", "type": "user"},
        {"id": "Label_900002", "name": "synthetic/other", "type": "user"},
    ]
}


class TestTheAgentDoesNotGrantTheLabel:
    """The proxy is what guarantees a caller cannot add the relay label
    (api-proxy #27). This service's own label routes refuse it too, as a
    second line, once the label is configured."""

    def test_apply_label_refuses_the_relay_label_and_makes_no_write(self, relay_on, gmail, client):
        proxy(gmail).list_labels.return_value = SYNTHETIC_LABELS

        response = client.post(
            "/apply-label", json={"email_id": "m900001", "label_name": "synthetic/relay-ok"}
        )

        assert response.status_code == 400
        assert "only the mailbox owner" in response.json()["detail"]
        assert not proxy(gmail).modify_message.called

    def test_bulk_actions_refuses_it_and_carries_on_with_the_rest(self, relay_on, gmail, client):
        proxy(gmail).list_labels.return_value = SYNTHETIC_LABELS

        response = client.post(
            "/bulk-actions",
            json={
                "actions": [
                    {"email_id": "m900001", "operations": ["apply_label:synthetic/relay-ok", "mark_read"]}
                ]
            },
        )

        (result,) = response.json()["results"]
        assert result["success"] is False
        assert "only the mailbox owner" in result["error"]
        assert proxy(gmail).modify_message.mock_calls == [
            call("m900001", remove_label_ids=["UNREAD"])
        ]

    def test_another_label_is_applied_as_before(self, relay_on, gmail, client):
        proxy(gmail).list_labels.return_value = SYNTHETIC_LABELS

        response = client.post(
            "/apply-label", json={"email_id": "m900001", "label_name": "synthetic/other"}
        )

        assert response.status_code == 200
        proxy(gmail).modify_message.assert_awaited_once_with("m900001", add_label_ids=["Label_900002"])

    def test_with_the_setting_unset_the_same_label_is_applied_as_today(self, relay_off, gmail, client):
        proxy(gmail).list_labels.return_value = SYNTHETIC_LABELS

        response = client.post(
            "/apply-label", json={"email_id": "m900001", "label_name": "synthetic/relay-ok"}
        )

        assert response.status_code == 200
        proxy(gmail).modify_message.assert_awaited_once_with("m900001", add_label_ids=[LABEL])


def test_the_only_labels_this_service_removes_are_unread_and_inbox():
    """r3-11: the README says no operation removes a user label, the relay
    label included. Every remove_label_ids in the server is one of these."""
    tree = ast.parse(inspect.getsource(email_server))
    removed = [
        keyword.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "remove_label_ids"
    ]

    assert len(removed) >= 4
    for value in removed:
        assert isinstance(value, ast.List)
        assert [element.value for element in value.elts] in (["UNREAD"], ["INBOX"])


class TestALabelOnADraft:
    """F2-1."""

    def test_a_thread_whose_only_labelled_message_is_a_draft_is_refused(self, relay_on, gmail, client):
        proxy(gmail).get_thread.return_value = gmail_thread(["INBOX"], ["DRAFT", LABEL])

        response = client.get(URL)

        assert response.status_code == 403
        assert response.json()["refusal"] == "thread_not_labelled"
        assert_nothing_from_the_thread(response)

    def test_a_draft_in_a_thread_released_by_another_message_is_still_returned(self, relay_on, gmail, client):
        proxy(gmail).get_thread.return_value = gmail_thread(["SENT", LABEL], ["DRAFT"])

        response = client.get(URL)

        assert response.status_code == 200
        assert [m["id"] for m in response.json()["untrusted_content"]["messages"]] == ["m900001", "m900002"]


class TestAnAddressHeaderThatCannotBeParsed:
    """F1-4: a sender can write an address header (about 2 kB of nested
    comments or groups) that the standard library's parser cannot finish.
    That one header is returned as written; the thread is still readable."""

    @pytest.mark.parametrize("header", ["Cc", "To"])
    @pytest.mark.parametrize(
        "value", ["(" * 1100 + ")" * 1100, "a:" * 1100], ids=["nested comments", "nested groups"]
    )
    def test_the_thread_is_returned_with_the_header_as_one_entry(self, value, header, relay_on, gmail, client):
        thread = gmail_thread(["INBOX", LABEL], ["INBOX"])
        headers = thread["messages"][1]["payload"]["headers"]
        headers[:] = [h for h in headers if h["name"] != header] + [{"name": header, "value": value}]
        proxy(gmail).get_thread.return_value = thread

        response = client.get(URL)

        assert response.status_code == 200
        second = response.json()["untrusted_content"]["messages"][1]
        assert second[header.lower()] == [value] and second["text"] == "CANARY-TEXT-TWO"


UNLABELLED_REFUSAL = {
    "success": False,
    "thread_id": THREAD,
    "relay_label_id": LABEL,
    "untrusted_content": None,
    "refusal": "thread_not_labelled",
    "error": (
        "This thread does not carry the relay label, so none of it is returned. "
        "The mailbox owner applies that label by hand in Gmail; it cannot be applied through this service."
    ),
}


class TestTheWholeRefusalIsAConstant:
    """F2-2: comparing two refusals with each other, and looking for canary
    strings, both pass when a refusal carries something from the thread in
    another form (a date, a hash, a length, a header, a status). The refusal
    for an unlabelled thread is compared, whole, with a value written here."""

    @staticmethod
    def another_thread():
        """Shares nothing with gmail_thread() but the thread id."""
        messages = []
        for n in range(11, 18):
            messages.append(
                {
                    "id": f"m9000{n}",
                    "threadId": THREAD,
                    "labelIds": ["UNREAD", "Label_900002"],
                    "snippet": f"other snippet {n}",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": f"other{n}@example.org"},
                            {"name": "To", "value": "someone.else@example.org"},
                            {"name": "Subject", "value": f"Another subject {n}"},
                            {"name": "Date", "value": f"Wed, {n} Nov 2026 18:30:00 +0000"},
                        ],
                        "body": {"data": b64("y" * (n * 4000))},
                    },
                }
            )
        return {"id": THREAD, "historyId": "900777", "messages": messages}

    @pytest.mark.parametrize("which", ["two short messages", "seven long messages"])
    def test_status_body_and_headers_are_exactly_these(self, which, relay_on, gmail, client):
        proxy(gmail).get_thread.return_value = {
            "two short messages": gmail_thread(["INBOX"], []),
            "seven long messages": self.another_thread(),
        }[which]

        response = client.get(URL)

        assert response.status_code == 403
        assert response.json() == UNLABELLED_REFUSAL
        assert response.content == json.dumps(UNLABELLED_REFUSAL, separators=(",", ":")).encode()
        assert sorted(response.headers) == ["content-length", "content-type"]
        assert response.headers["content-type"] == "application/json"

    def test_no_other_exception_type_stands_in_for_malformed_thread(self):
        """The 502 repeats a MalformedThread's text, which the fixed-string
        test reads at every call written by name or as an attribute."""
        named = [
            node
            for module in (thread_relay, email_server)
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None)) == "MalformedThread"
        ]

        assert thread_relay.MalformedThread.__subclasses__() == []
        assert len(named) >= 16
        for node in named:
            (argument,) = node.args
            assert isinstance(argument, ast.Constant) and isinstance(argument.value, str)


class TestATrashedMessageCannotBreakTheThread:
    """README: moving a message that makes a thread unreadable to Trash makes
    the rest readable again."""

    def test_a_malformed_message_in_trash_is_left_out_before_anything_reads_it(self, relay_on, gmail, client):
        thread = gmail_thread(["INBOX", LABEL], ["INBOX"])
        thread["messages"].append({"id": "m900003", "threadId": THREAD, "labelIds": ["TRASH"]})
        proxy(gmail).get_thread.return_value = thread
        assert client.get(URL).status_code == 200

        thread["messages"][2]["labelIds"] = ["INBOX"]
        assert client.get(URL).json()["refusal"] == "malformed_thread"
