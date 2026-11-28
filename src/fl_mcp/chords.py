"""Validate chord symbols and stage a bounded score for the FL Piano Roll."""

import os
import random
import re
import time
from pathlib import Path

from .fl_bridge.device_fl_mcp import BridgeError, lock_role, new_id, write_json
from .mailbox import validate_mailbox

SCORE_FILE = "score.json"
SCORE_SCHEMA = 1
SCORE_TTL = 900
MAX_CHORDS = 16
BEAT_DIVISOR = 16  # Store timing as sixteenths of a quarter note, not project PPQ.
PITCH = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
QUALITY = {
    "": (0, 4, 7), "maj": (0, 4, 7), "m": (0, 3, 7), "min": (0, 3, 7),
    "dim": (0, 3, 6), "aug": (0, 4, 8), "sus2": (0, 2, 7), "sus4": (0, 5, 7),
    "7": (0, 4, 7, 10), "maj7": (0, 4, 7, 11), "m7": (0, 3, 7, 10),
    "dim7": (0, 3, 6, 9), "m7b5": (0, 3, 6, 10), "add9": (0, 4, 7, 14),
}
SYMBOL = re.compile(r"([A-Ga-g])([#b♯♭]?)([a-z0-9]*)")
TONIC = re.compile(r"([A-Ga-g])([#b♯♭]?)")
ACCIDENTAL = {"#": 1, "♯": 1, "b": -1, "♭": -1}
SCALES = {"major": (0, 2, 4, 5, 7, 9, 11), "minor": (0, 2, 3, 5, 7, 8, 10)}
MOODS = {
    "dark": ((1, 0, 1, 0, 1, 1, 0, 0), (0, 2, 4, 5, 6), 4),
    "bright": ((1, 1, 0, 1, 1, 0, 1, 1), (0, 1, 2, 4, 5), 5),
    "calm": ((1, 0, 0, 0, 1, 0, 1, 0), (0, 2, 3, 4, 5), 5),
    "tense": ((1, 0, 1, 1, 0, 1, 0, 1), (0, 1, 3, 5, 6), 5),
}
NEXT_STEP = (
    "Open the target FL Piano Roll → Tools → Script… → FL MCP Apply Notes. "
    "Enable the preview, check it, and confirm. No notes have been written yet."
)


def progression(symbols: list[str], octave: int, steps_per_chord: int, inversion: int):
    """Build immutable-to-the-DAW note data. FL names note 60 C5."""
    if not 1 <= len(symbols) <= MAX_CHORDS or not 1 <= steps_per_chord <= 256:
        raise BridgeError("invalid_arguments", "Use 1–16 chords, each 1–256 beat subdivisions long.")
    if not 0 <= octave <= 9 or not 0 <= inversion <= 3:
        raise BridgeError("invalid_arguments", "Use FL octaves 0–9 and inversions 0–3.")
    notes = []
    normalized = []
    for i, symbol in enumerate(symbols):
        match = SYMBOL.fullmatch(symbol.strip())
        if match is None or match[3] not in QUALITY:
            raise BridgeError("invalid_arguments", f"Unsupported chord symbol: {symbol!r}.")
        letter, accidental, quality = match.groups()
        base = 12 * octave + PITCH[letter.upper()] + ACCIDENTAL.get(accidental, 0)
        tones = [base + offset for offset in QUALITY[quality]]
        if inversion >= len(tones):
            raise BridgeError("invalid_arguments", f"Inversion {inversion} does not fit {symbol!r}.")
        for _ in range(inversion):
            bottom = tones.pop(0)
            while bottom <= tones[-1]:
                bottom += 12
            tones.append(bottom)
        if not all(0 <= pitch <= 127 for pitch in tones):
            raise BridgeError("invalid_arguments", "Voicing falls outside MIDI notes 0–127.")
        normalized.append(letter.upper() + accidental + quality)
        notes.extend({"pitch": pitch, "start": i * steps_per_chord, "duration": steps_per_chord}
                     for pitch in tones)
    return normalized, notes


def generate_melody(key, mode, mood, bars, seed):
    tonic = TONIC.fullmatch(key.strip())
    if tonic is None or mode not in SCALES or mood not in MOODS or not 1 <= bars <= 8:
        raise BridgeError("invalid_arguments", "Use a note key, major/minor, a valid mood, and 1–8 bars.")
    if seed is None:
        seed = int.from_bytes(os.urandom(4), "big")
    rng = random.Random(seed)
    rhythm, degrees, octave = MOODS[mood]
    root = 12 * octave + PITCH[tonic[1].upper()] + ACCIDENTAL.get(tonic[2], 0)
    scale = SCALES[mode]
    # Use an opening motif and a variation. Keep the line monophonic, favor
    # nearby scale tones, and reserve the final beat for a tonic cadence.
    motif = [0, rng.choice(degrees[1:]), rng.choice(degrees[1:]), rng.choice(degrees)]
    notes = []
    for bar in range(bars):
        positions = [slot for slot, enabled in enumerate(rhythm) if enabled]
        if bar == bars - 1:
            positions = [slot for slot in positions if slot < 6] + [6]
        for i, slot in enumerate(positions):
            degree = motif[i % len(motif)]
            if bar % 2 and i > 0:
                nearby = [n for n in degrees if 0 < abs(n - degree) <= 2]
                if nearby:
                    degree = rng.choice(nearby)
            last = bar == bars - 1 and i == len(positions) - 1
            next_slot = positions[i + 1] if i + 1 < len(positions) else 8
            duration = 16 if last else min((next_slot - slot) * 8, 7 if mood == "tense" else 14)
            notes.append({"pitch": root + scale[0 if last else degree],
                          "start": bar * 64 + slot * 8, "duration": duration})
    label = f"{tonic[1].upper()}{tonic[2]} {mode} · {mood} melody"
    return label, notes, seed


def _stage(path: Path, label: str, notes: list[dict]) -> str:
    try:
        validate_mailbox(path)
        fd = lock_role(path, "score")
        try:
            batch = new_id()
            write_json(path, SCORE_FILE, {
                "version": SCORE_SCHEMA, "id": batch, "expires_at": time.time() + SCORE_TTL,
                "label": label, "notes": notes,
            }, 8192)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise BridgeError("mailbox_error", "Run install-bridge and check mailbox permissions.") from exc
    return batch


def stage_chords(path: Path, symbols: list[str], octave: int, steps_per_chord: int, inversion: int):
    normalized, notes = progression(symbols, octave, steps_per_chord, inversion)
    return {
        "batch": _stage(path, ", ".join(normalized), notes),
        "symbols": normalized, "note_count": len(notes),
        "beats": len(normalized) * steps_per_chord / BEAT_DIVISOR,
        "next_step": NEXT_STEP,
    }


def stage_melody(path: Path, key: str, mode: str, mood: str, bars: int, seed: int | None):
    label, notes, seed = generate_melody(key, mode, mood, bars, seed)
    return {
        "batch": _stage(path, label, notes), "label": label, "note_count": len(notes),
        "bars": bars, "time_signature": "4/4", "seed": seed, "next_step": NEXT_STEP,
    }
