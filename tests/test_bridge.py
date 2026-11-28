import asyncio
import os
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from fl_mcp.fl_bridge import device_fl_mcp as fl
from fl_mcp.mailbox import MailboxBridge, create_mailbox
from fl_mcp.tools import status_for


class FakeDAW:
    playing = False
    recording = False
    bpm = 120
    volume = 0.8
    muted = False
    starts = 0
    writes = 0
    names = ("Master", "Bäss 🎹", "Keys")

    def controller(self, path, *, writes=True, api=38):
        def start():
            self.playing = True
            self.starts += 1

        def stop():
            self.playing = False

        def set_field(name, value):
            setattr(self, name, value)
            self.writes += 1

        return fl.Controller(
            path, writes, SimpleNamespace(getVersion=lambda: api),
            SimpleNamespace(getVersion=lambda mode: "FL Studio test build"),
            SimpleNamespace(
                getLoopMode=lambda: 1, isPlaying=lambda: self.playing,
                isRecording=lambda: self.recording, start=start, stop=stop,
            ),
            SimpleNamespace(
                getCurrentTempo=lambda: self.bpm, setCurrentTempo=lambda x: set_field("bpm", x),
                getTrackCount=lambda: 2, getTrackName=lambda i: self.names[i],
                isTrackMuted=lambda i: self.muted, isTrackMuteLock=lambda i: False,
                muteTrack=lambda i, n: set_field("muted", bool(n)),
                getTrackVolume=lambda i: self.volume,
                setTrackVolume=lambda i, x: set_field("volume", x),
                getTrackPan=lambda i: 0.0, setTrackPan=lambda i, x: None,
            ),
            SimpleNamespace(
                channelCount=lambda full: 3 if full == 1 else 0,
                getChannelName=lambda i, global_index: self.names[i] if global_index else None,
                getTargetFxTrack=lambda i, global_index: i if global_index else -1,
            ),
            SimpleNamespace(patternNumber=lambda: 4, getPatternName=lambda i: "Verse",
                            getPatternLength=lambda i: 8),
        )


def _request(controller, operation, arguments, **overrides):
    return {"version": fl.PROTOCOL, "id": fl.new_id(), "instance": controller.instance,
            "project": controller.project, "expires_at": time.time() + 1,
            "operation": operation, "arguments": arguments, **overrides}


async def _pump(controller):
    while True:
        controller.idle()
        await asyncio.sleep(0.005)


@pytest.fixture
def mailbox(tmp_path):
    path = tmp_path / "ipc"
    create_mailbox(path)
    return path


def test_filesystem_reads_and_writes(mailbox):
    daw = FakeDAW()
    controller = daw.controller(mailbox)
    bridge = MailboxBridge(mailbox, allow_writes=True)
    other = MailboxBridge(mailbox)

    async def test():
        pump = asyncio.create_task(_pump(controller))
        await asyncio.sleep(0)
        try:
            status = await status_for(bridge)
            assert status.bridge_ready and status.bpm == 120
            assert status.writes_enabled and not status.playing
            page = await bridge.call("list_mixer_tracks", {"start": 0, "limit": 2})
            master, insert = page["tracks"]
            assert master["kind"] == "master" and not master["writable_target"]
            assert insert["name"] == "Bäss 🎹"
            assert page["next_start"] == 2
            channels = await bridge.call("list_channels", {"start": 2, "limit": 1})
            assert channels["channels"] == [{"index": 2, "name": "Keys", "mixer_track": 2}]
            pattern = await bridge.call("get_current_pattern", {})
            assert pattern == {"pattern_number": 4, "name": "Verse", "length_beats": 8}

            with pytest.raises(fl.BridgeError, match="already owns"):
                await other.call("get_status", {})
            change = {"index": insert["index"], "expected_name": insert["name"],
                      "instance": page["instance"], "project": page["project"],
                      "change": {"field": "volume", "value": 0.6}}
            edited = await bridge.call("set_mixer_track", change)
            assert edited["before"] == 0.8 and edited["after"] == 0.6
            for _ in range(2):
                await bridge.call("set_playback", {"playing": True})
            assert daw.starts == 1
            assert (await bridge.call("set_bpm", {"bpm": 128.5}))["bpm"] == 128.5
            assert (await bridge.call("set_bpm", {"bpm": 128.5}))["bpm"] == 128.5
            assert daw.writes == 2

            daw.recording = True
            for op, args in (("set_bpm", {"bpm": 144}), ("set_playback", {"playing": False})):
                with pytest.raises(fl.BridgeError) as error:
                    await bridge.call(op, args)
                assert error.value.code == "recording"
            controller.project_load(0)
            with pytest.raises(fl.BridgeError) as error:
                await bridge.call("get_status", {})
            assert error.value.code == "project_loading"
            controller.project_load(100)
            controller.heartbeat()
            with pytest.raises(fl.BridgeError) as error:
                await bridge.call("set_mixer_track", change)
            assert error.value.code == "stale_target"
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump

    try:
        asyncio.run(test())
    finally:
        bridge.close()
        other.close()
        controller.close()


def test_controller_validation_and_duplicate_id(mailbox):
    daw = FakeDAW()
    controller = daw.controller(mailbox)
    try:
        with pytest.raises(fl.BridgeError, match="already owns"):
            daw.controller(mailbox)
        wrong = _request(controller, "set_bpm", {"bpm": 130}, instance=fl.new_id())
        assert controller.respond(wrong)["error"]["code"] == "stale_instance"
        expired = _request(controller, "set_bpm", {"bpm": 130}, expires_at=time.time() - 1)
        assert controller.respond(expired)["error"]["code"] == "expired"
        assert controller.respond(_request(controller, "set_bpm", {"bpm": True}))["error"][
            "code"
        ] == "invalid_arguments"
        request = _request(controller, "set_bpm", {"bpm": 130})

        def dispatch(item):
            fl.write_json(mailbox, fl.REQUEST, item, fl.MAX_REQUEST)
            controller.next_poll = 0
            controller.idle()
            return fl.read_json(mailbox, fl.REPLY, fl.MAX_REPLY)

        assert dispatch(request)["result"]["bpm"] == 130
        assert dispatch(_request(controller, "get_status", {}))["result"]["bpm"] == 130
        assert dispatch({**request, "arguments": {"bpm": 140}})["result"]["bpm"] == 130
        assert daw.writes == 1
        change = {
            "index": 0, "expected_name": "Master", "instance": controller.instance,
            "project": controller.project, "change": {"field": "mute", "value": True},
        }
        assert dispatch(_request(controller, "set_mixer_track", change))["error"]["code"] == (
            "invalid_target"
        )
        change.update(index=1, expected_name="Before renaming")
        assert dispatch(_request(controller, "set_mixer_track", change))["error"]["code"] == (
            "stale_target"
        )
        change.update(expected_name=daw.names[1], change={"field": "volume", "value": 2})
        assert dispatch(_request(controller, "set_mixer_track", change))["error"]["code"] == (
            "invalid_arguments"
        )
    finally:
        controller.close()


def test_disabled_and_older_controller(mailbox):
    daw = FakeDAW()
    controller = daw.controller(mailbox, writes=False, api=32)
    try:
        assert "list_channels" not in controller.operations
        assert controller.respond(_request(controller, "set_bpm", {"bpm": 124}))["error"][
            "code"
        ] == "write_disabled"
        bridge = MailboxBridge(mailbox)
        with pytest.raises(fl.BridgeError) as error:
            asyncio.run(bridge.call("set_bpm", {"bpm": 124}))
        assert error.value.code == "write_disabled"
        assert daw.writes == 0
    finally:
        controller.close()


def test_lost_reply_means_unknown_without_replay(mailbox, monkeypatch):
    daw = FakeDAW()
    controller = daw.controller(mailbox)
    bridge = MailboxBridge(mailbox, allow_writes=True, timeout=0.15)
    original = fl.write_json

    def drop_reply(path, name, value, limit):
        if name != fl.REPLY:
            original(path, name, value, limit)

    monkeypatch.setattr(fl, "write_json", drop_reply)

    async def test():
        pump = asyncio.create_task(_pump(controller))
        await asyncio.sleep(0)
        try:
            with pytest.raises(fl.BridgeError) as error:
                await bridge.call("set_bpm", {"bpm": 143})
            assert error.value.code == "outcome_unknown"
            assert daw.bpm == 143 and daw.writes == 1
            assert not (mailbox / fl.REQUEST).exists()
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump

    try:
        asyncio.run(test())
    finally:
        bridge.close()
        controller.close()


def test_unavailable_stale_and_mismatched_handshakes(mailbox):
    bridge = MailboxBridge(mailbox)
    assert asyncio.run(status_for(bridge)).code == "unavailable"
    controller = FakeDAW().controller(mailbox)
    try:
        controller.heartbeat()
        hello = fl.read_json(mailbox, fl.HELLO, fl.MAX_REPLY)
        hello["sent_at"] -= 20
        fl.write_json(mailbox, fl.HELLO, hello, fl.MAX_REPLY)
        assert "stale" in asyncio.run(status_for(bridge)).message
        hello["version"] += 1
        fl.write_json(mailbox, fl.HELLO, hello, fl.MAX_REPLY)
        assert asyncio.run(status_for(bridge)).code == "protocol_mismatch"
        (mailbox / fl.HELLO).write_bytes(b"x" * (fl.MAX_REPLY + 1))
        assert asyncio.run(status_for(bridge)).code == "invalid_reply"
    finally:
        bridge.close()
        controller.close()


def test_live_round_trip_through_stdio_subprocess(mailbox):
    daw = FakeDAW()
    controller = daw.controller(mailbox)

    async def test():
        pump = asyncio.create_task(_pump(controller))
        try:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "fl_mcp.cli", "serve", "--mailbox", str(mailbox), "--allow-writes"],
            )
            async with Client(params, read_timeout_seconds=5) as client:
                await client.list_tools()
                status = await client.call_tool("get_status", {})
                assert status.structured_content["status"]["bpm"] == 120
                write = await client.call_tool("set_bpm", {"bpm": 128})
                assert not write.is_error and write.structured_content["bpm"] == 128
                daw.playing = True
                status = await client.call_tool("get_status", {})
                assert status.structured_content["status"]["playing"]
                assert daw.writes == 1
        finally:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump

    try:
        asyncio.run(test())
    finally:
        controller.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission modes")
def test_reject_public_mailbox(mailbox):
    mailbox.chmod(0o755)
    bridge = MailboxBridge(mailbox)
    assert asyncio.run(status_for(bridge)).code == "mailbox_error"
