#!/usr/bin/env python3
"""Clipboard parity (task #18 polish): CLIPBOARD_SET / CLIPBOARD_REQ / CLIPBOARD.

Layers:
  1. clip.py unit — truncation budget, platform port selection, command
     construction (with a mocked subprocess so nothing touches the real
     clipboard of the CI box), Windows arg shapes.
  2. InputHandler routing — clipboard_set writes through the port and
     stays ack-friendly; clipboard_req replies with a {"type":"clipboard"}
     message carrying the port's text; a failing port degrades silently.
  3. rcpb wire — clipboard / clipboard_set bodies roundtrip (the JSON v1
     plane carries them; the binary plane uses the same Clipboard body).

Run:  python3 test_clipboard.py [replica_root]
"""
import json
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent)
sys.path.insert(0, str(ROOT / "controlled"))

import rcpb                                    # noqa: E402
from clip import (ClipboardPort, LinuxClipboard, MacClipboard,  # noqa: E402
                  MAX_TEXT, truncate)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


# ── 1. clip.py unit ──────────────────────────────────────────────────────

print("== clipboard: clip.py unit ==")

check("truncate keeps short text", truncate("hello") == "hello")
long = "x" * (MAX_TEXT + 5000)
cut = truncate(long)
check("truncate clamps to the datachannel budget",
      len(cut) == MAX_TEXT and cut.endswith("\u2026"), f"len={len(cut)}")

p = ClipboardPort()
check("base port is a safe no-op", p.set_text("hi") is False and p.get_text() == "")

calls = []


def fake_run_ok(cmd, **kw):
    calls.append((cmd, kw))
    class R:
        returncode = 0
        stdout = b"remote text"
    return R()


with mock.patch.object(MacClipboard, "__module__", "clip"):
    mac = MacClipboard()
    with mock.patch("subprocess.run", side_effect=fake_run_ok):
        ok = mac.set_text("hello mac")
        got = mac.get_text()
    check("mac set_text runs pbcopy", ok and calls and calls[0][0] == ["pbcopy"]
          and calls[0][1].get("input") == b"hello mac")
    check("mac get_text reads pbpaste", got == "remote text"
          and calls[1][0] == ["pbpaste"])

calls.clear()
lin = LinuxClipboard()
with mock.patch("subprocess.run", side_effect=fake_run_ok):
    lin.set_text("hello x11")
    lin.get_text()
check("linux uses xclip -selection clipboard",
      calls[0][0] == ["xclip", "-selection", "clipboard", "-in"]
      and calls[1][0] == ["xclip", "-selection", "clipboard", "-out"])

with mock.patch("subprocess.run", side_effect=FileNotFoundError("no pbcopy")):
    check("failing subprocess degrades to False/'' (no crash)",
          mac.set_text("x") is False and mac.get_text() == "")

with mock.patch("subprocess.run", side_effect=fake_run_ok):
    import clip
    with mock.patch("sys.platform", "darwin"):
        port = clip.make_port()
    check("make_port picks pbcopy/pbpaste on macOS",
          isinstance(port, MacClipboard))
    with mock.patch("sys.platform", "linux"):
        port = clip.make_port()
    check("make_port picks xclip on linux", isinstance(port, LinuxClipboard))
    with mock.patch("clip.WindowsClipboard", side_effect=OSError("no user32")):
        with mock.patch("sys.platform", "win32"):
            port = clip.make_port()
    check("a port ctor failure falls back to the no-op base",
          type(port) is ClipboardPort)


# ── 2. InputHandler routing (agent wiring) ─────────────────────────────

print("== clipboard: InputHandler routing ==")

import importlib.util
spec = importlib.util.spec_from_file_location(
    "agent_mod", ROOT / "controlled" / "agent.py")
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)


class FakeInjector:
    def __init__(self):
        self.w, self.h = 1920, 1080


class FakeClip(ClipboardPort):
    def __init__(self):
        self.store = "agent-side text"

    def set_text(self, text):
        self.store = text
        return True

    def get_text(self):
        return self.store


fake = FakeClip()
h = agent.InputHandler(FakeInjector(), on_pointer=None)
h.clip = fake                       # the seam the agent wires up

replies = h.handle_dict({"type": "clipboard_set", "seq": 1, "text": "from mac"})
check("clipboard_set writes through the port", fake.store == "from mac")
check("clipboard_set yields no reply (fire and forget)", replies == [])

big = "y" * (MAX_TEXT + 100)
h.handle_dict({"type": "clipboard_set", "seq": 2, "text": big})
check("oversized clipboard_set is truncated before the port sees it",
      len(fake.store) == MAX_TEXT and fake.store.endswith("\u2026"))

replies = h.handle_dict({"type": "clipboard_req", "seq": 3})
check("clipboard_req replies with a clipboard message",
      len(replies) == 1 and replies[0]["type"] == "clipboard"
      and replies[0]["text"] == fake.store, str(replies))

h.clip = ClipboardPort()            # broken clipboard on the agent
replies = h.handle_dict({"type": "clipboard_req", "seq": 4})
check("broken port still replies (empty text, never hangs)",
      len(replies) == 1 and replies[0]["type"] == "clipboard"
      and replies[0]["text"] == "")

# old JSON v1 path (handle() string entry) — same routing
h.clip = fake                       # port back for the string-plane check
replies = h.handle('{"type":"clipboard_set","seq":5,"text":"json plane"}')
check("JSON v1 string frames route identically", fake.store == "json plane")


# ── 3. rcpb wire (Clipboard body) ────────────────────────────────────────

print("== clipboard: rcpb wire ==")

m = {"type": "clipboard", "seq": 9, "text": "wire text"}
enc = rcpb.encode_msg(m)
dec = rcpb.decode_msg(enc)
check("clipboard body roundtrips", dec["type"] == "clipboard"
      and dec["text"] == "wire text")

m2 = {"type": "clipboard_set", "seq": 10, "text": "clip set"}
dec2 = rcpb.decode_msg(rcpb.encode_msg(m2))
check("clipboard_set body roundtrips", dec2["type"] == "clipboard_set"
      and dec2["text"] == "clip set")

check("empty clipboard text decodes to '' (proto3 omission)",
      rcpb.decode_msg(rcpb.encode_msg({"type": "clipboard"})).get("text", "") == "")

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(0 if not FAIL else 1)
