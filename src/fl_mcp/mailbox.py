"""Server-side mailbox ownership, privacy checks and request handling."""

import asyncio
import logging
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from .fl_bridge.device_fl_mcp import (
    HELLO,
    MAX_REPLY,
    MAX_REQUEST,
    MAX_TTL,
    PROTOCOL,
    REPLY,
    REQUEST,
    WRITES,
    BridgeError,
    check_project_mailbox,
    is_id,
    lock_role,
    new_id,
    read_json,
    write_json,
)

LOGGER = logging.getLogger(__name__)


class Bridge(Protocol):
    async def call(self, operation: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class Hello(BaseModel):
    model_config = ConfigDict(strict=True)
    version: int
    instance: str
    project: str
    sent_at: float
    fl_build: str
    scripting_api: int
    embedded_python: str
    operations: list[str]


def default_mailbox() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "fl-mcp"
    return Path.home() / ".fl-mcp"


def absolute_path(path: Path) -> Path:
    # Don't resolve the final component: check_project_mailbox rejects a symlink/junction.
    return Path(os.path.abspath(path.expanduser()))


def _windows_identity():
    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user = security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()
    return security, user


def _validate_windows_acl(path: Path) -> None:
    security, user = _windows_identity()
    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.OWNER_SECURITY_INFORMATION,
    )
    acl = descriptor.GetSecurityDescriptorDacl()
    control, _ = descriptor.GetSecurityDescriptorControl()
    protected = 0x1000
    expected_flags = 0x03  # OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
    expected_access = 0x1F01FF  # FILE_ALL_ACCESS
    if (
        descriptor.GetSecurityDescriptorOwner() != user
        or not control & protected
        or acl is None
        or acl.GetAceCount() != 1
        or acl.GetAce(0) != ((0, expected_flags), expected_access, user)
    ):
        raise ValueError("Mailbox ACL is not private. Use install-bridge with a new mailbox path.")


def validate_mailbox(path: Path) -> None:
    check_project_mailbox(path)
    if sys.platform == "win32":
        _validate_windows_acl(path)


def create_mailbox(path: Path) -> None:
    if not path.exists():
        if sys.platform == "win32":
            import pywintypes
            import win32file

            security, user = _windows_identity()
            sid = security.ConvertSidToStringSid(user)
            attributes = pywintypes.SECURITY_ATTRIBUTES()
            attributes.SECURITY_DESCRIPTOR = (
                security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                    f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1,
                )
            )
            win32file.CreateDirectory(str(path), attributes)
        else:
            path.mkdir(mode=0o700)
    validate_mailbox(path)


def read_hello(path: Path) -> Hello:
    try:
        data = read_json(path, HELLO, MAX_REPLY)
        if type(data.get("version")) is not int or data["version"] != PROTOCOL:
            raise BridgeError("protocol_mismatch", "Reinstall the FL controller from this package.")
        hello = Hello.model_validate(data)
    except FileNotFoundError as exc:
        raise BridgeError("unavailable", "Open FL Studio and enable the FL MCP MIDI script.") from exc
    except (ValueError, RecursionError) as exc:
        raise BridgeError("invalid_reply", "Malformed FL handshake. Reload the controller.") from exc
    if not is_id(hello.instance) or not is_id(hello.project):
        raise BridgeError("invalid_reply", "Invalid FL IDs. Reload the controller.")
    if not -1 <= time.time() - hello.sent_at <= 2.5:
        raise BridgeError("unavailable", "FL heartbeat is stale. Check Script Output or close dialogs.")
    return hello


class MailboxBridge:
    def __init__(self, path: Path, *, allow_writes: bool = False, timeout: float = 2.0):
        if not 0.05 <= timeout < MAX_TTL:
            raise ValueError("Timeout must be at least 0.05 and less than 10 seconds.")
        self.path = path
        self.allow_writes = allow_writes
        self.timeout = timeout
        self.fd: int | None = None
        self.busy = False

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    async def call(self, operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        write = operation in WRITES
        if write and not self.allow_writes:
            raise BridgeError("write_disabled", "Restart the MCP server with --allow-writes to opt in.")
        if self.busy:
            raise BridgeError("busy", "Another MCP request is in progress; wait for it to finish.")
        self.busy = True
        published = False
        try:
            validate_mailbox(self.path)
            hello = read_hello(self.path)
            if operation not in hello.operations:
                if write and not any(op in hello.operations for op in WRITES):
                    message = "Controller writes are disabled or unsupported. Check install and FL version."
                else:
                    message = "This operation is not supported by the active FL controller."
                raise BridgeError("unsupported", message)
            if self.fd is None:
                self.fd = lock_role(self.path, "server")
            request_id = new_id()
            # Use wall time for cross-interpreter expiry, monotonic for our own wait.
            deadline = time.monotonic() + self.timeout
            write_json(self.path, REQUEST, {
                "version": PROTOCOL, "id": request_id, "instance": hello.instance,
                "project": hello.project, "expires_at": time.time() + self.timeout,
                "operation": operation, "arguments": arguments,
            }, MAX_REQUEST)
            published = True
            while time.monotonic() < deadline:
                try:
                    reply = read_json(self.path, REPLY, MAX_REPLY)
                except (FileNotFoundError, PermissionError):
                    # Windows may briefly deny shared access during replacement.
                    reply = {}
                if reply.get("id") == request_id and reply.get("instance") == hello.instance:
                    result = self._get_result(reply)
                    if operation == "get_status":
                        result.update(hello.model_dump(exclude={"sent_at", "project"}))
                        result["writes_enabled"] = self.allow_writes and any(
                            op in hello.operations for op in WRITES
                        )
                    return result
                await asyncio.sleep(0.02)
            if write:
                raise self.unknown()
            raise BridgeError("timeout", "No FL reply in time. Check Script Output or close dialogs.")
        except FileNotFoundError as exc:
            raise BridgeError("unavailable", "Mailbox not found. Run fl-mcp install-bridge first.") from exc
        except (OSError, ValueError, RecursionError) as exc:
            LOGGER.warning("Mailbox I/O: %s", exc)
            if write and published:
                raise self.unknown() from exc
            raise BridgeError("mailbox_error", f"Check the mailbox path, permissions and files: {exc}") from exc
        except asyncio.CancelledError:
            if write and published:
                LOGGER.warning("FL write canceled after publication; read back state before retrying.")
            raise
        finally:
            if published:
                # Only this process can publish; don't leave expired/canceled work in the slot.
                with suppress(OSError):
                    (self.path / REQUEST).unlink()
            self.busy = False

    @staticmethod
    def unknown() -> BridgeError:
        return BridgeError("outcome_unknown", "FL may have applied this write. Read state before retrying.")

    @staticmethod
    def _get_result(reply: dict[str, Any]) -> dict[str, Any]:
        if type(reply.get("version")) is not int or reply["version"] != PROTOCOL:
            raise ValueError("Unexpected reply protocol version")
        if isinstance(reply.get("result"), dict) and "error" not in reply:
            return reply["result"]
        if isinstance(reply.get("error"), dict) and "result" not in reply:
            error = reply["error"]
            if type(error.get("code")) is str and type(error.get("message")) is str:
                raise BridgeError(error["code"], error["message"])
        raise ValueError("Malformed FL reply")
