#!/usr/bin/env python3
"""Unit tests for the agent's InputHandler (input plane semantics).

Run:  python3 test_input.py [path-to-controlled-dir]
Covers: pointer phases, button mapping (left/right/middle/none hover),
wheel convention, key/text injection, hello -> screen_meta, the
MultiTouchRsp-style loss detection + input_ack every 100 events.
"""
import importlib.util
import json
import sys
from pathlib import Path

AGENT = Path(sys.argv[1] if len(sys.argv) > 1 else
             Path(__file__).parent.parent / "controlled") / "agent.py"

spec = importlib.util.spec_from_file_location("agent_mod", AGENT)
agent = importlib.util.module_from_spec(spec)
sys.modules["agent_mod"] = agent
spec.loader.exec_module(agent)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  [{extra}]"))


class MockInjector:
    def __init__(self):
        self.calls = []
        self.w, self.h = 2560, 1440

    def resize(self, w, h):
        self.w, self.h = w, h

    def move_abs(self, nx, ny):
        self.calls.append(("move", round(nx, 3), round(ny, 3)))

    def button(self, which, down):
        self.calls.append(("btn", which, down))

    def wheel(self, dy, dx):
        self.calls.append(("wheel", dy, dx))

    def key(self, vk, down, unicode=False):
        self.calls.append(("key", vk, down, unicode))

    def text(self, s):
        self.calls.append(("text", s))


def touch(seq, x, y, phase="move", button=None, pid=0):
    p = {"id": pid, "x": x, "y": y, "phase": phase}
    if button:
        p["button"] = button
    return json.dumps({"type": "touch", "seq": seq, "pointers": [p]})


# 1. Android-compat: touch without button field -> left click
inj = MockInjector()
h = agent.InputHandler(inj)
h.handle(touch(1, 0.25, 0.5, "down"))
h.handle(touch(2, 0.30, 0.52, "move"))
h.handle(touch(3, 0.30, 0.52, "up"))
check("touch defaults to left button (Android compat)",
      inj.calls == [("move", 0.25, 0.5), ("btn", "left", True),
                    ("move", 0.3, 0.52), ("move", 0.3, 0.52),
                    ("btn", "left", False)], str(inj.calls))

# 2. right button honored
inj = MockInjector()
h = agent.InputHandler(inj)
h.handle(touch(1, 0.1, 0.1, "down", "right"))
h.handle(touch(2, 0.1, 0.1, "up", "right"))
check("right button honored",
      ("btn", "right", True) in inj.calls and ("btn", "right", False) in inj.calls)

# 3. hover (button "none") only positions the cursor
inj = MockInjector()
h = agent.InputHandler(inj)
h.handle(touch(1, 0.5, 0.5, "move", "none"))
check("hover move injects no clicks", inj.calls == [("move", 0.5, 0.5)],
      str(inj.calls))

# 4. wheel passthrough with the dy>0=down / dx>0=right convention
inj = MockInjector()
h = agent.InputHandler(inj)
h.handle(json.dumps({"type": "wheel", "seq": 1, "x": 0.5, "y": 0.5,
                     "dy": 2, "dx": 0}))
check("wheel passthrough", inj.calls == [("wheel", 2.0, 0.0)], str(inj.calls))

# 5. key + text (incl. non-ASCII, the IME path)
inj = MockInjector()
h = agent.InputHandler(inj)
h.handle(json.dumps({"type": "key", "seq": 1, "vk": 13, "down": True}))
h.handle(json.dumps({"type": "key", "seq": 2, "vk": 13, "down": False}))
h.handle(json.dumps({"type": "text", "seq": 3, "text": "hi 你好"}))
check("key down/up + unicode text",
      ("key", 13, True, False) in inj.calls
      and ("key", 13, False, False) in inj.calls
      and ("text", "hi 你好") in inj.calls, str(inj.calls))

# 6. hello -> screen_meta with the injector's size
inj = MockInjector()
h = agent.InputHandler(inj)
r = h.handle(json.dumps({"type": "hello", "seq": 0}))
check("hello replies screen_meta",
      r and r[0].get("type") == "screen_meta" and r[0]["w"] == 2560
      and r[0]["h"] == 1440, str(r))

# 7. seq loss detection + input_ack exactly at the 100th event
inj = MockInjector()
h = agent.InputHandler(inj)
for i in range(1, 41):
    h.handle(touch(i, 0.1, 0.1))
h.handle(touch(51, 0.1, 0.1))                      # gap: 41..50 missing
replies = []
for i in range(52, 111):
    replies += h.handle(touch(i, 0.1, 0.1))         # count hits 100 at seq 110
acks = [r for r in replies if r.get("type") == "input_ack"]
check("input_ack emitted at the 100th event", len(acks) == 1, str(acks))
if acks:
    ack = acks[0]
    check("input_ack appliedSeq", ack["appliedSeq"] == 110, str(ack))
    check("input_ack reports missing seqs (like MultiTouchRsp.lossNumbers)",
          set(ack["missing"]) == set(range(41, 51)), str(ack))

# 8. malformed input never crashes the agent
check("bad json ignored", h.handle("this is not json") == [])

print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
