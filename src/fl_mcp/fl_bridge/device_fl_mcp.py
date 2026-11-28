# name=FL MCP
"""Standalone controller. FL modules are imported only on activation."""

import errno
import json
import os
import stat
import sys
import time
from collections import OrderedDict

MAILBOX_ROOT = None  # fl-mcp installer setting
ALLOW_WRITES = False  # fl-mcp installer setting

PROTOCOL = 1
MAX_REQUEST = 4096
MAX_REPLY = 65536
MAX_TTL = 10
MAX_PAGE = 16
MAX_NAME = 256
POLL_SECONDS = 0.04
HEARTBEAT_SECONDS = 0.5
REPLAY_LIMIT = 128
REQUEST = "request.json"
REPLY = "reply.json"
HELLO = "hello.json"
READS = ("get_status", "list_mixer_tracks", "list_channels", "get_current_pattern")
WRITES = ("set_playback", "set_mixer_track", "set_bpm")


class BridgeError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(message)


def new_id():
    return os.urandom(16).hex()


def is_id(value):
    return (
        type(value) is str
        and len(value) == 32
        and all(c in "0123456789abcdef" for c in value)
    )


def read_json(root, name, limit):
    path = os.path.join(root, name)
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError("Mailbox entry is not a regular file")
    with open(path, "rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Mailbox message is too large")
    value = json.loads(raw.decode("utf-8"))
    if type(value) is not dict:
        raise ValueError("Mailbox message must be an object")
    return value


def write_json(root, name, value, limit):
    raw = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) > limit:
        raise ValueError("Mailbox message is too large")
    destination = os.path.join(root, name)
    temp = destination + ".tmp"  # one writer per slot, under its role lock
    try:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(temp, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(temp, destination)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def lock_role(root, role):
    """Keep the returned FD open for the role's lifetime; never unlink lock files."""
    path = os.path.join(root, role + ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Mailbox lock is not a regular file")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise BridgeError("busy", "Another " + role + " already owns this mailbox.") from exc
        raise
    except BaseException:
        os.close(fd)
        raise
    return fd


def check_project_mailbox(root):
    # The installer/server verify the DACL on Windows. The controller does not
    # need pywin32 (which is not part of FL's embedded Python).
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Mailbox must be a real local directory")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Mailbox must be owned by this user and private (chmod 700)")


def require(condition, code, message):
    if not condition:
        raise BridgeError(code, message)


def page(args, total):
    start = args.get("start")
    limit = args.get("limit")
    require(
        set(args) == {"start", "limit"}
        and type(start) is int and 0 <= start <= 65535
        and type(limit) is int and 1 <= limit <= MAX_PAGE,
        "invalid_arguments", "Expected a nonnegative start and a limit from 1 to 16.",
    )
    end = min(start + limit, total)
    return range(start, end), (end if end < total else None)


class Controller:
    def __init__(self, root, allow_writes, general, ui, transport, mixer, channels, patterns):
        self.root = root
        self.allow_writes = allow_writes
        self.ui, self.transport, self.mixer = ui, transport, mixer
        self.channels, self.patterns = channels, patterns
        self.api = general.getVersion()
        self.build = str(ui.getVersion(5))
        self.instance = new_id()
        self.project = new_id()
        self.loading = False
        self.next_poll = self.next_hello = self.next_log = 0.0
        self.recent = OrderedDict()
        self.last_id = None
        self.pending_reply = None
        self.operations = {"get_status", "get_current_pattern"}
        if self.api >= 33:
            self.operations.add("list_channels")
        if self.api >= 38:
            self.operations.add("list_mixer_tracks")
        if allow_writes and self.api >= 16:
            self.operations.add("set_playback")
        if allow_writes and self.api >= 38:
            self.operations.update(("set_mixer_track", "set_bpm"))
        self.fd = lock_role(root, "controller")

    def heartbeat(self):
        write_json(self.root, HELLO, {
            "version": PROTOCOL, "instance": self.instance, "project": self.project,
            "sent_at": time.time(), "fl_build": self.build, "scripting_api": self.api,
            "embedded_python": sys.version.split()[0], "operations": sorted(self.operations),
        }, MAX_REPLY)
        self.next_hello = time.monotonic() + HEARTBEAT_SECONDS

    def close(self):
        try:
            os.remove(os.path.join(self.root, HELLO))
        except FileNotFoundError:
            pass
        finally:
            os.close(self.fd)

    def project_load(self, status):
        self.loading = status not in (100, 101)  # PL_LoadOk and PL_LoadError
        self.project = new_id()
        self.next_hello = 0.0

    def idle(self):
        now = time.monotonic()
        if now < self.next_poll:
            return
        self.next_poll = now + POLL_SECONDS
        try:
            if now >= self.next_hello:
                self.heartbeat()
            if self.pending_reply is not None:
                write_json(self.root, REPLY, self.pending_reply, MAX_REPLY)
                self.pending_reply = None
                return
            try:
                request = read_json(self.root, REQUEST, MAX_REQUEST)
            except (FileNotFoundError, ValueError, RecursionError):
                return  # malformed/unaddressable request
            req_id = request.get("id")
            if not is_id(req_id) or req_id == self.last_id:
                return
            self.last_id = req_id
            if req_id in self.recent:
                reply = self.recent[req_id]  # never execute a repeated ID
            else:
                reply = self.respond(request)
                self.recent[req_id] = reply
                if len(self.recent) > REPLAY_LIMIT:
                    self.recent.popitem(last=False)
            self.pending_reply = reply
            write_json(self.root, REPLY, reply, MAX_REPLY)
            self.pending_reply = None
        except (OSError, ValueError) as exc:
            if now >= self.next_log:
                print("FL MCP mailbox:", exc)
                self.next_log = now + 5

    def respond(self, request):
        operation = request.get("operation")
        reply = {"version": PROTOCOL, "id": request["id"], "instance": self.instance}
        try:
            require(
                type(request.get("version")) is int and request["version"] == PROTOCOL,
                "protocol_mismatch", "Reinstall the controller from this server version.",
            )
            require(request.get("instance") == self.instance, "stale_instance",
                    "FL Studio reloaded its controller; read state again.")
            self.check_deadline(request)
            require(type(operation) is str and operation in READS + WRITES,
                    "unsupported", "This operation is not supported.")
            require(operation not in WRITES or self.allow_writes, "write_disabled",
                    "Writes are disabled in the FL controller.")
            require(operation in self.operations, "unsupported",
                    "The installed FL scripting API does not support this operation.")
            require(not self.loading, "project_loading", "Wait for FL Studio to load the project.")
            args = request.get("arguments")
            require(type(args) is dict, "invalid_arguments", "Expected an arguments object.")
            if operation == "get_status":
                require(not args, "invalid_arguments", "get_status takes no arguments.")
                reply["result"] = self.status()
            elif operation == "list_mixer_tracks":
                reply["result"] = self.list_mixer(args)
            elif operation == "list_channels":
                reply["result"] = self.list_channels(args)
            elif operation == "get_current_pattern":
                require(not args, "invalid_arguments", "get_current_pattern takes no arguments.")
                index = self.patterns.patternNumber()
                reply["result"] = {"pattern_number": index,
                                   "name": self.patterns.getPatternName(index)[:MAX_NAME],
                                   "length_beats": self.patterns.getPatternLength(index)}
            else:
                require(request.get("project") == self.project, "stale_target",
                        "The FL project changed; read state again before editing.")
                if operation == "set_playback":
                    reply["result"] = self.set_playback(args, request)
                elif operation == "set_bpm":
                    reply["result"] = self.set_bpm(args, request)
                else:
                    reply["result"] = self.set_mixer(args, request)
        except BridgeError as exc:
            reply["error"] = {"code": exc.code, "message": exc.message}
        except Exception as exc:  # noqa: BLE001 - never unwind through the DAW callback
            print("FL MCP operation failed:", operation, type(exc).__name__)
            if operation in WRITES:
                reply["error"] = {"code": "outcome_unknown",
                                  "message": "An FL call failed. Read state before trying again."}
            else:
                reply["error"] = {"code": "fl_api_error",
                                  "message": "FL rejected the read. Check FL Script Output."}
        return reply

    @staticmethod
    def check_deadline(request):
        expires = request.get("expires_at")
        now = time.time()
        require(type(expires) in (float, int) and now < expires <= now + MAX_TTL,
                "expired", "The request expired before execution.")

    def status(self):
        mode = self.transport.getLoopMode()
        return {
            "bpm": self.mixer.getCurrentTempo(),
            "playing": bool(self.transport.isPlaying()),
            "recording": bool(self.transport.isRecording()),
            "mode": {0: "pattern", 1: "song"}.get(mode, "unknown"),
            "project": self.project,
        }

    def list_mixer(self, args):
        # Inventoried separately from FL's "Current" utility track; indices
        # here are Master (0) followed by the ordinary insert indices.
        total = self.mixer.getTrackCount() + 1
        items, next_start = page(args, total)
        tracks = []
        for index in items:
            name = self.mixer.getTrackName(index)
            tracks.append({
                "index": index, "name": name[:MAX_NAME],
                "kind": "master" if index == 0 else "insert",
                "writable_target": 0 < index and 0 < len(name) <= MAX_NAME,
                "muted": bool(self.mixer.isTrackMuted(index)),
                "volume": self.mixer.getTrackVolume(index),
                "pan": self.mixer.getTrackPan(index),
            })
        return {"tracks": tracks, "total": total, "next_start": next_start,
                "instance": self.instance, "project": self.project}

    def list_channels(self, args):
        total = self.channels.channelCount(1)
        items, next_start = page(args, total)
        return {"channels": [
            {"index": index, "name": self.channels.getChannelName(index, True)[:MAX_NAME],
             "mixer_track": self.channels.getTargetFxTrack(index, True)}
            for index in items
        ], "total": total, "next_start": next_start, "index_scope": "global"}

    def set_playback(self, args, request):
        require(set(args) == {"playing"} and type(args["playing"]) is bool,
                "invalid_arguments", "playing must be true or false.")
        require(not self.transport.isRecording(), "recording", "Stop recording first.")
        before = bool(self.transport.isPlaying())
        if args["playing"] != before:
            self.check_deadline(request)
            # FL start/stop does not accept a position; stop may reset the playhead.
            if args["playing"]:
                self.transport.start()
            else:
                self.transport.stop()
        return {"before": before, "playing": bool(self.transport.isPlaying())}

    def set_bpm(self, args, request):
        bpm = args.get("bpm")
        require(set(args) == {"bpm"} and type(bpm) in (int, float) and 10 <= bpm <= 522,
                "invalid_arguments", "bpm must be between 10 and 522.")
        require(not self.transport.isRecording(), "recording", "Stop recording before changing BPM.")
        before = self.mixer.getCurrentTempo()
        if bpm != before:
            self.check_deadline(request)
            self.mixer.setCurrentTempo(bpm)
        return {"before": before, "bpm": self.mixer.getCurrentTempo()}

    def set_mixer(self, args, request):
        require(set(args) == {"index", "expected_name", "instance", "project", "change"},
                "invalid_arguments", "Expected an insert target and one mixer change.")
        index, name, change = args["index"], args["expected_name"], args["change"]
        require(type(index) is int and 0 < index <= self.mixer.getTrackCount(),
                "invalid_target", "Select a non-Master mixer insert, not the Current track.")
        require(type(name) is str and 0 < len(name) <= MAX_NAME,
                "invalid_arguments", "Expected a non-empty exact track name.")
        require(args["instance"] == self.instance and args["project"] == self.project
                and self.mixer.getTrackName(index) == name,
                "stale_target", "Mixer target changed. List tracks again before editing.")
        require(type(change) is dict and set(change) == {"field", "value"},
                "invalid_arguments", "Specify exactly one mixer field and value.")
        field, value = change["field"], change["value"]
        if field == "mute":
            require(type(value) is bool, "invalid_arguments", "mute must be true or false.")

            def read(i):
                return bool(self.mixer.isTrackMuted(i))

            def write(i, v):
                self.mixer.muteTrack(i, int(v))
        elif field == "volume":
            require(type(value) in (int, float) and 0 <= value <= 1,
                    "invalid_arguments", "volume must be in the range [0, 1].")
            read, write = self.mixer.getTrackVolume, self.mixer.setTrackVolume
        elif field == "pan":
            require(type(value) in (int, float) and -1 <= value <= 1,
                    "invalid_arguments", "pan must be in the range [-1, 1].")
            read, write = self.mixer.getTrackPan, self.mixer.setTrackPan
        else:
            raise BridgeError("invalid_arguments", "Unknown mixer field.")
        before = read(index)
        if value != before:
            if field == "mute":
                require(not self.mixer.isTrackMuteLock(index), "target_locked",
                        "FL has locked this insert's mute state.")
            self.check_deadline(request)
            write(index, value)
        return {"index": index, "name": name, "field": field,
                "before": before, "after": read(index)}


_controller = None


def OnInit():
    global _controller
    if not MAILBOX_ROOT or _controller is not None:
        return
    try:
        import channels
        import general
        import mixer
        import patterns
        import transport
        import ui

        check_project_mailbox(MAILBOX_ROOT)
        _controller = Controller(
            MAILBOX_ROOT, ALLOW_WRITES, general, ui, transport, mixer, channels, patterns,
        )
        print("FL MCP ready:", "writes opted in" if ALLOW_WRITES else "read-only")
    except Exception as exc:  # noqa: BLE001 - report installation/runtime incompatibilities in FL
        print("FL MCP could not activate:", exc)


def OnIdle():
    if _controller is not None:
        _controller.idle()


def OnProjectLoad(status):
    if _controller is not None:
        _controller.project_load(status)


def OnDeInit():
    global _controller
    if _controller is not None:
        try:
            _controller.close()
        except OSError as exc:
            print("FL MCP could not remove its handshake:", exc)
        finally:
            _controller = None
