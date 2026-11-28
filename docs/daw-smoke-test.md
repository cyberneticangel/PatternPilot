# First live FL Studio test

The standalone tests don't validate Image-Line's embedded interpreter, MIDI
script activation, timing, or preview lifecycle. Begin read-only on the actual
DAW machine with a **disposable project**.

1. Follow the [setup steps](../README.md#try-the-read-only-bridge). Note the OS,
   FL build/edition, `embedded_python`, `scripting_api`, dedicated MIDI input
   and whether you needed a virtual MIDI driver. The controller's **Script
   Output** should report `FL MCP ready: read-only`. If it does not, capture the
   first error. In particular check the embedded `msvcrt` (Windows) or `fcntl`
   (macOS) import, mailbox permissions, and the controller selection.
2. With the host and chat closed, run `uv run patternpilot doctor --samples 30`.
   Check the BPM, stopped state and song/pattern mode against the UI. Repeat
   during playback and with FL unfocused. Aim for p95 below 500 ms without
   clicks, dropouts, or UI stalls. A stale heartbeat or timeout while a modal
   dialog is open is acceptable; reads should recover when the dialog closes.
3. Reload the script and verify a changed `instance`. Load a different
   project and verify a changed `project` token. Close FL and confirm the
   server reports unavailable (MCP discovery should still succeed).
4. Connect MCP Inspector or OpenCode. Run the four live read tools. Verify
   mixer Master at index 0, no special Current track in pages, correct
   volumes/pans, all Channel Rack groups and correct mixer assignments,
   Unicode names, and current pattern length against the DAW.
5. Close the MCP host and open `uv run patternpilot chat`. Enter `make a dark melody
   in F minor`, then open the Piano Roll of an empty pattern and run
   **Tools → Script… → FL MCP Apply Notes**. Toggle the preview, move the
   start beat, and cancel; check that zero notes remain. Reopen, preview and
   confirm; verify a four-bar note line and that it appears only once. Try
   `draw a Cmaj7 chord` and verify four notes, aligned on the same beat.
   Repeat on a pattern containing notes to check that they remain untouched.
   **If preview/cancel/confirm behaves differently, don't use the note
   script on a real project until the issue is fixed.**
6. Only after the above, test on a copy with both write flags enabled
   (`install-bridge --replace --allow-writes`, reload, `serve --allow-writes`
   or `chat --allow-writes`). Test `set BPM to 128` in chat: deny it once,
   then accept; verify FL readback. In the MCP host, test start/stop, repeat
   start, mixer change/readback, a renamed track and a stale project token.
   Check that tempo/playback writes are refused during recording and Master
   isn't writable. Verify recovery and no late edits after a modal timeout.
7. Record the passing FL and host versions. Repeat steps 1–6 separately on
   macOS before marking it supported. If the mailbox isn't viable, prototype
   virtual MIDI/SysEx instead of bypassing FL callbacks with GUI automation.
