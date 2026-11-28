import asyncio
import runpy
import sys
from itertools import pairwise
from types import SimpleNamespace

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from fl_mcp.chat import Intent, parse_message, run_intent
from fl_mcp.chords import SCORE_FILE, generate_melody, progression
from fl_mcp.fl_bridge.device_fl_mcp import BridgeError, read_json
from fl_mcp.installer import install_bridge, piano_script_path
from fl_mcp.mailbox import create_mailbox
from fl_mcp.tools import create_server


class FakeBridge:
    def __init__(self):
        self.calls = []

    async def call(self, operation, arguments):
        self.calls.append((operation, arguments))
        if operation == "set_bpm":
            return {"before": 120, "bpm": arguments["bpm"]}
        raise BridgeError("unavailable", "No DAW")


def test_stdio_discovery_and_unavailable(tmp_path):
    async def test():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "fl_mcp.cli", "serve", "--mailbox", str(tmp_path / "ipc")],
        )
        async with Client(params, read_timeout_seconds=5) as client:
            tools = await client.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "get_status", "list_mixer_tracks", "list_channels", "get_current_pattern",
                "stage_piano_roll_chords", "stage_piano_roll_melody",
            }
            result = await client.call_tool("get_status", {})
            assert not result.is_error
            assert result.structured_content["status"]["code"] == "unavailable"
            failure = await client.call_tool("list_mixer_tracks", {"limit": 17})
            assert failure.is_error

    asyncio.run(test())


def test_stage_through_chat_and_mcp(tmp_path):
    mailbox = tmp_path / "ipc"
    create_mailbox(mailbox)
    fake = FakeBridge()
    server = create_server(fake, mailbox=mailbox, allow_writes=True)

    async def test():
        tempo = parse_message("set BPM to 128")
        assert await run_intent(server, tempo) == "FL reports 128 BPM (before: 120)."
        intent = parse_message("make a dark melody in F minor")
        assert intent == Intent("stage_piano_roll_melody", {
            "key": "F", "mode": "minor", "mood": "dark", "bars": 4,
        })
        msg = await run_intent(server, intent)
        assert "Staged F minor" in msg and "No notes have been written yet" in msg
        staged = read_json(mailbox, SCORE_FILE, 8192)
        assert "F minor" in staged["label"]
        msg = await run_intent(server, parse_message("Draw a Cmaj7 chord."))
        assert "Staged Cmaj7 (4 notes)" in msg
        latest = read_json(mailbox, SCORE_FILE, 8192)
        assert staged["id"] != latest["id"]
        assert [n["pitch"] for n in latest["notes"]] == [60, 64, 67, 71]
        assert fake.calls == [("set_bpm", {"bpm": 128.0})]
        return msg

    asyncio.run(test())


def test_input_and_output_contract(tmp_path):
    fake = FakeBridge()
    server = create_server(fake, mailbox=tmp_path, allow_writes=True)

    async def test():
        async with Client(server) as client:
            await client.list_tools()
            for bpm in (True, "128", 1, 999):
                result = await client.call_tool("set_bpm", {"bpm": bpm})
                assert result.is_error
            assert not fake.calls
            result = await client.call_tool("list_channels", {})
            assert result.is_error
            assert any("unavailable" in part.text for part in result.content)

    asyncio.run(test())


def test_dark_melody_is_seeded_in_key_and_monophonic():
    a = generate_melody("F", "minor", "dark", 4, 13)
    assert a == generate_melody("F", "minor", "dark", 4, 13)
    label, notes, seed = a
    assert label == "F minor · dark melody" and seed == 13
    assert all(n["pitch"] % 12 in {5, 7, 8, 10, 0, 1, 3} for n in notes)
    assert all(a["start"] + a["duration"] <= b["start"] for a, b in pairwise(notes))
    assert notes[-1]["pitch"] % 12 == 5
    assert notes[-1]["start"] + notes[-1]["duration"] == 4 * 4 * 16


def test_chord_voicings():
    names, notes = progression(["Cmaj7", "E♭m"], 5, 16, 1)
    assert names == ["Cmaj7", "E♭m"]
    assert [(n["pitch"], n["start"]) for n in notes] == [
        (64, 0), (67, 0), (71, 0), (72, 0), (66, 16), (70, 16), (75, 16),
    ]
    with pytest.raises(BridgeError, match="Unsupported"):
        progression(["Hello"], 5, 16, 0)


def test_install_two_scripts_and_apply_via_fake_piano_roll(tmp_path, monkeypatch):
    user = tmp_path / "FL User Data"
    (user / "Settings").mkdir(parents=True)
    mailbox = tmp_path / "tést ipc"
    controller = install_bridge(user, mailbox)
    installed = runpy.run_path(str(controller))
    assert installed["MAILBOX_ROOT"] == str(mailbox)
    assert installed["ALLOW_WRITES"] is False
    with pytest.raises(ValueError, match="already installed"):
        install_bridge(user, mailbox)
    assert runpy.run_path(str(install_bridge(user, mailbox, allow_writes=True, replace=True)))[
        "ALLOW_WRITES"
    ] is True

    server = create_server(FakeBridge(), mailbox=mailbox)
    result = asyncio.run(run_intent(server, parse_message("draw Fm")))
    assert "Staged Fm" in result
    existing = object()
    score = [existing]
    fields = {}

    class Dialog:
        def __init__(self, title, description):
            assert "Fm" in description

        def addInputKnobInt(self, name, default, _min, _max):
            fields[name] = default

        def addInputCheckbox(self, name, default):
            fields[name] = default

        def getInputValue(self, name):
            return fields[name]

    monkeypatch.setitem(sys.modules, "flpianoroll", SimpleNamespace(
        ScriptDialog=Dialog, Note=SimpleNamespace,
        score=SimpleNamespace(PPQ=96, addNote=score.append),
    ))
    piano = piano_script_path(user)
    api = runpy.run_path(str(piano))
    dialog = api["createDialog"]()
    api["apply"](dialog)
    assert score == [existing]
    fields["Preview staged notes"] = True
    fields["Start beat (0 = beginning)"] = 2
    api["apply"](dialog)
    assert score[0] is existing
    assert [(n.number, n.time, n.length) for n in score[1:]] == [
        (65, 192, 384), (68, 192, 384), (72, 192, 384),
    ]
    piano.write_text("user's script", encoding="utf-8")
    with pytest.raises(ValueError, match="not managed"):
        install_bridge(user, mailbox, replace=True)
    assert piano.read_text(encoding="utf-8") == "user's script"
