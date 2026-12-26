"""Controller must execute FL API calls on FL's main thread (OnIdle), never OnSysEx."""

from types import SimpleNamespace

from fl_studio_mcp import protocol


def _send(controller, cmd, params=None, rid="req00001"):
    req = protocol.encode_message(
        protocol.DIR_REQUEST, rid, protocol.make_request(cmd, params or {})
    )
    ev = SimpleNamespace(sysex=b"\xf0" + req + b"\xf7", handled=False)
    controller.OnSysEx(ev)
    return ev, ev.handled


def _decode_last(controller, sent):
    wire = sent[-1]
    assert wire[0] == 0xF0 and wire[-1] == 0xF7
    _, rid, reply = protocol.decode_message(wire[1:-1])
    return rid, reply


def test_onsysex_enqueues_without_dispatch_until_onidle(controller, monkeypatch):
    calls = []
    sent = []
    monkeypatch.setattr(controller, "_send_sysex_fn", sent.append)
    monkeypatch.setitem(controller._HANDLERS, "probe", lambda p: calls.append(p["x"]) or {"ok_probe": True})

    ev, handled = _send(controller, "probe", {"x": 1}, "reqA0001")
    assert handled is True and ev.handled is True
    assert calls == [], "SysEx handler must not execute FL commands on receive thread"
    assert len(controller._inbox) == 1

    controller.OnIdle()
    assert calls == [1]
    assert controller._inbox == []
    rid, reply = _decode_last(controller, sent)
    assert rid == "reqA0001" and reply["ok"] is True and reply["data"] == {"ok_probe": True}


def test_inbox_fifo_order_and_error_envelope(controller, monkeypatch):
    order = []
    sent = []
    monkeypatch.setattr(controller, "_send_sysex_fn", sent.append)
    monkeypatch.setitem(controller._HANDLERS, "a", lambda p: order.append("a") or 1)
    monkeypatch.setitem(controller._HANDLERS, "bad", lambda p: (_ for _ in ()).throw(ValueError("boom")))

    _send(controller, "a", rid="reqB0001")
    _send(controller, "bad", rid="reqB0002")
    controller.OnIdle()

    assert order == ["a"]
    assert controller._inbox == []
    last_rid, last_reply = protocol.decode_message(sent[-1][1:-1])[1:]
    prev_reply = protocol.decode_message(sent[-2][1:-1])[2]
    assert prev_reply["ok"] is True and prev_reply["data"] == 1
    assert last_rid == "reqB0002" and last_reply["ok"] is False and "boom" in last_reply["error"]


def test_non_mcp_sysex_ignored_and_queue_full_reports_error(controller, monkeypatch):
    sent = []
    monkeypatch.setattr(controller, "_send_sysex_fn", sent.append)
    ev = SimpleNamespace(sysex=b"\xf0\x01\x02\x03\xf7", handled=False)
    controller.OnSysEx(ev)
    assert ev.handled is False
    ev_other = SimpleNamespace(sysex=b"\x90\x40\x7f", handled=False)
    controller.OnMidiMsg(ev_other)
    assert ev_other.handled is False

    controller._inbox = [("x", "noop", {})] * controller._INBOX_MAX
    ev2, handled = _send(controller, "noop", {}, "reqFul01")
    assert handled is True
    rid, reply = _decode_last(controller, sent)
    assert rid == "reqFul01" and reply["ok"] is False and reply["code"] == "queue_full"
