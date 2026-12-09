"""The relay decisions on their own: the setting, the thread id grammar, the
label check and the text extraction. Pure functions over values; no
application, no proxy. All data here is synthetic."""

import base64
import logging
import re
from pathlib import Path

import pytest

import thread_relay
from thread_relay import (
    MalformedThread,
    RelaySettings,
    extract_text,
    html_to_text,
    is_valid_thread_id,
    load_relay_settings,
    relayed_message,
    startup_message,
    thread_carries_label,
    thread_messages,
)

LABEL = "Label_900001"
THREAD = "18f0000000900001"


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode()


def message(message_id, labels, *, thread_id=THREAD, payload=None):
    resource = {
        "id": message_id,
        "threadId": thread_id,
        "payload": payload
        if payload is not None
        else {"mimeType": "text/plain", "headers": [], "body": {"data": b64("hello")}},
    }
    if labels is not None:
        resource["labelIds"] = labels
    return resource


def thread(*messages, thread_id=THREAD):
    return {"id": thread_id, "messages": list(messages)}


class TestSetting:
    @pytest.mark.parametrize("environ", [{}, {"EMAIL_AGENT_RELAY_LABEL_ID": ""}, {"EMAIL_AGENT_RELAY_LABEL_ID": "   "}])
    def test_unset_or_empty_is_disabled_with_no_problem(self, environ):
        settings = load_relay_settings(environ)

        assert settings == RelaySettings(label_id=None, problem=None)
        assert not settings.enabled

    @pytest.mark.parametrize("value", ["Label_1", "Label_4896464829020374438", "Label_ab-C_9", "  Label_900001  "])
    def test_a_user_label_id_enables_it(self, value):
        settings = load_relay_settings({"EMAIL_AGENT_RELAY_LABEL_ID": value})

        assert settings.label_id == value.strip()
        assert settings.problem is None
        assert settings.enabled

    @pytest.mark.parametrize(
        "value",
        [
            "INBOX",
            "UNREAD",
            "SENT",
            "IMPORTANT",
            "STARRED",
            "CATEGORY_PERSONAL",
            "assistant/relay-ok",
            "label_900001",
            "Label_",
            "Label_9 00001",
            "Label_900001,Label_900002",
            "Label_" + "9" * 65,
            "Label_9\n00001",
            "xLabel_900001",
        ],
    )
    def test_anything_that_is_not_one_user_label_id_is_disabled_with_a_problem(self, value):
        settings = load_relay_settings({"EMAIL_AGENT_RELAY_LABEL_ID": value})

        assert settings.label_id is None
        assert settings.problem
        assert not settings.enabled

    def test_the_problem_does_not_repeat_the_value(self):
        settings = load_relay_settings({"EMAIL_AGENT_RELAY_LABEL_ID": "not-a-label-id-zzz"})

        assert "not-a-label-id-zzz" not in settings.problem
        assert "EMAIL_AGENT_RELAY_LABEL_ID" in settings.problem

    def test_startup_message_for_each_state(self):
        off = startup_message(RelaySettings(None, None))
        on = startup_message(RelaySettings(LABEL, None))
        bad = startup_message(RelaySettings(None, "EMAIL_AGENT_RELAY_LABEL_ID is not a label id"))

        assert off[0] == logging.INFO and "off" in off[1]
        assert on[0] == logging.INFO and LABEL in on[1]
        assert bad[0] == logging.ERROR and "is not a label id" in bad[1]


class TestThreadId:
    @pytest.mark.parametrize("value", ["18f0000000900001", "a", "A-b_9", "x" * 64])
    def test_accepts_plain_ids(self, value):
        assert is_valid_thread_id(value)

    @pytest.mark.parametrize(
        "value",
        ["", "x" * 65, "a/b", "a?format=minimal", "a b", "..", "a.b", "a%2Fb", "a\n", "a#b", "é", None, 5],
    )
    def test_refuses_everything_else(self, value):
        assert not is_valid_thread_id(value)


class TestThreadMessages:
    def test_returns_the_messages_in_order(self):
        first, second = message("m900001", [LABEL]), message("m900002", [])

        assert thread_messages(thread(first, second), THREAD) == [first, second]

    @pytest.mark.parametrize(
        "resource",
        [
            None,
            [],
            "thread",
            {},
            {"id": THREAD},
            {"id": THREAD, "messages": "m"},
            {"id": THREAD, "messages": [None]},
            {"id": THREAD, "messages": ["m900001"]},
            {"id": "18f0000000900002", "messages": []},
            {"id": THREAD, "messages": [{"id": "", "threadId": THREAD}]},
            {"id": THREAD, "messages": [{"id": 7, "threadId": THREAD}]},
            {"id": THREAD, "messages": [{"id": "m900001"}]},
            {"id": THREAD, "messages": [{"id": "m900001", "threadId": "18f0000000900002"}]},
        ],
    )
    def test_a_resource_of_another_shape_is_malformed(self, resource):
        with pytest.raises(MalformedThread):
            thread_messages(resource, THREAD)

    def test_a_thread_with_no_messages_is_malformed(self):
        with pytest.raises(MalformedThread):
            thread_messages(thread(), THREAD)

    @pytest.mark.parametrize("labels", ["Label_900001", [LABEL, 5], [None], {"a": 1}, 3, [[LABEL]]])
    def test_label_ids_that_are_not_a_list_of_strings_are_malformed(self, labels):
        with pytest.raises(MalformedThread):
            thread_messages(thread(message("m900001", labels)), THREAD)

    def test_a_message_without_label_ids_has_none(self):
        (only,) = thread_messages(thread(message("m900001", None)), THREAD)

        assert not thread_carries_label([only], LABEL)

    def test_the_error_repeats_nothing_from_the_resource(self):
        bad = thread(message("m900001", [LABEL], thread_id="18f0000000900777"))

        with pytest.raises(MalformedThread) as error:
            thread_messages(bad, THREAD)

        assert "900777" not in str(error.value) and "m900001" not in str(error.value)


class TestCarriesLabel:
    def test_a_label_on_any_one_message_counts(self):
        unlabelled = message("m900001", ["INBOX"])
        labelled = message("m900002", ["INBOX", LABEL])

        assert thread_carries_label([labelled, unlabelled], LABEL)
        assert thread_carries_label([unlabelled, labelled], LABEL)
        assert thread_carries_label([unlabelled, unlabelled, labelled, unlabelled], LABEL)

    def test_no_message_with_the_label_does_not(self):
        assert not thread_carries_label([message("m900001", ["INBOX"]), message("m900002", [])], LABEL)

    @pytest.mark.parametrize(
        "other",
        ["label_900001", "LABEL_900001", "Label_90000", "Label_9000010", " Label_900001", "Label_900001 ", "Label_900002"],
    )
    def test_only_the_exact_id_matches(self, other):
        assert not thread_carries_label([message("m900001", [other])], LABEL)

    @pytest.mark.parametrize("label_id", [None, ""])
    def test_no_configured_label_matches_nothing(self, label_id):
        assert not thread_carries_label([message("m900001", ["", LABEL])], label_id)


class TestSpamAndTrash:
    """r1-2 / r2-4: a message in Spam or Trash is one the owner has not seen
    or has thrown away. It neither grants the thread nor is returned."""

    def test_messages_in_spam_or_trash_are_left_out(self):
        kept, spam, trash = message("m900001", ["INBOX"]), message("m900002", ["SPAM"]), message("m900003", [LABEL, "TRASH"])

        assert thread_relay.outside_spam_and_trash([kept, spam, trash]) == [kept]

    def test_a_label_on_a_trashed_message_does_not_grant_the_thread(self):
        messages = [message("m900001", ["INBOX"]), message("m900002", [LABEL, "TRASH"])]

        assert not thread_carries_label(thread_relay.outside_spam_and_trash(messages), LABEL)

    def test_drafts_and_sent_messages_stay(self):
        messages = [message("m900001", ["SENT", LABEL]), message("m900002", ["DRAFT"])]

        assert thread_relay.outside_spam_and_trash(messages) == messages

    def test_only_the_exact_system_ids_count(self):
        messages = [message("m900001", ["spam"]), message("m900002", ["Label_TRASH"])]

        assert thread_relay.outside_spam_and_trash(messages) == messages


class TestExtractText:
    def test_a_single_plain_part(self):
        payload = {"mimeType": "text/plain", "body": {"data": b64("Thursday works.")}}

        assert extract_text(payload) == ("Thursday works.", "plain")

    def test_a_body_with_no_mime_type_is_read_as_plain(self):
        assert extract_text({"body": {"data": b64("bare")}}) == ("bare", "plain")

    def test_plain_is_preferred_to_html_whatever_the_order(self):
        html = {"mimeType": "text/html", "body": {"data": b64("<p>markup</p>")}}
        plain = {"mimeType": "text/plain", "body": {"data": b64("plain")}}

        for parts in ([html, plain], [plain, html]):
            assert extract_text({"mimeType": "multipart/alternative", "parts": parts}) == ("plain", "plain")

    def test_plain_is_found_in_nested_multiparts(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "multipart/related",
                    "parts": [
                        {
                            "mimeType": "multipart/alternative",
                            "parts": [
                                {"mimeType": "text/html", "body": {"data": b64("<b>x</b>")}},
                                {"mimeType": "text/plain", "body": {"data": b64("nested")}},
                            ],
                        }
                    ],
                },
                {"mimeType": "application/pdf", "filename": "synthetic.pdf", "body": {"attachmentId": "a900001"}},
            ],
        }

        assert extract_text(payload) == ("nested", "plain")

    def test_html_only_has_its_markup_removed(self):
        payload = {"mimeType": "text/html", "body": {"data": b64("<p>One</p><p>Two &amp; three</p>")}}

        text, source = extract_text(payload)

        assert source == "html"
        assert text == "One\n\nTwo & three"

    def test_a_text_attachment_is_not_the_message_text(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/plain", "filename": "notes.txt", "body": {"data": b64("attached file")}},
                {"mimeType": "text/plain", "filename": "", "body": {"data": b64("the message")}},
            ],
        }

        assert extract_text(payload) == ("the message", "plain")

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"mimeType": "multipart/mixed", "parts": []},
            {"mimeType": "application/pdf", "filename": "synthetic.pdf", "body": {"attachmentId": "a900001"}},
            {"mimeType": "text/plain", "body": {"size": 0}},
            {"mimeType": "text/plain", "body": {"attachmentId": "a900002"}},
        ],
    )
    def test_no_text_part_gives_empty_text(self, payload):
        assert extract_text(payload) == ("", "none")

    def test_data_without_padding_is_decoded(self):
        data = b64("ab").rstrip("=")

        assert extract_text({"mimeType": "text/plain", "body": {"data": data}}) == ("ab", "plain")

    def test_bytes_that_are_not_utf8_are_replaced_not_refused(self):
        data = base64.urlsafe_b64encode(b"caf\xe9").decode()

        assert extract_text({"mimeType": "text/plain", "body": {"data": data}}) == ("caf�", "plain")

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            "payload",
            {"mimeType": "text/plain", "body": {"data": "!!not base64!!"}},
            {"mimeType": "text/plain", "body": {"data": 5}},
            {"mimeType": "text/plain", "body": "x"},
            {"mimeType": "multipart/mixed", "parts": "x"},
            {"mimeType": "multipart/mixed", "parts": [None]},
            {"mimeType": 5, "body": {"data": b64("x")}},
        ],
    )
    def test_a_payload_of_another_shape_is_malformed(self, payload):
        with pytest.raises(MalformedThread):
            extract_text(payload)

    def test_parts_nested_too_deep_are_malformed_not_a_crash(self):
        payload = {"mimeType": "text/plain", "body": {"data": b64("deep")}}
        for _ in range(200):
            payload = {"mimeType": "multipart/mixed", "parts": [payload]}

        with pytest.raises(MalformedThread):
            extract_text(payload)


ATTACHED_TEXT = {
    "mimeType": "text/plain",
    "filename": "",
    "headers": [{"name": "Content-Disposition", "value": "Attachment"}],
    "body": {"data": b64("ATTACHED-TEXT-FILE")},
}
BODY_TEXT = {"mimeType": "text/plain", "body": {"data": b64("the body")}}


class TestANamelessAttachment:
    """r1-3: a part sent as an attachment is not the message's text, with or
    without a file name."""

    def test_it_is_not_taken_for_the_body(self):
        payload = {"mimeType": "multipart/mixed", "parts": [ATTACHED_TEXT, BODY_TEXT]}

        assert extract_text(payload) == ("the body", "plain")

    def test_alone_it_leaves_the_message_without_text(self):
        assert extract_text({"mimeType": "multipart/mixed", "parts": [ATTACHED_TEXT]}) == ("", "none")

    def test_the_message_is_reported_as_having_an_attachment(self):
        payload = {"mimeType": "multipart/mixed", "parts": [BODY_TEXT, {"mimeType": "multipart/mixed", "parts": [ATTACHED_TEXT]}]}

        assert thread_relay.has_attachment_part(payload) is True
        assert thread_relay.has_attachment_part({"mimeType": "multipart/mixed", "parts": [BODY_TEXT]}) is False

    def test_an_inline_part_is_still_the_body(self):
        inline = {**BODY_TEXT, "headers": [{"name": "Content-Disposition", "value": "inline"}]}

        assert extract_text(inline) == ("the body", "plain")
        assert thread_relay.has_attachment_part(inline) is False


class TestANamedInlinePart:
    """r2n-6: a part with a file name is not taken for the body, so the
    message must say it has an attachment, inline or not."""

    def test_its_text_is_left_out_and_it_is_reported(self):
        part = {
            "mimeType": "text/plain",
            "filename": "note.txt",
            "headers": [{"name": "Content-Disposition", "value": "inline; filename=note.txt"}],
            "body": {"data": b64("in the file")},
        }

        for payload in (part, {"mimeType": "multipart/mixed", "parts": [part]}):
            assert extract_text(payload) == ("", "none")
            assert thread_relay.has_attachment_part(payload) is True


class TestHtmlToText:
    def test_script_style_and_head_are_dropped(self):
        html = (
            "<html><head><title>t</title><style>p{color:red}</style></head>"
            "<body><script>alert(1)</script><p>Kept</p></body></html>"
        )

        assert html_to_text(html) == "Kept"

    def test_breaks_and_blocks_become_line_breaks(self):
        assert html_to_text("a<br>b<div>c</div><ul><li>d</li><li>e</li></ul>") == "a\nb\n\nc\n\nd\n\ne"

    def test_entities_are_decoded_and_runs_of_spaces_collapsed(self):
        assert html_to_text("<p>a&nbsp;&lt;b&gt;   c\n d</p>") == "a <b> c d"

    def test_unclosed_markup_does_not_raise(self):
        assert html_to_text("<p>open <b>bold <script>never closed") == "open bold"


class TestAnOversizedHtmlBody:
    """r1-1: the standard library's HTML parser is slow on crafted markup on
    some Python versions, so an HTML body over the limit is not parsed."""

    def test_the_limit_is_no_higher_than_the_one_that_was_measured(self):
        """r2n-5, corrected by F1-3: on an affected interpreter crafted
        markup of 50,000 characters was measured at about 3 s for '<a' and
        23 to 30 s for '<a/' or '<a' with a line break (at 250,000, '<a'
        alone took about 65 s). This pins the constant; it measures nothing."""
        assert thread_relay.MAX_HTML_CHARS <= 50_000

    def test_html_over_the_limit_is_not_parsed_and_says_so(self, monkeypatch):
        monkeypatch.setattr(thread_relay, "html_to_text", lambda html: pytest.fail("parsed"))
        html = "<a" * (thread_relay.MAX_HTML_CHARS // 2 + 1)

        assert extract_text({"mimeType": "text/html", "body": {"data": b64(html)}}) == ("", "html_too_large")

    def test_html_at_the_limit_is_parsed(self):
        html = "<p>kept</p>" + " " * (thread_relay.MAX_HTML_CHARS - len("<p>kept</p>"))

        assert extract_text({"mimeType": "text/html", "body": {"data": b64(html)}}) == ("kept", "html")

    def test_a_plain_part_is_returned_whatever_the_size_of_the_html_beside_it(self):
        html = {"mimeType": "text/html", "body": {"data": b64("<a" * thread_relay.MAX_HTML_CHARS)}}
        plain = {"mimeType": "text/plain", "body": {"data": b64("plain")}}

        assert extract_text({"mimeType": "multipart/alternative", "parts": [html, plain]}) == ("plain", "plain")


class TestRelayedMessage:
    def test_headers_text_and_whether_it_carries_the_label(self):
        resource = message(
            "m900001",
            ["INBOX", LABEL],
            payload={
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Alex Sender <alex@example.com>"},
                    {"name": "to", "value": '"Owner, The" <owner@example.com>, second@example.com'},
                    {"name": "Cc", "value": "copy@example.com"},
                    {"name": "Bcc", "value": "hidden@example.com"},
                    {"name": "Subject", "value": "Re: Planning meeting"},
                    {"name": "Date", "value": "Tue, 01 Dec 2026 09:00:00 -0500"},
                ],
                "body": {"data": b64("Thursday works for me.")},
            },
        )

        assert relayed_message(resource, LABEL) == {
            "id": "m900001",
            "date": "Tue, 01 Dec 2026 09:00:00 -0500",
            "from_addr": "Alex Sender <alex@example.com>",
            "to": ['"Owner, The" <owner@example.com>', "second@example.com"],
            "cc": ["copy@example.com"],
            "bcc": ["hidden@example.com"],
            "subject": "Re: Planning meeting",
            "text": "Thursday works for me.",
            "text_source": "plain",
            "carries_label": True,
        }

    def test_missing_headers_are_empty_and_the_label_is_per_message(self):
        result = relayed_message(message("m900002", ["INBOX"]), LABEL)

        assert result["from_addr"] == "" and result["to"] == [] and result["subject"] == ""
        assert result["carries_label"] is False

    @pytest.mark.parametrize("headers", ["x", [None], [{"name": "From"}], [{"value": "x"}], [{"name": 5, "value": "x"}], [{"name": "From", "value": 5}]])
    def test_headers_of_another_shape_are_malformed(self, headers):
        resource = message("m900001", [LABEL], payload={"mimeType": "text/plain", "headers": headers, "body": {"data": b64("x")}})

        with pytest.raises(MalformedThread):
            relayed_message(resource, LABEL)

    def test_a_message_with_no_payload_is_malformed(self):
        resource = {"id": "m900001", "threadId": THREAD, "labelIds": [LABEL]}

        with pytest.raises(MalformedThread):
            relayed_message(resource, LABEL)


def test_the_notice_says_the_content_is_untrusted_data_not_instructions():
    notice = thread_relay.UNTRUSTED_NOTICE

    assert notice.startswith("UNTRUSTED CONTENT")
    assert "not instructions" in notice


def test_the_notice_names_the_fields_the_senders_did_not_write():
    """r3-13: the notice and the message model say the same thing about
    which fields are the service's own."""
    notice = thread_relay.UNTRUSTED_NOTICE

    assert "Every field" not in notice
    for name in ("id", "text_source", "has_attachments", "carries_label"):
        assert f"`{name}`" in notice


class TestASecondHandAppliedLabel:
    """The setting loader and the label check are not tied to the relay
    label: another hand-applied label with its own meaning uses the same
    two functions under its own setting name."""

    def test_the_loader_reads_the_setting_it_is_given(self):
        environ = {"EMAIL_AGENT_RELAY_LABEL_ID": LABEL, "EMAIL_AGENT_OTHER_LABEL_ID": "Label_900002"}

        other = thread_relay.load_label_setting(environ, "EMAIL_AGENT_OTHER_LABEL_ID")

        assert other.label_id == "Label_900002"
        assert load_relay_settings(environ).label_id == LABEL

    def test_a_problem_names_the_setting_it_is_about(self):
        other = thread_relay.load_label_setting(
            {"EMAIL_AGENT_OTHER_LABEL_ID": "INBOX"}, "EMAIL_AGENT_OTHER_LABEL_ID"
        )

        assert not other.enabled
        assert "EMAIL_AGENT_OTHER_LABEL_ID" in other.problem

    def test_the_ids_no_caller_may_add_are_those_of_every_enabled_setting(self):
        on = RelaySettings("Label_900001")
        other = RelaySettings("Label_900002")
        off = RelaySettings(None)
        broken = RelaySettings(None, "a problem")

        assert thread_relay.hand_applied_label_ids(on, off, broken, other) == frozenset(
            {"Label_900001", "Label_900002"}
        )
        assert thread_relay.hand_applied_label_ids(off) == frozenset()

    @pytest.mark.parametrize("label_id", ["Label_900001", "Label_900002"])
    def test_adding_a_hand_applied_label_is_refused(self, label_id):
        protected = frozenset({"Label_900001", "Label_900002"})

        with pytest.raises(ValueError, match="only the mailbox owner"):
            thread_relay.refuse_hand_applied_label(label_id, protected)

    @pytest.mark.parametrize("label_id", ["Label_900003", "INBOX", "label_900001", None])
    def test_any_other_label_is_not(self, label_id):
        thread_relay.refuse_hand_applied_label(label_id, frozenset({"Label_900001"}))


class TestALabelOnADraft:
    """F2-1: a draft is the one kind of message a caller can create and move
    to another thread, so a label on a draft is not a grant."""

    def test_a_label_only_on_a_draft_does_not_grant_the_thread(self):
        messages = [message("m900001", ["INBOX"]), message("m900002", ["DRAFT", LABEL])]

        assert not thread_carries_label(messages, LABEL)

    def test_a_labelled_message_beside_a_draft_still_grants_it(self):
        messages = [message("m900001", ["SENT", LABEL]), message("m900002", ["DRAFT", LABEL])]

        assert thread_carries_label(messages, LABEL)


class TestTheImagesPython:
    """html.parser takes time quadratic in crafted markup before CPython
    3.12.12 (gh-135462): 23 to 30 s for 50,000 characters, measured. The
    image's Python is pinned to an exact patch at or after the fix."""

    def test_the_dockerfile_names_an_exact_python_at_or_after_the_fix(self):
        first = (Path(__file__).parent.parent / "Dockerfile").read_text().split("FROM ", 1)[1].splitlines()[0]
        match = re.fullmatch(r"python:3\.12\.(\d+)-slim", first.strip())

        assert match, first
        assert int(match.group(1)) >= 12
