"""No FL, network sockets or real time delays."""

from types import SimpleNamespace

import pytest

from fl_studio_mcp import connection
from fl_studio_mcp import protocol as p
from fl_studio_mcp import transport_receipt as receipt
from fl_studio_mcp.tools import transport


def state(playing=True, recording=False, token="one"):
    return dict(playing=playing, recording=recording, project_token=token)


class Scripted:
    def __init__(self, states, positions=(), legacy=False):
        self.states = iter(states)
        self.positions = iter(positions)
        self.legacy = legacy
        self.writes = []
        self.timeouts = []

    def call(self, cmd, params=None, *, timeout=None):
        if cmd in connection.TRANSPORT_WRITES:
            self.writes.append((cmd, params))
            return {"playing": cmd == p.CMD_PLAY, "position_beats": -123}
        if timeout is not None:
            self.timeouts.append(timeout)
        if cmd == p.CMD_GET_SONG_POS:
            return dict(position_beats=next(self.positions), bpm=120)
        if self.legacy and cmd == p.CMD_GET_PROJECT_STATE:
            raise connection.FLCommandFailed("unsupported", code="unknown_command")
        assert cmd == (p.CMD_GET_PLAY_STATE if self.legacy else p.CMD_GET_PROJECT_STATE)
        value = next(self.states)
        if isinstance(value, Exception):
            raise value
        if self.legacy:
            value.pop("project_token")
        return value


@pytest.fixture(autouse=True)
def timer(monkeypatch):
    now = [1.0]

    def sleep(dt):
        now[0] += dt

    monkeypatch.setattr(receipt, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(transport, "get_bridge", lambda: pytest.fail("No real bridge"))
    return now


@pytest.mark.parametrize("cmd", [p.CMD_STOP, p.CMD_TOGGLE_PLAY, p.CMD_PLAY])
def test_bounce_then_stable(cmd, monkeypatch):
    target = cmd == p.CMD_PLAY
    b = Scripted([state(v) for v in (not target, target, not target, target, target)])
    monkeypatch.setattr(transport, "get_bridge", lambda: b)
    monkeypatch.setattr(transport.safety, "preview_write", lambda **kw: None)
    r = transport._safe_call(cmd)
    assert r["readbacks"] == 4 and r["playing"] == target
    assert r["verified"] and r["applied"] and r["ok"]
    assert b.writes == [(cmd, {"_project_token": "one"})]
    assert 0 < b.timeouts[-1] < b.timeouts[0] <= 0.35


def test_false_ack_does_not_confirm_stop(timer):
    b = Scripted([state()] * 6)
    r = receipt.dispatch_once(b, p.CMD_STOP)
    assert r["dispatched"] and r["applied"] is None and not r["verified"]
    assert not r["ok"] and r["playing"] and len(b.writes) == 1
    assert timer[0] < 1.35


def test_propagation_and_legacy():
    b = Scripted([state(False) for _ in range(4)], positions=[1, 7.999, 8], legacy=True)
    r = receipt.dispatch_once(b, p.CMD_SET_SONG_POS, {"beats": 8})
    assert not r["project_guarded"] and r["position_beats"] == 8 and r["applied"]
    assert r["readbacks"] == 3 and b.writes == [(p.CMD_SET_SONG_POS, {"beats": 8})]


def test_seek_stale_and_playback():
    for positions, verified in [([0] * 5, False), ([8.03, 8.12], True)]:
        b = Scripted([state()] * 6, positions)
        r = receipt.dispatch_once(b, p.CMD_SET_SONG_POS, {"beats": 8})
        assert r["verified"] is verified and len(b.writes) == 1
        assert r["position_beats"] == positions[-1]


@pytest.mark.parametrize(
    "change",
    [
        state(False, True),
        state(False, token="two"),
        dict(state(False), project_loading=True),
        connection.FLTimeout("timeout"),
    ],
)
def test_abort_on_change(change):
    b = Scripted([state(), change])
    r = receipt.dispatch_once(b, p.CMD_STOP)
    assert not r["verified"] and len(b.writes) == 1 and r["applied"] is None


def test_loading_no_write():
    b = Scripted([dict(state(), project_loading=True)])
    r = receipt.dispatch_once(b, p.CMD_PLAY)
    assert not r["dispatched"] and not b.writes


def test_record_once():
    b = Scripted([state(), state(), state(True, True), state(True, True)])
    r = receipt.dispatch_once(b, p.CMD_RECORD)
    assert r["verified"] and r["recording"] and len(b.writes) == 1


@pytest.mark.parametrize("cmd", sorted(connection.TRANSPORT_WRITES))
def test_tcp_no_replay(cmd, monkeypatch):
    bridge = connection.TCPBridge()

    def lost(req, timeout):
        raise OSError("connection interrupted")

    monkeypatch.setattr(bridge, "_rpc", lost)
    monkeypatch.setattr(connection, "_take_over", lambda b: pytest.fail("replay"))
    with pytest.raises(connection.FLBridgeError, match="uncertain"):
        bridge.call(cmd)
    with pytest.raises(connection.FLTimeout):
        bridge.call(p.CMD_GET_SONG_POS, timeout=0.15)


@pytest.mark.asyncio
async def test_transport_mcp_takes_no_optimistic_shortcut(monkeypatch):
    from fastmcp import Client, FastMCP

    b = Scripted([state()] * 6)
    monkeypatch.setattr(transport, "get_bridge", lambda: b)
    monkeypatch.setattr(transport.safety, "preview_write", lambda **kw: None)
    mcp = FastMCP("mock-transport")
    transport.register(mcp)
    async with Client(mcp) as client:
        response = (await client.call_tool("fl_stop", {})).data
        assert response["playing"] and response["applied"] is None
        assert not response["verified"] and len(b.writes) == 1
