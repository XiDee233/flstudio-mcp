"""Offline unit tests for windows_plugin_loader state machine and fail-safe cleanup."""

import sys
import types

import pytest

from fl_studio_mcp import windows_plugin_loader as wpl


class FakeBridge:
    def __init__(self, gen_plugin="Sytrus", fx_slot=None, mismatch=False):
        self.gen_plugin = gen_plugin
        self.fx_slot = fx_slot
        self.mismatch = mismatch
        self.channels = [{"i": 0, "name": "Sampler"}]
        self.fx = {0: [{"slot": 0, "name": "Existing FX"}]}
        self.typed = []
        self.opened_picker = False

    def call(self, cmd, params=None, timeout=None):
        params = params or {}
        if cmd == "channel_list":
            return {"channels": self.channels, "total": len(self.channels), "start": 0, "next_start": None}
        if cmd == "plugin_list":
            return {"track": params["track"], "slots": list(self.fx.get(params["track"], []))}
        if cmd == "ui_picker":
            op = params.get("op")
            if op == "open":
                self.opened_picker = True
                if self.mismatch:
                    return {"ok": True, "selected_after": [99], "track_number_after": 99}
                if params.get("track") is not None:
                    return {"ok": True, "selected_after": [params["track"]], "track_number_after": params["track"]}
                return {"ok": True, "selected_after": []}
            if op == "close":
                self.opened_picker = False
                return {"ok": True}
            if op == "selected_track":
                return {"selected": [1], "track_number": 1}
            if op == "channel_plugin":
                return {"plugin_name": self.gen_plugin}
        raise AssertionError(f"unexpected call {cmd} {params}")


def test_generator_success_verifies_plugin_name(monkeypatch):
    b = FakeBridge(gen_plugin="Sytrus")
    monkeypatch.setattr(wpl, "_enum_top_of_pid", lambda pid, cls, visible_only=True: [])
    monkeypatch.setattr(wpl, "_find_picker", lambda pid: 1234)
    monkeypatch.setattr(wpl.user32, "IsWindow", lambda h: True, raising=False)
    monkeypatch.setattr(wpl.user32, "IsWindowEnabled", lambda h: True, raising=False)
    monkeypatch.setattr(wpl, "_click_tab", lambda h, r: None)
    typed = []
    monkeypatch.setattr(wpl, "_post_char", lambda h, ch: typed.append(ch))
    import fl_studio_mcp.windows_piano_roll as wpr
    monkeypatch.setattr(wpr, "check_editor", lambda: (1, 999, "E:\\FL"))

    def post_key(h, vk):
        if vk == wpl.VK_RETURN:
            b.channels.append({"i": 1, "name": b.gen_plugin})

    monkeypatch.setattr(wpl, "_post_key", post_key)
    monkeypatch.setattr(wpl.time, "sleep", lambda s: None)

    res = wpl.load_plugin(b, "Sytrus", as_generator=True, timeout=2)
    assert res["ok"] is True and res["loaded"] is True
    assert res["channel_index"] == 1 and res["plugin_name"] == "Sytrus"
    assert "S" in typed and "y" in typed  # WM_CHAR typing used


def test_effect_track_mismatch_aborts_before_typing(monkeypatch):
    b = FakeBridge(mismatch=True)
    monkeypatch.setattr(wpl, "_enum_top_of_pid", lambda pid, cls, visible_only=True: [])
    monkeypatch.setattr(wpl, "_find_picker", lambda pid: 0)
    monkeypatch.setattr(wpl.user32, "IsWindowEnabled", lambda h: True, raising=False)
    typed = []
    monkeypatch.setattr(wpl, "_post_char", lambda h, ch: typed.append(ch))
    import fl_studio_mcp.windows_piano_roll as wpr
    monkeypatch.setattr(wpr, "check_editor", lambda: (1, 999, "E:\\FL"))

    res = wpl.load_plugin(b, "Fruity Delay 3", as_generator=False, track=4)
    assert res["ok"] is False and "mismatch" in res["error"].lower()
    assert typed == []


def test_timeout_closes_picker_and_reports_not_loaded(monkeypatch):
    b = FakeBridge()  # never adds channel -> timeout
    closed_pickers = []
    ph_state = {"open": True}
    monkeypatch.setattr(wpl, "_enum_top_of_pid", lambda pid, cls, visible_only=True: [])
    monkeypatch.setattr(wpl, "_find_picker", lambda pid: 1234 if ph_state["open"] else 0)
    monkeypatch.setattr(wpl.user32, "IsWindow", lambda h: True, raising=False)
    monkeypatch.setattr(wpl.user32, "IsWindowEnabled", lambda h: True, raising=False)
    monkeypatch.setattr(wpl, "_click_tab", lambda h, r: None)
    monkeypatch.setattr(wpl, "_post_char", lambda h, ch: None)
    monkeypatch.setattr(wpl, "_post_key", lambda h, vk: closed_pickers.append(vk) if vk == wpl.VK_ESCAPE else None)
    monkeypatch.setattr(wpl.time, "sleep", lambda s: None)
    import fl_studio_mcp.windows_piano_roll as wpr
    monkeypatch.setattr(wpr, "check_editor", lambda: (1, 999, "E:\\FL"))
    # Simulate bridge ui_picker close also closing window
    orig_call = b.call

    def call(cmd, params=None, timeout=None):
        if cmd == "ui_picker" and (params or {}).get("op") == "close":
            ph_state["open"] = False
        return orig_call(cmd, params, timeout)

    b.call = call
    res = wpl.load_plugin(b, "NonExistent Synth", as_generator=True, timeout=0.3)
    assert res["ok"] is False and res["loaded"] is False
    assert res["picker_closed"] is True
    assert closed_pickers  # Esc was posted to close picker cleanly


@pytest.mark.asyncio
async def test_mcp_tool_entry_calls_windows_loader(monkeypatch):
    import sys
    from fastmcp import Client, FastMCP
    from fl_studio_mcp.tools import loader

    calls = []

    def fake_load(bridge, name, as_generator=True, track=None):
        calls.append((name, as_generator, track))
        return {"ok": True, "loaded": True, "requested": name, "as_generator": as_generator, "track": track}

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("fl_studio_mcp.windows_plugin_loader.load_plugin", fake_load)
    monkeypatch.setattr(loader, "get_bridge", lambda: object())
    mcp = FastMCP("t")
    loader.register(mcp)
    async with Client(mcp) as client:
        r = await client.call_tool("fl_load_plugin", {"name": "Sytrus", "as_generator": True})
        assert r.data["loaded"] is True
        r2 = await client.call_tool("fl_load_plugin", {"name": "Fruity Delay 3", "as_generator": False, "track": 4})
        assert r2.data["track"] == 4 and r2.data["as_generator"] is False
    assert calls == [("Sytrus", True, None), ("Fruity Delay 3", False, 4)]
