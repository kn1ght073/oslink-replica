# From LDPlayer's screen to your phone — explained like you're 10

*This is the kid-friendly version of `docs/CONNECTION_FLOW.md`. Same story,
zero jargon (every grown-up word is explained the first time it shows up).
Everything here is real — it comes from taking apart the actual OSLink
programs, not from guessing. The detective reports are in
`docs/OSLINK_WINDOWS_ANALYSIS.md` and the audit PDF.*

---

## The big picture in one breath

Your PC is showing a game. Your phone is far away. OSLink makes the game
appear on your phone **live**, and when you touch the phone screen, your
finger pokes the game on the PC. It feels like the game is *inside* your
phone.

To do that, four things must happen, over and over, about 30 times every
second:

1. **Take** the picture out of the PC.
2. **Squish** it small enough to travel.
3. **Carry** it across the internet to the phone.
4. Send your **finger taps** back the other way.

Let's look at each one.

---

## 1. There is a pretend phone inside your PC

First, a secret: LDPlayer is not really "a program on Windows". It's a
**whole pretend Android phone living inside your computer** — like a
dollhouse inside your house. The game you play thinks it's running on a
normal Android phone. Windows just peeks through a window at that pretend
phone's screen.

This matters a lot. It means the picture we want to send isn't "whatever is
on the PC monitor" — it's the pretend phone's **own** screen. And a pretend
phone, just like a real one, has somebody whose only job is painting its
screen.

## 2. Taking the picture — the inside job

Every screen you've ever seen (phone, PC, TV) works the same way: somewhere
in memory there is a magic sketchbook called the **framebuffer**. An artist
(software called SurfaceFlinger on Android) paints every frame of the game
into this sketchbook, and the screen just displays whatever page the artist
finished last. The screen itself is dumb — the sketchbook is the truth.

So there are two ways to get the picture:

* **The outside way:** take a photograph of the monitor from outside. This
  is what screen-recording tools do. Problems: you also catch the window
  frame, the taskbar, other windows… and the photo is never perfectly in
  time with the game.
* **The inside way:** ask the artist to photocopy each sketchbook page the
  **moment it's finished**, and hand you the copy. Perfect picture, perfect
  timing, nothing extra in the frame.

The original OSLink does the inside way. Hidden inside the Windows program
(`C:\LDPlayer\OSLink\bin\`) we found a slightly-changed copy of a famous
open-source helper called **scrcpy** (they renamed it `ac_server`). It works
like this:

1. Windows programs talk to the pretend phone through a maintenance tunnel
   every Android has, called **ADB** (it's how developers fix phones).
   Since the pretend phone lives on the same PC, the tunnel is a short
   local one.
2. Through the tunnel, OSLink pushes its scrcpy helper *into* the pretend
   phone and runs it there, **inside**.
3. The helper asks Android's artist: "photocopy each page as you finish
   it." Android answers with the real frames — not photos of the monitor,
   but the game itself.
4. The helper also squishes the frames (next chapter) using the pretend
   phone's own special shrinking hardware, and sends them back down the
   tunnel to the OSLink program on the PC side.

No camera. No screenshots. No taskbar. That's why the picture is pixel-perfect
and never lags behind the game.

*(Fun fact: our replica mostly does the outside way for this part — it
photographs just the LDPlayer window, cropped tight to the game picture —
because it's simpler and works with every emulator. The original's inside
way is prettier; ours is easier to build and check. Both end up sending the
same thing to your phone: the game, nothing else.)*

## 3. Squishing the picture

Here's the problem: a raw HD picture is about **2 megabytes**. At 30
pictures per second that's 60 MB every second — like mailing 30 thick photo
albums to your phone *every second*. Impossible.

The fix is a clever trick called a **video codec** (H.264, sometimes H.265).
Instead of describing every picture completely, it works like telling a
friend a cartoon over the phone:

> "First frame: there's a red ball in the middle, a green floor, a blue
> sky — remember that whole picture."
> "Next frame: everything is the same, **except the ball moved a bit
> left**."
> "Next: ball moved left again. Sky once flickered white — that's just
> lightning, ignore it."

Your phone's friend-on-the-other-end (the decoder) redraws the first
picture from the full description, then just keeps moving the ball. This
shrinks the stream roughly **100–1000×** — from photo albums to a thin
envelope, small enough for even a phone on mobile data.

LDPlayer's pretend phone has a special *hardware* shrinking machine for
exactly this (that's what phone chips do all day), so squishing barely
costs any time at all.

## 4. The journey across the internet

Now the squished video has to physically get to the phone. Here we meet
the trip's biggest villain: your **home router**.

Think of your router as an apartment building that only lets *residents*
start calls out — nobody outside can ring your doorbell directly. If the PC
and the phone both live in such buildings (they do), neither can just
"knock on the door" of the other. This is called NAT, and it's why you
can't simply connect two home computers directly.

The journey needs three helpers:

* **The matchmaker friend (signaling).** Before anything else, the PC and
  the phone need to swap introductions: "Hi, I speak H.264, here are my
  addresses to try, here's my password." Both sides send these
  self-introduction letters to a mutual friend, who passes them along. In
  the replica, that friend is our little `signaling_server.py`; it hands
  over the letters and then steps out of the way — it never touches the
  video itself.
* **The "what's my address?" service (STUN).** Since the router hides
  your address, both sides ask a public service: "when I call you, what
  does my return address look like from outside?" With that, sometimes the
  two sides discover they *can* reach each other, and video flows
  **directly, PC to phone** — the fastest, most private way.
* **The post office (TURN relay).** When the walls are too thick (strict
  routers, mobile networks), the two sides ship their parcels to a public
  post office in the middle, which forwards everything both ways. Slower,
  but it always works.

Who carries the parcels in each product?

* **The original OSLink** rents a whole commercial courier company —
  **ZEGO**, a paid service for live video. Your PC "publishes" the game
  stream into a ZEGO room, and the phone "subscribes" to it. ZEGO's trucks
  are rented computers in giant server halls; the logs we decoded showed
  them on Alibaba Cloud. For the introductions, LDPlayer's own servers play
  matchmaker instead of our little script.
* **Our replica** uses the open standard called **WebRTC** — the same
  technology your browser uses for video calls. It tries direct delivery
  first, and only pays the "post office" (a TURN server) when direct fails.
  We even built a tiny homemade post office (`tools/mini_turn.py`, about
  1000 lines of Python) that speaks the official post-office rulebook
  (RFC 5766), so you don't have to rent one.

One more lane travels with the video: a tiny **walkie-talkie channel**
(a "datachannel") just for your finger taps. It's only about 1 KB per
second — smaller than this sentence — so it stays instant even when the
video lane is gasping on a bad connection.

## 5. Your finger travels back

When you touch the phone screen, the controller doesn't send "pixel
123,456". It sends **fractions of the picture**: "0.37 from the left, 0.62
from the top" — like saying "a bit left of the middle, a bit below
center". Why fractions? So it doesn't matter what size the window is on
the other side, or whether the phone is held upright or sideways: the same
fraction always means the same spot in the game.

Each tap is wrapped in a super-compact little note (a format called
**protobuf** — think of it as filling a tiny form instead of writing a
letter: field 1 = the x fraction, field 2 = the y fraction, field 3 = is
the finger down…). Each note gets a counting number (1, 2, 3…) so missing
notes can be noticed.

On the PC side, the note is turned back into a **real touch inside the
pretend phone** — exactly like your finger touching the pretend phone's
glass. That is the second part of the scrcpy magic: the same helper that
copies pages *in* can also poke touches *in*. And because the touch
happens inside the pretend phone (not as a fake mouse click on the
outside), the game sees a genuine multi-touch finger: pinches, drags and
two-finger taps all work, and taps never land in the wrong spot.

*(The replica does this too — different tools, same idea: it walks into
the pretend phone through the ADB tunnel and writes the touch straight
into Android's touch-listening nerves.)*

## 6. How the two sides find each other (the "link")

How do the PC and the phone even know about each other? No addresses are
typed anywhere. That's the matchmaker's job:

* **The original:** both the PC program and the phone app log into the
  same **LDPlayer account** (the "Login with Google" button just signs you
  into that account using your Google name — Google never carries your
  video). The PC registers itself as a *device* on the account; the phone
  app shows the account's device list — tap your PC, and the servers
  introduce you to each other, then step away.
* **The replica:** no accounts at all. The signaling server hands out
  **links** that contain a room name, like
  `http://<pc-address>:8443/?room=demo`. The agent joins room `demo`, your
  phone's browser opens that link and joins the same room — and the
  matchmaker introduces them. The link **is** the pairing.

About "Mac *and* phone at the same time": the agent runs **one** photocopier
(the screen capture) and hands copies to every controller — a second browser
joining gets its own private stream without bothering the first (multi-view).
One rule though: there is only one keyboard/mouse on the PC, so if two
controllers poke at the same time, both pokes happen — last writer wins,
like two kids sharing one crayon.

## 7. The whole loop, once more

```
 pretend phone              PC program                 internet              your phone
┌─────────────────┐      ┌──────────────────┐      ┌────────────────┐   ┌───────────────┐
│ game draws     │      │ squished video   │      │  direct lane   │   │ unsquish      │
│ frames into a  │ photocopy▶+ walkie-    │      │  or the TURN   │ ▶ │ (H.264        │
│ sketchbook     │      │ talkie lane out  │      │  post office   │   │  decoder)     │
└─────────────────┘      └──────────────────┘      └────────────────┘   └───────────────┘
       ▲                                                                    │
       │  real finger pokes, written into Android's touch nerves           │
       └────────────── tiny protobuf notes: "0.37 left, 0.62 top" ◀─────────┘
```

Take → squish → carry → poke. Thirty times a second, in both directions,
for as long as you play.

## 8. Grown-up words, translated

| Kid version | Grown-up version |
|---|---|
| pretend phone inside the PC | Android emulator (LDPlayer) |
| the artist's sketchbook | framebuffer / SurfaceFlinger |
| photocopying pages the moment they're done | scrcpy virtual display capture (via ADB into the guest) |
| photographing the monitor from outside | desktop/window capture (GDI/DXGI/OBS, or `mss` in the replica) |
| shrinking machine / describing only changes | video encoding, H.264/H.265 (libx264 / MediaCodec / NVENC) |
| mutual friend swapping introduction letters | signaling (SDP offer/answer exchange) |
| "what's my address?" service | STUN server |
| post office forwarding parcels both ways | TURN relay (RFC 5766; coturn or `tools/mini_turn.py`) |
| commercial courier company | ZEGO Express RTC (the original's media plane) |
| walkie-talkie lane for taps | ordered datachannel (WebRTC) or ZEGO's ordered control stream |
| tiny forms instead of letters | protobuf (`LD.Msg` in the original, `rc.Msg` in the replica) |
| fractions of the picture | normalized [0,1] coordinates |
| poking the pretend phone's glass | evdev touch injection inside the Android guest |
| device list in an account | pairing via the LDPlayer account backend |
| a link with a room name | pairing via `?room=` on the signaling server |

## 9. Want to actually touch it?

The grown-up guides with every command, ready to run:

* `docs/SETUP_LDPLAYER.md` — run the replica against LDPlayer on your PC
* `docs/SETUP_WINDOWS.md`, `docs/SETUP_MAC.md`, `docs/SETUP_ANDROID.md` — one guide per side
* `docs/SETUP_TURN.md` — build/rent the "post office" and test it
* `docs/CONNECTION_FLOW.md` — this same story, told with the real part names
