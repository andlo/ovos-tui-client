"""Tests for OVOSBusConnection using a fake MessageBusClient - no real
network connection needed."""
import json
from unittest.mock import MagicMock

from ovos_tui_client.bus import OVOSBusConnection


def _make_connection():
    fake_client = MagicMock()
    conn = OVOSBusConnection(client=fake_client)
    return conn, fake_client


def test_send_utterance_emits_recognizer_loop_utterance():
    conn, fake_client = _make_connection()

    conn.send_utterance("read me a grimm story")

    sent = fake_client.emit.call_args[0][0]
    assert sent.msg_type == "recognizer_loop:utterance"
    assert sent.data["utterances"] == ["read me a grimm story"]
    assert sent.data["lang"] == "en-us"
    assert "utterance_id" in sent.data


def test_send_utterance_uses_configured_lang():
    fake_client = MagicMock()
    conn = OVOSBusConnection(client=fake_client, lang="da-dk")

    conn.send_utterance("hej")

    sent = fake_client.emit.call_args[0][0]
    assert sent.data["lang"] == "da-dk"


def test_connect_registers_speak_handler_and_starts_thread():
    conn, fake_client = _make_connection()

    conn.connect()

    speak = {c.args[0]: c.args[1] for c in fake_client.on.call_args_list}
    # what OVOS says, under the old name and the new one (alpha), to one handler
    assert speak["speak"] is speak["ovos.utterance.speak"]
    fake_client.on.assert_any_call("message", conn._on_raw_message)
    fake_client.run_in_thread.assert_called_once()


def test_on_speak_calls_registered_handlers_with_utterance_text():
    conn, _ = _make_connection()
    received = []
    conn.on_speak(lambda text: received.append(text))

    fake_message = MagicMock()
    fake_message.data = {"utterance": "Here is Cinderella, by the Brothers Grimm"}
    conn._on_speak(fake_message)

    assert received == ["Here is Cinderella, by the Brothers Grimm"]


def test_on_speak_supports_multiple_handlers():
    conn, _ = _make_connection()
    calls = {"a": 0, "b": 0}
    conn.on_speak(lambda text: calls.__setitem__("a", calls["a"] + 1))
    conn.on_speak(lambda text: calls.__setitem__("b", calls["b"] + 1))

    fake_message = MagicMock()
    fake_message.data = {"utterance": "hello"}
    conn._on_speak(fake_message)

    assert calls == {"a": 1, "b": 1}


def test_on_speak_handles_missing_utterance_key_gracefully():
    conn, _ = _make_connection()
    received = []
    conn.on_speak(lambda text: received.append(text))

    fake_message = MagicMock()
    fake_message.data = {}
    conn._on_speak(fake_message)

    assert received == [""]


def test_on_activity_receives_summarized_lines():
    conn, _ = _make_connection()
    received = []
    conn.on_activity(lambda line: received.append(line))

    fake_message = MagicMock()
    fake_message.msg_type = "ovos.common_reading.ping"
    fake_message.data = {}
    conn._on_any_message(fake_message)

    assert received == ["📡 pipeline: pinging providers (0 candidates so far)"]


def test_on_activity_skips_unrecognized_message_types():
    conn, _ = _make_connection()
    received = []
    conn.on_activity(lambda line: received.append(line))

    fake_message = MagicMock()
    fake_message.msg_type = "some.internal.noise"
    fake_message.data = {}
    conn._on_any_message(fake_message)

    assert received == []


def test_on_activity_supports_multiple_handlers():
    conn, _ = _make_connection()
    calls = {"a": 0, "b": 0}
    conn.on_activity(lambda line: calls.__setitem__("a", calls["a"] + 1))
    conn.on_activity(lambda line: calls.__setitem__("b", calls["b"] + 1))

    fake_message = MagicMock()
    fake_message.msg_type = "intent_failure"
    fake_message.data = {}
    conn._on_any_message(fake_message)

    assert calls == {"a": 1, "b": 1}


def test_on_raw_message_deserializes_before_summarizing():
    """Regression guard for the actual bug found in testing: the bus's
    'message' catch-all emits a raw JSON STRING, not a Message object
    (confirmed by reading ovos_bus_client's source) - _on_raw_message
    must deserialize it first, or the activity pane silently never
    receives anything."""
    conn, _ = _make_connection()
    received = []
    conn.on_activity(lambda line: received.append(line))

    raw_json = json.dumps({"type": "ovos.common_reading.ping", "data": {}, "context": {}})
    conn._on_raw_message(raw_json)

    assert received == ["📡 pipeline: pinging providers (0 candidates so far)"]


def test_on_raw_message_ignores_malformed_json_without_crashing():
    conn, _ = _make_connection()
    received = []
    conn.on_activity(lambda line: received.append(line))

    conn._on_raw_message("not valid json at all {{{")

    assert received == []


def test_list_skills_sends_skillmanager_list_request():
    conn, fake_client = _make_connection()
    conn.list_skills(lambda skills: None, timer_factory=MagicMock())

    fake_client.emit.assert_called_once()
    sent = fake_client.emit.call_args[0][0]
    assert sent.msg_type == "skillmanager.list"


def test_list_skills_registers_a_once_handler():
    conn, fake_client = _make_connection()
    conn.list_skills(lambda skills: None, timer_factory=MagicMock())

    fake_client.once.assert_called_once()
    assert fake_client.once.call_args[0][0] == "mycroft.skills.list"


def test_list_skills_calls_callback_with_active_state_per_skill():
    """The real, confirmed response shape (checked against a live OVOS
    instance): {"skill_id": {"active": bool_or_none, "id": "skill_id"},
    ...}, keyed by skill_id - not a flat list under a "skills" key."""
    conn, fake_client = _make_connection()
    received = []
    conn.list_skills(lambda skills: received.append(skills), timer_factory=MagicMock())

    response_handler = fake_client.once.call_args[0][1]
    fake_message = MagicMock()
    fake_message.data = {
        "ovos-skill-grimm-tales.andlo": {"active": False, "id": "ovos-skill-grimm-tales.andlo"},
        "ovos-skill-andersen-tales.andlo": {"active": True, "id": "ovos-skill-andersen-tales.andlo"},
    }
    response_handler(fake_message)

    assert received == [{
        "ovos-skill-grimm-tales.andlo": False,
        "ovos-skill-andersen-tales.andlo": True,
    }]


def test_list_skills_treats_unset_active_as_none_not_false():
    """A skill can genuinely report active: null (confirmed on a live
    instance) - that means unknown state, not "inactive"."""
    conn, fake_client = _make_connection()
    received = []
    conn.list_skills(lambda skills: received.append(skills), timer_factory=MagicMock())

    response_handler = fake_client.once.call_args[0][1]
    fake_message = MagicMock()
    fake_message.data = {"ovos-skill-pyradios.openvoiceos": {"active": None, "id": "ovos-skill-pyradios.openvoiceos"}}
    response_handler(fake_message)

    assert received == [{"ovos-skill-pyradios.openvoiceos": None}]


def test_list_skills_falls_back_gracefully_for_a_flat_list_shape():
    """Defensive fallback only - if some OVOS version genuinely
    responds with a flat list instead of the confirmed dict shape,
    don't crash, just report unknown state for each skill_id."""
    conn, fake_client = _make_connection()
    received = []
    conn.list_skills(lambda skills: received.append(skills), timer_factory=MagicMock())

    response_handler = fake_client.once.call_args[0][1]
    fake_message = MagicMock()
    fake_message.data = {"skills": ["ovos-skill-grimm-tales.andlo", "ovos-skill-andersen-tales.andlo"]}
    response_handler(fake_message)

    assert received == [{"ovos-skill-grimm-tales.andlo": None, "ovos-skill-andersen-tales.andlo": None}]


def test_list_skills_calls_callback_with_none_on_timeout():
    conn, fake_client = _make_connection()
    received = []

    class ImmediateTimer:
        def __init__(self, interval, function):
            self.function = function

        def start(self):
            self.function()  # fire immediately, simulating timeout

    conn.list_skills(lambda skills: received.append(skills), timer_factory=ImmediateTimer)

    assert received == [None]


def test_list_skills_timeout_does_not_fire_if_response_already_received():
    conn, fake_client = _make_connection()
    received = []
    fired_timer = {}

    class DeferredTimer:
        def __init__(self, interval, function):
            fired_timer["fn"] = function

        def start(self):
            pass  # deliberately doesn't fire yet - fired manually below

    conn.list_skills(lambda skills: received.append(skills), timer_factory=DeferredTimer)
    response_handler = fake_client.once.call_args[0][1]
    fake_message = MagicMock()
    fake_message.data = {"ovos-skill-grimm-tales.andlo": {"active": True, "id": "ovos-skill-grimm-tales.andlo"}}

    response_handler(fake_message)  # the real response arrives first
    fired_timer["fn"]()  # then the timeout check runs afterward

    # only the real response should have reached the callback - the
    # timeout check must see state["received"] is already True and
    # skip calling back with None
    assert received == [{"ovos-skill-grimm-tales.andlo": True}]


def test_activate_skill_emits_skillmanager_activate_with_skill_id():
    conn, fake_client = _make_connection()
    conn.activate_skill("ovos-skill-grimm-tales.andlo")

    fake_client.emit.assert_called_once()
    sent = fake_client.emit.call_args[0][0]
    assert sent.msg_type == "skillmanager.activate"
    assert sent.data == {"skill": "ovos-skill-grimm-tales.andlo"}


def test_deactivate_skill_emits_skillmanager_deactivate_with_skill_id():
    conn, fake_client = _make_connection()
    conn.deactivate_skill("ovos-skill-grimm-tales.andlo")

    fake_client.emit.assert_called_once()
    sent = fake_client.emit.call_args[0][0]
    assert sent.msg_type == "skillmanager.deactivate"
    assert sent.data == {"skill": "ovos-skill-grimm-tales.andlo"}


def test_send_utterance_with_session_id_puts_it_in_context():
    client = MagicMock()
    conn = OVOSBusConnection(client=client)
    conn.send_utterance("hello", session_id="ovos-tui-test-1")
    msg = client.emit.call_args[0][0]
    assert msg.context["session"]["session_id"] == "ovos-tui-test-1"


def test_send_utterance_without_session_id_uses_default_session():
    client = MagicMock()
    conn = OVOSBusConnection(client=client)
    conn.send_utterance("hello")
    msg = client.emit.call_args[0][0]
    assert "session" not in msg.context


# --- #32: telling this TUI's messages from everyone else's ---

from ovos_bus_client import Message as _Msg
from ovos_tui_client.bus import TUI_CONTEXT_KEY, describe_speaker


def test_send_utterance_marks_it_as_this_tui_instance():
    client = MagicMock()
    conn = OVOSBusConnection(client=client)
    conn.send_utterance("hello", script={"title": "t", "i": 1, "n": 2})
    msg = client.emit.call_args[0][0]
    assert msg.context[TUI_CONTEXT_KEY]["instance"] == conn.instance_id
    assert msg.context[TUI_CONTEXT_KEY]["script"] == {"title": "t", "i": 1, "n": 2}
    assert conn.is_own(msg.context)


def test_others_utterances_reach_heard_handlers_but_own_do_not():
    conn = OVOSBusConnection(client=MagicMock())
    heard = []
    conn.on_heard(lambda text, ctx: heard.append((text, describe_speaker(ctx))))
    mic = _Msg("recognizer_loop:utterance", {"utterances": ["what time is it"]},
               {"client_name": "ovos_dinkum_listener", "source": "audio"})
    other_tui = _Msg("recognizer_loop:utterance", {"utterances": ["hi"]},
                     {TUI_CONTEXT_KEY: {"instance": "someone", "host": "laptop"}})
    own = _Msg("recognizer_loop:utterance", {"utterances": ["mine"]}, conn._tui_context())
    for m in (mic, other_tui, own):
        conn._on_raw_message(m.serialize())
    assert heard == [("what time is it", "🎤 Mic"), ("hi", "💻 laptop")]


def test_describe_speaker_hivemind_style_session():
    assert describe_speaker({"source": "satellite-kitchen", "session": {"session_id": "abc"}}) == "🗣 satellite-kitchen · abc"
    assert describe_speaker({}) == "🗣 someone"


def test_other_tuis_events_reach_tui_event_handlers_own_do_not():
    client = MagicMock()
    conn = OVOSBusConnection(client=client)
    events = []
    conn.on_tui_event(lambda t, d, c: events.append((t, d.get("title"))))
    conn.emit_tui_event("script.started", {"title": "mine"})
    own = client.emit.call_args[0][0]
    assert own.msg_type == "ovos.tui.script.started"
    conn._on_raw_message(own.serialize())
    other = _Msg("ovos.tui.script.started", {"title": "theirs"}, {TUI_CONTEXT_KEY: {"instance": "x", "host": "pi"}})
    conn._on_raw_message(other.serialize())
    assert events == [("ovos.tui.script.started", "theirs")]


def test_stop_session_sends_mycroft_stop_into_that_session():
    client = MagicMock()
    conn = OVOSBusConnection(client=client)
    conn.stop_session("ovos-tui-test-abc")
    msg = client.emit.call_args[0][0]
    assert msg.msg_type == "mycroft.stop"
    assert msg.context["session"]["session_id"] == "ovos-tui-test-abc"


def test_speak_under_both_names_is_shown_once_and_a_real_repeat_is_not_lost():
    from ovos_bus_client.message import Message
    conn, fake_client = _make_connection()
    conn.connect()
    handler = {c.args[0]: c.args[1] for c in fake_client.on.call_args_list}
    received = []
    conn.on_speak(received.append)
    said = {"utterance": "It is twenty one forty four"}
    handler["speak"](Message("speak", said))
    handler["ovos.utterance.speak"](Message("ovos.utterance.speak", said))   # the alpha bus' copy
    assert received == ["It is twenty one forty four"]
    handler["ovos.utterance.speak"](Message("ovos.utterance.speak", said))   # said again
    assert len(received) == 2


def test_activity_under_both_names_once():
    from ovos_bus_client.message import Message
    conn, _ = _make_connection()
    lines = []
    conn.on_activity(lines.append)
    heard = {"utterances": ["what time is it"]}
    conn._on_any_message(Message("ovos.utterance.handle", heard, {}))
    conn._on_any_message(Message("recognizer_loop:utterance", heard, {}))    # the copy
    conn._on_any_message(Message("ovos.stop", {}, {}))
    assert lines == ['→ heard: "what time is it"', "⏹ global stop triggered"]


def test_send_utterance_carries_a_full_session_dict():
    from ovos_tui_client.bus import OVOSBusConnection
    conn = OVOSBusConnection.__new__(OVOSBusConnection)
    sent = []
    conn._client = type("C", (), {"emit": lambda self, m: sent.append(m)})()
    conn.lang = "en-us"
    conn._tui_context = lambda script=None: {}
    session = {"session_id": "s1", "response_mode": ["x.y"]}
    conn.send_utterance("cancel", session_id=session)
    assert sent[0].context["session"] == session and sent[0].context["session"] is not session
