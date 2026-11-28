"""A small offline chat for common commands, routed through MCP."""

import asyncio
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from mcp import Client
from mcp.server import MCPServer

LOGGER = logging.getLogger(__name__)
HELP = (
    'Try “make a dark melody in F minor”, “make a bright melody in C major for 2 bars”, '
    '“draw chords: Fm, Dbmaj7, Ab, Eb”, “set BPM to 128”, or “status”. '
    "Notes are staged until you preview and confirm in FL Studio. "
    "This chat understands these request types and works offline."
)
MOODS = "dark|bright|calm|tense"
MELODY = re.compile(
    rf"(?:(?:make|generate|write|create|draw) )?(?:an? )?(?:(?P<mood>{MOODS}) )?"
    r"melody (?:in )?(?P<key>[a-g][#b♯♭]?)(?: (?P<mode>major|minor))?"
    r"(?: (?:for )?(?P<bars>[0-9]{1,2}) bars?)?",
    re.IGNORECASE,
)
BPM = re.compile(
    r"(?:(?:set|change) (?:the )?(?:bpm|tempo)(?: to)? |(?:bpm|tempo) |set )"
    r"([0-9]{1,3}(?:\.[0-9]{1,3})?)(?: bpm)?",
    re.IGNORECASE,
)
CHORDS = re.compile(
    r"(?:(?:draw|stage|make|write|create) )?(?:an? )?"
    r"(?:(?:chords?|chord progression)[: ]+(.+)|(.+) chord(?:s)?)", re.IGNORECASE,
)
CHORD_COMMAND = re.compile(
    r"(?:draw|stage|make|write|create) (?:an? )?([A-Ga-g][#b♯♭]?[a-z0-9]*(?:\s*,\s*\S+)*)"
)


@dataclass(frozen=True)
class Intent:
    tool: str
    arguments: dict[str, Any]


def parse_message(text: str) -> Intent | str:
    text = " ".join(text.strip().split()).rstrip(".!?")
    if len(text) > 500:
        return "Please keep one request under 500 characters."
    lowered = text.casefold()
    if lowered in {"status", "get status", "fl status", "what is the bpm", "what's the bpm",
                   "what is the tempo", "what's the tempo"}:
        return Intent("get_status", {})
    if "how" in lowered.split() and ("piano roll" in lowered or "apply" in lowered):
        return (
            "Stage a melody or chords here. In FL, open the intended pattern and instrument, "
            "then Piano Roll → Tools → Script… → FL MCP Apply Notes. Turn on Preview staged "
            "notes and confirm. The newest staged batch replaces the previous one."
        )
    if "how" in lowered.split() and ("bpm" in lowered or "tempo" in lowered):
        return (
            'Say “set BPM to 128” and confirm. Tempo changes require --allow-writes '
            "on both the installed controller and this chat. Say “status” to check the current BPM."
        )
    if match := MELODY.fullmatch(text):
        key = match["key"]
        return Intent("stage_piano_roll_melody", {
            "key": key[0].upper() + key[1:].lower(),
            "mode": (match["mode"] or "minor").lower(),
            "mood": (match["mood"] or "dark").lower(),
            "bars": int(match["bars"] or 4),
        })
    if match := BPM.fullmatch(text):
        return Intent("set_bpm", {"bpm": float(match[1])})
    if match := CHORDS.fullmatch(text):
        return _chord_intent(match[1] or match[2])
    if match := CHORD_COMMAND.fullmatch(text):
        return _chord_intent(match[1])
    if lowered in {"help", "/help", "hi", "hello", "what can you do"}:
        return HELP
    return "I didn’t recognize that request. " + HELP


def _chord_intent(text: str) -> Intent:
    return Intent("stage_piano_roll_chords", {
        "chords": [symbol for symbol in re.split(r"[,\s]+", text.strip()) if symbol],
    })


async def run_intent(server: MCPServer, intent: Intent) -> str:
    async with Client(server) as client:
        await client.list_tools()
        result = await client.call_tool(intent.tool, intent.arguments)
    if result.is_error:
        details = [part.text for part in result.content if part.type == "text"]
        return "\n".join(details) or "The action failed. Check the FL MCP terminal."
    data = result.structured_content
    if not isinstance(data, dict):
        return "The bridge returned no usable result."
    if intent.tool == "get_status":
        data = data["status"]
        if not data["bridge_ready"]:
            return f"FL Studio isn’t ready ({data['code']}). {data['message']}"
        state = "playing" if data["playing"] else "stopped"
        return f"FL Studio is {state} in {data['mode']} mode at {data['bpm']:g} BPM."
    if intent.tool == "set_bpm":
        return f"FL reports {data['bpm']:g} BPM (before: {data['before']:g})."
    label = data["label"] if "label" in data else ", ".join(data["symbols"])
    return f"Staged {label} ({data['note_count']} notes).\n{data['next_step']}"


def open_chat(server: MCPServer, *, allow_writes: bool) -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
        from tkinter.scrolledtext import ScrolledText

        root = tk.Tk()
    except (ImportError, RuntimeError) as exc:
        print(f"fl-mcp chat: Tkinter and a desktop session are required: {exc}", file=sys.stderr)
        return 1
    except tk.TclError as exc:
        print(f"fl-mcp chat: could not open a window: {exc}", file=sys.stderr)
        return 1
    root.title("PatternPilot")
    root.geometry("560x405")
    root.minsize(360, 250)
    frame = ttk.Frame(root, padding=10)
    frame.pack(fill="both", expand=True)
    transcript = ScrolledText(frame, wrap="word", state="disabled", padx=8, pady=8)
    transcript.pack(fill="both", expand=True, pady=(0, 8))
    row = ttk.Frame(frame)
    row.pack(fill="x")
    entry = ttk.Entry(row)
    entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
    pending = None

    def say(who: str, message: str):
        transcript.configure(state="normal")
        transcript.insert("end", f"{who}: {message}\n\n")
        transcript.configure(state="disabled")
        transcript.see("end")

    def collect():
        nonlocal pending
        if not pending.done():
            root.after(40, collect)
            return
        try:
            say("PatternPilot", pending.result())
        except Exception:
            LOGGER.exception("Chat request failed")
            say("PatternPilot", "The request failed. Check the terminal and read state before retrying.")
        pending = None
        button.configure(state="normal")
        entry.focus_set()

    def submit(_event=None):
        nonlocal pending
        text = entry.get().strip()
        if not text or pending is not None:
            return
        entry.delete(0, "end")
        intent = parse_message(text)
        say("You", text[:500])
        if isinstance(intent, str):
            say("PatternPilot", intent)
            return
        if intent.tool == "set_bpm":
            bpm = intent.arguments["bpm"]
            if not allow_writes:
                say("PatternPilot", "BPM changes are off. Opt in in both the installer and chat.")
                return
            if not 10 <= bpm <= 522:
                say("PatternPilot", "BPM must be between 10 and 522.")
                return
            if not messagebox.askyesno("Confirm FL Studio edit", f"Set tempo to {bpm:g} BPM?", parent=root):
                say("PatternPilot", "Canceled. Tempo was not changed.")
                return
        button.configure(state="disabled")
        pending = pool.submit(lambda: asyncio.run(run_intent(server, intent)))
        root.after(40, collect)

    button = ttk.Button(row, text="Send", command=submit)
    button.pack(side="right")
    entry.bind("<Return>", submit)
    entry.focus_set()
    say("PatternPilot", HELP)
    with ThreadPoolExecutor(max_workers=1) as pool:
        root.mainloop()
    return 0
