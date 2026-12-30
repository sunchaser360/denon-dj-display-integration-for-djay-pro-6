#!/usr/bin/env python3
"""Denon DJ Display Integration for djay Pro 6

Shows the decks of djay Pro 6 on the screen of a Denon DJ device.

Author: jenztag

djay Pro:      Settings > Advanced > Enable OSC, 127.0.0.1, port 10000
Denon DJ:      Computer Mode, connected by USB. Tested with the SC LIVE 4. Every other
               Denon DJ device that offers a screen over USB is tried as well.
Installation:  python3 -m pip install pyusb libusb-package pillow numpy
Start:         python3 denon_djay_display.py   (start it before loading tracks)
No device:     If no such device is connected, the screen opens in the browser.
               With --window this happens even when a device is connected.
Quit:          Ctrl+C

Title, BPM, time and so on arrive over OSC. djay does not send a waveform, so it is
computed from the audio file. The path comes from djay's library, otherwise Spotlight
or --music help to find the file.
Without a file (streaming, for example) the waveform builds up from the OSC level meter
while the track plays. Tapping a waveform changes the zoom of all decks.

The beatgrid comes from djay's bar and beat position. Waveforms computed from files are
shifted by up to 60 ms so that the kicks sit on djay's grid
(turn this off with --no-align, shift by hand with --offset MILLISECONDS).

Cue points are read from djay's library, including color and name. djay reports sections
(Intro, Drop and so on) only for the current position. They are remembered while playing,
and also when you click them one after another in djay. Upcoming sections that are not
known yet are estimated from the audio file (paler color).

USB protocol: https://github.com/inmusic-software/mpc-remote-screen-sdk
Third-party notices: see NOTICES.txt
"""
import argparse
import contextlib
import hashlib
import http.server
import io
import json
import math
import os
import queue
import random
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import wave as wave_module
import webbrowser
import zlib
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont

DENON_VID = 0x15E4                              # Denon DJ, shared with Numark
CONTROL, PINGPONG, SCREEN, TOUCH = 0, 1, 2, 3   # services
INITIAL_PING, ONGOING_PING, LAST_PING = 0, 1, 2
INITIAL_PONG, ONGOING_PONG, LAST_PONG = 3, 4, 5
UI_PING = 6
RGB_ORDER = 0x2
FINGER_DOWN = 0x10


# ---------- Messages ----------

def frame(service, body):
    return struct.pack("<IB", len(body) + 1, service) + body


def ping(session, kind):
    return frame(PINGPONG, struct.pack("<IB", session, kind))


def control(name, param=""):
    out = b""
    for text in (name, param):
        raw = text.encode()
        out += struct.pack("<I", len(raw)) + raw
    return frame(CONTROL, out)


def image_message(img, x=0, y=0):
    head = struct.pack("<IHHHH", RGB_ORDER, x, y, img.width, img.height)
    return frame(SCREEN, head + zlib.compress(img.convert("RGB").tobytes(), 3))


def parse_control(body):
    values, pos = [], 0
    for _ in range(2):
        (n,) = struct.unpack_from("<I", body, pos)
        values.append(body[pos + 4:pos + 4 + n].decode("utf-8", "replace"))
        pos += 4 + n
    return tuple(values)


class Reassembler:
    """Reassembles messages from the byte stream of a USB endpoint."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        while len(self.buf) >= 4:
            (n,) = struct.unpack_from("<I", self.buf)
            if n > 4 * 1024 * 1024:             # out of sync: discard
                self.buf.clear()
                return
            if len(self.buf) < 4 + n:
                return
            message = bytes(self.buf[4:4 + n])
            del self.buf[:4 + n]
            if message:
                yield message[0], message[1:]


# ---------- USB ----------

class DeviceMissing(Exception):
    pass


def usb_text(usb, dev, index):
    """USB string of a device, or "" if it has none or does not reveal it."""
    try:
        return (usb.util.get_string(dev, index) or "").strip("\0 ") if index else ""
    except (usb.core.USBError, NotImplementedError, ValueError):
        return ""


def find_screens(usb, devices):
    """Returns (screens, others): Denon DJ devices with and without a screen interface.

    The model does not matter. inMusic marks the screen with the interface class FF/01/00,
    which only exists in Computer Mode.
    """
    screens, others = [], []
    for dev in devices:
        try:
            intfs = list(dev.get_active_configuration())
        except (usb.core.USBError, NotImplementedError):
            intfs = []
        match = [i for i in intfs if (i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol) == (0xFF, 1, 0)]
        if dev.idVendor != DENON_VID and not match:
            continue                            # do not query unrelated devices
        maker = usb_text(usb, dev, dev.iManufacturer)
        product = usb_text(usb, dev, dev.iProduct)
        texts = [maker, product] + [usb_text(usb, dev, i.iInterface) for i in match]
        known = any(texts)
        if not (any("denon" in t.lower() for t in texts) or dev.idVendor == DENON_VID and not known):
            continue                            # another brand
        name = f"{product or 'Denon DJ device'} ({dev.idVendor:04x}:{dev.idProduct:04x})"
        if match:
            screens.append((name, dev, match[0]))
        else:
            others.append((name, [f"{i.bInterfaceClass:02x}/{i.bInterfaceSubClass:02x}/{i.bInterfaceProtocol:02x}"
                                  for i in intfs]))
    return screens, others


class UsbTransport:
    def __init__(self):
        import libusb_package
        import usb.core
        import usb.util
        self.usb = usb
        screens, others = find_screens(usb, usb.core.find(find_all=True, backend=libusb_package.get_libusb1_backend()))
        for name, intfs in others:
            print(f"{name} is connected but offers no screen. Is Computer Mode on?")
            print(f"  USB interfaces: {', '.join(intfs) or 'not readable'}")
        if not screens:
            raise DeviceMissing
        # No set_configuration(): it would briefly disconnect audio and MIDI.
        for self.name, self.dev, self.intf in screens:
            try:
                usb.util.claim_interface(self.dev, self.intf.bInterfaceNumber)
                break
            except usb.core.USBError as e:
                print(f"The screen of {self.name} is in use ({e}).")
        else:
            sys.exit("Please quit VirtualDJ, Serato and Engine DJ.")
        print(f"Using the screen of {self.name}")

        ends = {}
        for ep in self.intf:
            bulk = usb.util.endpoint_type(ep.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
            is_in = usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_IN
            ends["bulk" if bulk else "intr", "in" if is_in else "out"] = ep
            print(f"  Endpoint 0x{ep.bEndpointAddress:02x} {'Bulk' if bulk else 'Interrupt'} "
                  f"{'IN' if is_in else 'OUT'}")
        self.bulk_out = ends["bulk", "out"]
        self.intr_out = ends.get(("intr", "out"), self.bulk_out)
        self.inputs = [ends[k] for k in (("bulk", "in"), ("intr", "in")) if k in ends]

    def send(self, data, small=False):
        ep = self.intr_out if small else self.bulk_out
        if ep.write(data, timeout=3000) != len(data):
            raise OSError("Incomplete USB transfer")

    def read(self, ep):
        try:
            return bytes(ep.read(4096, timeout=250))
        except self.usb.core.USBTimeoutError:
            return b""

    def close(self):
        self.usb.util.release_interface(self.dev, self.intf.bInterfaceNumber)
        self.usb.util.dispose_resources(self.dev)


# ---------- Session ----------

class RemoteScreen:
    def __init__(self, transport):
        self.t = transport
        self.session = 0
        self.connected = threading.Event()
        self.stopping = threading.Event()
        self.error = None
        self.last_pong = 0.0
        self.touches = queue.Queue()
        self.bulk_lock = threading.Lock()
        self.shown = None
        self.threads = [threading.Thread(target=self._guard, args=(self._read, ep), daemon=True)
                        for ep in transport.inputs]
        self.threads.append(threading.Thread(target=self._guard, args=(self._keepalive,), daemon=True))

    def start(self):
        for t in self.threads:
            t.start()

    def _guard(self, func, *args):
        try:
            func(*args)
        except Exception as e:                  # report thread errors to main
            if not self.stopping.is_set():
                self.error = e
                self.stopping.set()

    def _keepalive(self):
        while not self.stopping.is_set():
            if self.connected.is_set() and time.monotonic() - self.last_pong > 5:
                print("No response, reconnecting ...")
                self.connected.clear()
            if self.connected.is_set():
                self.t.send(ping(self.session, ONGOING_PING), small=True)
            else:
                self.session = random.randrange(1, 0x7FFF)
                self.t.send(ping(self.session, INITIAL_PING), small=True)
            self.t.send(ping(self.session, UI_PING), small=True)
            self.stopping.wait(2)

    def _read(self, ep):
        parser = Reassembler()
        while not self.stopping.is_set():
            for service, body in parser.feed(self.t.read(ep)):
                self._handle(service, body)

    def _handle(self, service, body):
        if service == PINGPONG and len(body) >= 5:
            session, kind = struct.unpack_from("<IB", body)
            self.last_pong = time.monotonic()
            if kind == LAST_PONG or session != self.session:
                self.connected.clear()
            elif kind == INITIAL_PONG and not self.connected.is_set():
                for name, param in (("smex.protocolversion", "1"), ("smex.version", "1"),
                                    ("smex.screensaver.set", "off")):
                    self._bulk(control(name, param))
                self.connected.set()
        elif service == CONTROL:
            name, param = parse_control(body)
            print(f"  Device: {name} = {param!r}")
        elif service == TOUCH and len(body) >= 24:
            x, y, mods, index, _ = struct.unpack_from("<ffIiQ", body)
            self.touches.put((index, x, y, bool(mods & FINGER_DOWN)))

    def _bulk(self, data):
        with self.bulk_lock:
            self.t.send(data)

    def show(self, img, x=0, y=0):
        self._bulk(image_message(img, x, y))

    def flush(self):
        pass

    def present(self, img):
        """Shows img and transfers only the area that changed."""
        shown = self.shown
        if shown is None or shown.size != img.size:
            self._bulk(image_message(img))
        else:
            box = ImageChops.difference(shown, img).getbbox()
            if box is None:
                return
            self._bulk(image_message(img.crop(box), box[0], box[1]))
        self.shown = img.copy()

    def close(self):
        self.stopping.set()
        for t in self.threads:
            if t.is_alive():
                t.join(4)
        try:
            self.t.send(ping(self.session, LAST_PING), small=True)
        except Exception:
            pass
        self.t.close()


# ---------- Screen in the browser ----------

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Denon DJ Display Integration for djay Pro 6</title><style>
html,body{margin:0;height:100%;background:#000;overflow:hidden}
canvas{position:fixed;inset:0;margin:auto;max-width:100vw;max-height:100vh;width:auto;height:auto;
touch-action:none;cursor:pointer}
p{position:fixed;inset:0;margin:auto;height:4em;text-align:center;color:#fff;font:20px -apple-system,sans-serif}
p[hidden]{display:none}</style></head><body><canvas></canvas><p>Connecting ...</p><script>
const c=document.querySelector('canvas'),g=c.getContext('2d'),p=document.querySelector('p');let seen=-1;
function fit(){const k=Math.min(innerWidth/c.width,innerHeight/c.height);
c.style.width=c.width*k+'px';c.style.height=c.height*k+'px'}
onresize=fit;
async function loop(){for(;;){try{const r=await fetch('/frame?'+seen,{cache:'no-store'});
if(r.status===200){seen=+r.headers.get('X-Frame');const b=await createImageBitmap(await r.blob());
if(c.width!==b.width||c.height!==b.height){c.width=b.width;c.height=b.height;fit()}
g.drawImage(b,0,0);b.close()}p.hidden=true}
catch(e){p.hidden=false;p.textContent='The program has stopped. This page continues when you restart it.';seen=-1;
await new Promise(f=>setTimeout(f,1000))}}}
function send(e,down){const b=c.getBoundingClientRect();fetch('/touch',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify([e.pointerId,(e.clientX-b.left)/b.width*c.width,
(e.clientY-b.top)/b.height*c.height,down])}).catch(()=>{})}
c.onpointerdown=e=>{c.setPointerCapture(e.pointerId);send(e,true)};
c.onpointerup=c.onpointercancel=e=>send(e,false);
onkeydown=e=>{if(e.key==='f')document.fullscreenElement?document.exitFullscreen():document.body.requestFullscreen()};
loop()</script></body></html>"""


class BrowserScreen:
    """Stand-in for the device: shows the same picture in the browser, reachable only from this Mac."""

    PORT = 8804

    def __init__(self, open_browser=True):
        self.session, self.error = 1, None
        self.connected, self.stopping = threading.Event(), threading.Event()
        self.touches = queue.Queue()
        self.frame, self.number, self.jpeg = None, 0, (None, b"")
        self.ready, self.dirty = None, False
        self.changed = threading.Condition()
        self.open_browser = open_browser
        screen = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30

            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", kind="text/html; charset=utf-8", **headers):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", kind)
                self.send_header("Cache-Control", "no-store")
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(body)

            def allowed(self):
                """Only our own page may connect, not other websites open in the same browser."""
                origin = self.headers.get("Origin")
                return self.headers.get("Host") == screen.host and origin in (None, "http://" + screen.host)

            def do_GET(self):
                if not self.allowed():
                    self.reply(403)
                elif self.path == "/":
                    self.reply(200, PAGE.encode())
                elif self.path.startswith("/frame?"):
                    number, data = screen.next_frame(self.path[7:])
                    if data is None:
                        self.reply(204)
                    else:
                        self.reply(200, data, "image/jpeg", X_Frame=str(number))
                else:
                    self.reply(404)

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if 0 < size < 1000 else b""
                if not self.allowed() or self.headers.get("Content-Type") != "application/json":
                    self.close_connection = True
                    self.reply(403)
                    return
                try:
                    index, x, y, down = json.loads(body)
                    screen.touches.put((int(index), float(x), float(y), bool(down)))
                    self.reply(204)
                except (ValueError, TypeError):
                    self.reply(400)

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, address):   # the browser closed the connection
                pass

        try:
            self.server = Server(("127.0.0.1", self.PORT), Handler)
        except OSError:
            self.server = Server(("127.0.0.1", 0), Handler)     # port in use: take a free one
        self.host = f"127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.connected.set()
        print(f"Screen in the browser: http://{self.host}  (press F for full screen)")
        if self.open_browser:
            webbrowser.open(f"http://{self.host}")

    def show(self, img, x=0, y=0):
        with self.changed:
            if self.frame is None or (x, y) == (0, 0) and img.size != self.frame.size and img.height > self.frame.height:
                self.frame = Image.new("RGB", img.size)
            self.frame.paste(img, (x, y))
            self.dirty = True

    def flush(self):
        """Releases the finished picture."""
        with self.changed:
            if self.dirty:
                self.ready, self.dirty = self.frame.copy(), False
                self.number += 1
                self.changed.notify_all()

    def next_frame(self, seen):
        """Waits up to 5 seconds for a picture newer than seen."""
        with self.changed:
            self.changed.wait_for(lambda: self.number and str(self.number) != seen, 5)
            if not self.number or str(self.number) == seen:
                return 0, None
            number = self.number
            if self.jpeg[0] != number:
                out = io.BytesIO()
                self.ready.save(out, "JPEG", quality=88, subsampling=0)
                self.jpeg = (number, out.getvalue())
            return self.jpeg

    def close(self):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()


def open_screen(window):
    """Opens the screen of the device, or the browser screen without a device or with --window."""
    if not window:
        try:
            return RemoteScreen(UsbTransport())
        except DeviceMissing:
            print("No Denon DJ screen in Computer Mode found, showing the screen in the browser.")
    return BrowserScreen()


# ---------- djay over OSC ----------

RATE = 150          # waveform columns per second
DECK_COLORS = {1: (64, 156, 255), 2: (255, 96, 80), 3: (80, 220, 130), 4: (255, 196, 70)}
CACHE = Path.home() / "Library/Caches/denon-djay-display"
OLD_CACHE = CACHE.with_name("sclive4-djay")      # name in earlier versions


def osc_messages(data, depth=0):
    """Yields (address, first value) from an OSC packet, bundles included."""
    def text(i):
        end = data.index(0, i)
        return data[i:end].decode("utf-8", "replace"), (end + 4) & ~3

    if data.startswith(b"#bundle\0"):
        i = 16
        while depth < 8 and i + 4 <= len(data):
            (n,) = struct.unpack_from(">i", data, i)
            if n <= 0 or i + 4 + n > len(data):
                return
            yield from osc_messages(data[i + 4:i + 4 + n], depth + 1)
            i += 4 + n
        return
    address, i = text(0)
    tags, i = text(i) if i < len(data) else (",", i)
    tag, value = tags[1:2], None
    if tag in ("i", "f", "d", "h"):
        (value,) = struct.unpack_from({"i": ">i", "f": ">f", "d": ">d", "h": ">q"}[tag], data, i)
        if not math.isfinite(value):
            value = None
    elif tag == "s":
        value = unescape(text(i)[0]).strip()
    elif tag in ("T", "F"):
        value = tag == "T"
    yield address, value


def unescape(s):
    """Reverses Apple's "non-lossy ASCII": \\326 = Ö (octal), \\u2019 = ’, \\\\ = \\."""
    def repl(m):
        code = m.group(1)
        if code == "\\":
            return code
        return chr(int(code[1:], 16) if code[0] == "u" else int(code, 8))
    s = re.sub(r"\\(u[0-9a-fA-F]{4}|[0-7]{3}|\\)", repl, s)
    return s.encode("utf-16", "surrogatepass").decode("utf-16", "replace")      # join emoji surrogate pairs


class Wave:
    """Waveform of a track: height 0..255 and color per column."""

    def __init__(self, n, source):
        self.amp = np.zeros(n, np.uint8)
        self.rgb = np.full((n, 3), (120, 170, 210), np.uint8)
        self.source = source            # "file" or "live"
        self.version = 0
        self.lut = None                 # lookup table for the display height
        self.bass = None                # bass, mids, highs, 0..255 each, files only
        self.onset = None               # attacks (bass and mids), files only


    def heights(self, amp):
        """Display height 0..255. Live levels in dB are relative to the loudest part of the track."""
        if self.source != "live":
            return amp
        if self.lut is None or self.lut[0] != self.version // 50:
            known = self.amp[self.amp > 0]
            peak = np.percentile(known, 99) if len(known) else 255
            db = np.minimum((np.arange(256) - peak) * 60 / 255, 0)
            lut = (255 * 10 ** (db * 1.5 / 20)).astype(np.uint8)    # exponent 1.5 makes the beats stand out
            lut[0] = 0
            self.lut = (self.version // 50, lut)
        return self.lut[1][amp]



class Segments:
    """Section types of a track, recorded while playing (20 values per second, 0 = unknown)."""

    RATE = 20

    def __init__(self, duration):
        self.codes = np.zeros(int(duration * self.RATE) + self.RATE, np.uint8)
        self.names = [""]
        self.version = 0
        self.points = []                # seen after jumps: (time, type, next type, on the downbeat?)
        self.estimate = []              # estimated from the audio file: (start, end, name)

    def mark(self, a, b, name):
        if name not in self.names:
            if len(self.names) > 200:
                return
            self.names.append(name)
        self.codes[math.ceil(a * self.RATE):int(b * self.RATE) + 1] = self.names.index(name)
        self.version += 1

    def point(self, t, name, following, on_bar):
        """Remembers a position jumped to and fills gaps between matching neighbors."""
        self.points = sorted([p for p in self.points if abs(p[0] - t) > 0.1] + [(t, name, following, on_bar)],
                             key=lambda p: p[0])
        ends = [*self.points[1:], None]
        for (a, x, x_next, _), q in zip(self.points, ends):
            if q is None:
                b = len(self.codes) / self.RATE if x_next == "" else None
            else:
                same = q[1] == x and q[2] == x_next
                b = q[0] if same or (q[1] == x_next and q[3]) else None
            if b is None:
                continue
            known = self.codes.copy()
            self.mark(a, b - 1 / self.RATE, x)
            self.codes = np.where(known > 0, known, self.codes)     # what has been played takes priority

    def plan(self, now, following):
        """All sections as (start, end, name, confirmed), gaps filled from the estimate."""
        known = self.runs(0, len(self.codes) / self.RATE)
        result, named = [(a, b, n, True) for a, b, n in known], False
        for a, b, guess in self.estimate:
            upcoming = not named and following and now is not None and a > now
            inside = [k for k in known if k[0] < b - 0.1 and k[1] > a + 0.1]
            if upcoming:
                named = True
                guess = following
            start = a
            for x, y, name in inside:
                if x - start > 0.3:
                    result.append((start, x, guess, False))
                start, guess = max(start, y), name      # the rest of a section is named like its known part
            if b - start > 0.3:
                result.append((start, b, guess, False))
        merged = []
        for a, b, name, sure in sorted(result):
            last = merged[-1] if merged else None
            if last and not sure and not last[3] and last[2] == name and abs(last[1] - a) < 0.1 and a not in [
                    e[0] for e in self.estimate]:
                merged[-1] = (last[0], b, name, sure)
            else:
                merged.append((a, b, name, sure))
        return merged

    def runs(self, t0, t1):
        """Contiguous sections (start, end, name) between t0 and t1."""
        first = max(0, int(t0 * self.RATE))
        part = self.codes[first:max(first, int(t1 * self.RATE) + 2)]
        if not len(part):
            return []
        cuts = [0, *(np.flatnonzero(np.diff(part)) + 1), len(part)]
        return [((first + a) / self.RATE, (first + b) / self.RATE, self.names[part[a]])
                for a, b in zip(cuts, cuts[1:]) if part[a]]


class Grid:
    """Beatgrid of a deck, smoothed from many (time, beat) pairs sent by djay.

    Single pairs jitter because time and bar position arrive in separate messages.
    The median over the last 1.5 seconds or so is steady.
    """

    def __init__(self):
        self.samples = deque(maxlen=90)
        self.beat = self.ref = None     # beat length and (time, beat number) in song time

    def jump(self):
        self.samples.clear()            # the old grid stays valid until new values arrive

    def add(self, t, bar, phase, bpm):
        if not bpm or not 0.1 < phase < 3.9:            # around the bar line, bar may not match phase
            return
        beat = 60 / bpm
        n = (bar - 1) * 4 + phase if bar is not None else phase + 4 * round((t / beat - phase) / 4)
        self.samples.append((t, n))
        if len(self.samples) < 5 and self.ref:
            return
        ts, ns = np.array(self.samples).T
        if len(ts) >= 60 and np.ptp(ns) > 1.5:          # track with a changing tempo?
            local = np.polyfit(ns, ts, 1)[0]
            if 0.005 < abs(local / beat - 1) < 0.2:
                beat = local
        self.beat = beat
        self.ref = (float(np.median(ts - ns * beat)) + n * beat, n)

    def guess(self, t, bar, phase, bpm):
        """Preliminary grid from the last known state, for example for a track that is not playing yet."""
        if len(self.samples) < 5 and t is not None and phase is not None and bpm:
            self.beat = 60 / bpm
            self.ref = (t, (bar - 1) * 4 + phase if bar is not None
                        else phase + 4 * round((t / self.beat - phase) / 4))

    def time_of(self, n):
        return self.ref[0] + (n - self.ref[1]) * self.beat

    def beat_at(self, t):
        return self.ref[1] + (t - self.ref[0]) / self.beat


class Deck:
    def __init__(self, number):
        self.number = number
        self.last_meta, self.play, self.last_bpm = {}, {}, None
        self.cue_note, self.plan = False, []
        self.time = self.time_at = None
        self.meta_at = 0.0
        self.clear()

    def clear(self):
        # play is kept: djay does not resend unchanged values for the next track
        self.meta = {}
        self.wave = self.wave_key = self.segments = self.estimated = None
        self.cues, self.cue_key = [], None
        self.prev_time = None
        self.speed = 0.0
        self.jumped = None              # (clock time, song time) of the last jump
        self.estimated, self.estimated_at = None, 0.0
        self.grid = Grid()
        self.shift, self.shifts, self.aligned_at = 0.0, [], 0.0

    @property
    def rate(self):
        base, bpm = self.song_bpm, self.play.get("bpm")
        return bpm / base if base and bpm else 1.0

    @property
    def song_bpm(self):
        """Original tempo. The same tempo as the previous track may not be sent again."""
        bpm, last = self.play.get("bpm"), self.last_bpm
        if self.meta.get("bpm"):
            return self.meta["bpm"]
        return last if last and bpm and 0.84 < bpm / last < 1.16 else bpm

    def set_time(self, t, now):
        if self.time is not None and 0 < now - self.time_at < 0.5:
            step, dt = t - self.time, now - self.time_at
            if abs(step - self.rate * dt) > 0.3:
                self.grid.jump()
                self.jumped = (now, t)
            if step == 0:
                self.speed = 0.0 if dt > 0.005 else self.speed
            else:                                       # normal playback or scratching?
                self.speed = self.rate if 0 < step < 0.1 else 0.0
        else:
            self.speed = 0.0
        self.time, self.time_at = t, now

    def now(self, at):
        """Song time at clock time at, extrapolated between two messages."""
        if self.time is None:
            return None
        return self.time + self.speed * min(max(at - self.time_at, 0), 0.05)

    @property
    def active(self):
        loaded = self.meta.get("loaded")
        # loaded is None if the track was loaded before this program started
        return bool(self.meta.get("title") or loaded or (loaded is None and (self.play.get("time") or 0) > 0))


class DjayState:
    """Current state of all decks, filled from OSC."""

    ADDRESS = re.compile(r"/djay/(mixer/)?turntable([1-4])/(.+)")

    def __init__(self):
        self.decks = {n: Deck(n) for n in range(1, 5)}
        self.lock = threading.RLock()
        self.heard = 0.0
        self.stop = threading.Event()

    def listen(self, port):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            sys.exit(f"UDP port {port} is in use. Is another OSC program already running?")
        s.settimeout(0.25)
        self.sock = s
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                data = self.sock.recv(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                messages = list(osc_messages(data))
            except (ValueError, struct.error):
                continue
            with self.lock:
                for address, value in messages:
                    self.apply(address, value)

    def apply(self, address, value):
        m = self.ADDRESS.fullmatch(address)
        if not m:
            return
        now = time.monotonic()
        self.heard = now
        d, key = self.decks[int(m.group(2))], m.group(3)
        if m.group(1):
            if key == "meter" and value is not None:
                self._meter(d, value)
        elif key.startswith("song/"):
            key = key[5:]
            d.meta_at = now
            if key == "loaded" and not value:
                d.last_meta = {**d.meta} if d.meta.get("title") else d.last_meta
                save_live(d)
                d.clear()
            elif key == "loaded" and not d.meta.get("title"):
                d.meta = {**d.last_meta, **d.meta}      # same track loaded again
            elif key == "title" and d.meta.get("title") not in (None, value):
                save_live(d)
                d.wave = d.wave_key = d.segments = d.prev_time = d.estimated = None
                d.cues, d.cue_key = [], None
                d.grid, d.shift, d.shifts = Grid(), 0.0, []
            d.meta[key] = bool(value) if key == "loaded" else value
            if key == "bpm" and value:
                d.last_bpm = value
                d.grid.jump()                           # tempo new or corrected
        elif key.startswith("playback/"):
            key = key[9:]
            d.play[key] = value
            if key == "time" and value is not None:
                d.set_time(value, now)
            elif key == "barPhase" and value is not None and d.time is not None:
                d.grid.add(d.now(now), d.play.get("bar"), value, d.song_bpm)
        elif key.startswith("loop/"):
            d.play[key] = value

    def _meter(self, d, db):
        """Fallback without an audio file: record the level at the current position."""
        t = d.play.get("time")
        prev, d.prev_time = d.prev_time, t
        if t is None or prev is None or not 0 < t - prev < 0.25:   # paused, reversed or jumped
            return
        if d.segments is not None and d.play.get("segment/type"):
            d.segments.mark(prev, t, d.play["segment/type"])
        if d.wave is None or d.wave.source != "live":
            return
        level = int(255 * min(1, max(0, (db + 48) / 60)))      # -48 to +12 dB
        a, b = int(prev * RATE), int(t * RATE) + 1
        d.wave.amp[a:b] = np.maximum(d.wave.amp[a:b], max(level, 1))
        d.wave.version += 1


# ---------- Estimating the structure ----------

def estimate_sections(wave, grid, duration, shift=0.0):
    """Splits a track at bar lines into sections of similar energy and names them roughly."""
    first = math.ceil((0 - grid.ref[0]) / grid.beat / 4 + grid.ref[1] / 4 - 0.01)
    count = int((duration - grid.time_of(first * 4)) / (4 * grid.beat))
    if not 12 <= count <= 1500 or wave.bass is None:
        return []
    bars = np.array([grid.time_of((first + i) * 4) for i in range(count + 1)])
    edges = np.clip(((bars + shift) * RATE).astype(int), 0, len(wave.amp) - 1)
    spans = np.maximum(np.diff(edges), 1)

    def per_bar(x):
        total = np.concatenate([[0.0], np.cumsum(x.astype(np.float64))])
        v = (total[edges[1:]] - total[edges[:-1]]) / spans
        return v / max(np.percentile(v, 95), 1e-6)

    bass, level = per_bar(wave.bass[:, 0]), per_bar(wave.amp)
    mid, high = per_bar(wave.bass[:, 1]), per_bar(wave.bass[:, 2])
    f = np.clip(np.stack([bass * 1.5, level, mid * 0.7, high], 1), 0, 2)
    s1 = np.concatenate([np.zeros((1, 4)), np.cumsum(f, 0)])
    s2 = np.concatenate([[0.0], np.cumsum((f ** 2).sum(1))])
    # Best split: similar bars together, preferring lengths of 8 (or 4) bars
    best, back = np.full(count + 1, np.inf), np.zeros(count + 1, int)
    best[0] = 0
    for end in range(1, count + 1):
        start = np.arange(max(0, end - 64), end)
        n = end - start
        spread = s2[end] - s2[start] - ((s1[end] - s1[start]) ** 2).sum(1) / n
        price = np.where(n % 8 == 0, 0.7, np.where(n % 4 == 0, 1.0, 2.0)) + np.where(n < 4, 1.5, 0)
        price = np.where((start == 0) | (end == count), 0.7, price)     # the ends may have odd lengths
        cost = best[start] + spread + price
        i = int(cost.argmin())
        best[end], back[end] = cost[i], start[i]
    cuts = [count]
    while cuts[-1] > 0:
        cuts.append(int(back[cuts[-1]]))
    cuts = cuts[::-1]
    parts = list(zip(cuts, cuts[1:]))
    low = [bass[a:b].mean() for a, b in parts]
    loud = [level[a:b].mean() for a, b in parts]
    names = []
    for i, (a, b) in enumerate(parts):
        full = low[i] > 0.6 and loud[i] > 0.6
        after = i + 1 < len(parts) and low[i + 1] > 0.6 and loud[i + 1] > 0.6
        if i == 0:
            name = "Intro"
        elif i == len(parts) - 1:
            name = "Outro"
        elif full:
            name = "Drop" if names[-1] in ("Buildup", "Break") else "Groove"
        else:
            name = "Buildup" if after and b - a <= 16 and names[-1] in ("Break", "Intro", "Groove") else "Break"
        names.append(name)
    out = [(float(bars[a]), float(bars[b]), n) for (a, b), n in zip(parts, names)]
    out[0] = (0.0, *out[0][1:])
    out[-1] = (out[-1][0], float(duration), out[-1][2])
    return out


# ---------- Waveforms ----------

def cache_path(key):
    return CACHE / (hashlib.sha1(repr((2, key)).encode()).hexdigest() + ".npz")


def save_wave(key, wave):
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache_path(key), amp=wave.amp, rgb=wave.rgb, source=wave.source, scale=2,
                            onset=wave.onset if wave.onset is not None else np.zeros(0, np.float16),
                            bass=wave.bass if wave.bass is not None else np.zeros(0, np.uint8))
    except OSError:
        pass


def save_segments(key, segments):
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache_path(("segmente", key)), codes=segments.codes, names=np.array(segments.names))
    except OSError:
        pass


def load_segments(key, duration):
    segments = Segments(duration)
    try:
        with np.load(cache_path(("segmente", key))) as z:
            if len(z["codes"]) == len(segments.codes):
                segments.codes, segments.names = z["codes"], [str(n) for n in z["names"]]
    except Exception:
        pass
    return segments


def save_live(d):
    if d.segments is not None and d.wave_key and d.segments.version:
        save_segments(d.wave_key, d.segments)
    if d.wave is not None and d.wave.source == "live" and d.wave_key and d.wave.version:
        save_wave(d.wave_key, d.wave)


def load_cached(key):
    try:
        with np.load(cache_path(key)) as z:
            w = Wave(0, str(z["source"]))
            if w.source == "file":
                if "bass" not in z:                     # older version: recompute
                    return None
                w.bass = z["bass"]
            w.amp, w.rgb = z["amp"], z["rgb"]
            if w.source == "live" and "scale" not in z:     # older version: -30 to 0 dB
                old = w.amp.astype(np.float32)
                w.amp = np.where(old > 0, (old / 255 * 30 + 18) / 60 * 255, 0).astype(np.uint8)
            w.onset = z["onset"].astype(np.float32) if len(z["onset"]) else None
            return w
    except Exception:
        return None


def simple(s):
    s = re.sub("['’‘ʼ`´′]", "", s or "")               # Don't = Don’t = Dont
    s = unicodedata.normalize("NFKD", s)
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in s if not unicodedata.combining(c)).lower()).strip()


class Tsaf:
    """Reads djay's TSAF database format.

    Ported from S8-DJAY-BRIDGE (MIT), https://github.com/gootecks/S8-DJAY-BRIDGE
    """

    NUMBERS = {0x10: "<H", 0x11: "<i", 0x12: "<q", 0x13: "<f", 0x14: "<d", 0x18: "<I", 0x30: "<d"}
    STARTS = {0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x02, 0x10, 0x11, 0x12, 0x13, 0x14, 0x18, 0x19, 0x1A,
              0x1B, 0x21, 0x2B, 0x30}

    def __init__(self, blob):
        if not blob.startswith(b"TSAF"):
            raise ValueError("not TSAF")
        self.b, self.pos, self.strings = blob, 20, []

    def text(self):
        end = self.b.index(0, self.pos)
        value = self.b[self.pos:end].decode("utf-8", "replace")
        self.pos = end + 1
        self.strings.append(value)
        return value

    def byte(self):
        self.pos += 1
        return self.b[self.pos - 1]

    def number(self, code):
        size = struct.calcsize(code)
        self.pos = -(-self.pos // size) * size
        (value,) = struct.unpack_from(code, self.b, self.pos)
        self.pos += size
        return value

    def value(self, depth=0):
        if depth > 60:
            raise ValueError("nested too deeply")
        tag = self.byte()
        if tag == 0x2B:
            return self.object(depth)
        if tag == 0x08:
            return self.text()
        if tag == 0x21:
            if self.b[self.pos] == 0x08:
                self.pos += 1
            value = self.text()
            if self.b[self.pos] == 0:
                self.pos += 1
            return value
        if tag == 0x05:
            return self.strings[self.byte()]
        if tag in (0x0F, 0x02):
            return self.byte()
        if tag in self.NUMBERS:
            return self.number(self.NUMBERS[tag])
        if tag in (0x0D, 0x0E):
            return tag == 0x0D
        if tag in (0x2D, 0x2E, 0x00):
            return None
        if tag in (0x0A, 0x0B, 0x0C, 0x1A, 0x1B):
            return [self.value(depth + 1) for _ in range(self.number("<I"))]
        if tag == 0x15:
            size = self.number("<I")
            value = self.b[self.pos:self.pos + size]
            self.pos += size
            padded = -(-self.pos // 4) * 4
            if not any(self.b[self.pos:padded]):
                self.pos = padded
            return value
        if tag == 0x19:
            self.pos += 2
            return struct.unpack_from("<H", self.b, self.pos - 2)[0]
        raise ValueError(f"unknown tag {tag:#x}")

    def object(self, depth):
        b, fields = self.b, {}
        if b[self.pos] == 0x08:
            self.pos += 1
            self.text()
        elif b[self.pos] == 0x05:
            self.pos += 2
        while self.pos < len(b):
            if b[self.pos] == 0:
                self.pos += 1
                break
            if b[self.pos] == 0x05 and self.pos + 3 < len(b) and b[self.pos + 2] == 0x05:
                fields[self.strings[b[self.pos + 3]]] = self.strings[b[self.pos + 1]]
                self.pos += 4
                continue
            value = self.value(depth + 1)
            if self.pos >= len(b):
                break
            tag = b[self.pos]
            if tag == 0:
                if b[self.pos + 1:self.pos + 2] == b"\x08":
                    self.pos += 2
                    fields[self.text()] = value
                else:
                    self.pos += 1
                    break
            elif tag == 0x08:
                self.pos += 1
                fields[self.text()] = value
            elif tag == 0x05:
                self.pos += 2
                fields[self.strings[b[self.pos - 1]]] = value
            elif tag not in (0x2D, 0x2E) and tag not in self.STARTS:
                raise ValueError("field name expected")
        return fields


CUE_COLORS = {1: "#CC0000", 2: "#CC8800", 3: "#0000CC", 4: "#CCCC00",
              5: "#00CC00", 6: "#CC00CC", 7: "#00CCCC", 8: "#8800CC"}       # djay's defaults


def visible(color):
    """Lightens very dark colors (such as djay's blue) a little against the black background."""
    dark = color[0] * 0.3 + color[1] * 0.59 + color[2] * 0.11 < 50
    return tuple(c + (255 - c) * 35 // 100 if dark else c for c in color)


def parse_cues(blob):
    """Cue points (time, end, number, name, color) from a record."""
    record = Tsaf(blob).value()
    cues = []
    for c in record.get("cuePoints") or []:
        t = c.get("time") if isinstance(c, dict) else None
        if not isinstance(t, (int, float)) or not math.isfinite(t) or t < 0:
            continue
        number = c.get("number") or 1                   # empty means 1
        m = re.fullmatch(r"#?([0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?", str(c.get("color") or ""))
        end = c.get("endTime")
        cues.append((t, end if isinstance(end, (int, float)) and end > t else None, number, c.get("comment") or "",
                     visible(bytes.fromhex(m.group(1))) if m else None))
    return sorted(cues, key=lambda c: (c[0], c[2]))


class DjayLibrary:
    """Reads where a track comes from and its cue points from djay's library. Read-only."""

    PATH = Path.home() / "Music/djay/djay Media Library.djayMediaLibrary/MediaLibrary.db"

    def __init__(self, path=None):
        self.path = Path(path or self.PATH).expanduser()
        self.tracks, self.stamp = [], None
        self.cue_blobs, self.cue_index = {}, []

    def refresh(self):
        """Reads again if the library has changed. False = nothing new."""
        stamp = self.get_stamp()
        if stamp == self.stamp or stamp[0] is None:
            return False
        with self.open() as db:
            rows = db.execute("SELECT data FROM database2 WHERE collection IN "
                              "('localMediaItemLocations', 'globalMediaItemLocations')").fetchall()
        self.tracks = [t for (blob,) in rows if blob and (t := self.parse(bytes(blob)))]
        self.stamp = stamp
        return True

    @contextlib.contextmanager
    def open(self):
        """Direct and read-only, which also works while djay is running. Falls back to a copy."""
        db = None
        try:
            db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=2)
            db.execute("SELECT 1 FROM database2 LIMIT 1").fetchone()
        except sqlite3.Error:
            if db is not None:
                db.close()
            with tempfile.TemporaryDirectory() as tmp:
                for end in ("", "-wal"):
                    if Path(str(self.path) + end).exists():
                        shutil.copyfile(str(self.path) + end, os.path.join(tmp, "m.db" + end))
                db = sqlite3.connect(os.path.join(tmp, "m.db"))
                try:
                    yield db
                finally:
                    db.close()
            return
        try:
            yield db
        finally:
            db.close()

    def get_stamp(self):
        return tuple((f.stat().st_mtime_ns, f.stat().st_size) if f.exists() else None
                     for f in (self.path, Path(str(self.path) + "-wal")))

    def read_cues(self):
        """Loads all tracks with cue points. Unchanged records are not parsed again."""
        with self.open() as db:
            rows = db.execute("SELECT key, data FROM database2 WHERE collection = 'mediaItemUserData' "
                              "AND instr(data, ?)", (b"ADCCuePoint",)).fetchall()
            blobs = {}
            for key, blob in rows:
                blob, old = bytes(blob), self.cue_blobs.get(key)
                if old and old[0] == blob:
                    blobs[key] = old
                    continue
                try:
                    cues, ids = parse_cues(blob), self.identities(blob)
                except (ValueError, IndexError, struct.error, AttributeError, TypeError):
                    continue
                for (other,) in db.execute(
                        "SELECT data FROM database2 WHERE key = ? AND collection IN ('mediaItems', "
                        "'mediaItemAnalyzedData', 'localMediaItemLocations', 'globalMediaItemLocations')", (key,)):
                    try:
                        ids |= self.identities(bytes(other))
                    except (ValueError, IndexError, struct.error, AttributeError, TypeError):
                        pass
                if cues and ids:
                    blobs[key] = (blob, ids, cues)
        self.cue_blobs = blobs
        self.cue_index = [(*i, cues) for _, ids, cues in blobs.values() for i in ids]

    @staticmethod
    def identities(blob):
        """Title, artist (simplified) and duration under which djay knows the track."""
        record = Tsaf(blob).value()
        return {(simple(i.get("title")), simple(i.get("artist")), i.get("duration") or 0)
                for i in [record.get("titleID"), *(record.get("titleIDs") or [])]
                if isinstance(i, dict) and i.get("title")}

    def cues(self, title, artist, duration):
        """Cue points of the track from memory, without any delay."""
        title, artist = simple(title), simple(artist)
        best = (0, 0, [])
        for t, a, length, cues in self.cue_index:
            if length and abs(length - duration) > 1.5:
                continue
            exact = bool(length) and abs(length - duration) < 0.05
            similar = t == title or bool(t and title and (t in title or title in t))    # "X" and "X (Original Mix)"
            same_artist = a == artist or bool(a and artist and (a in artist or artist in a))
            if not length and not (t == title and same_artist):
                continue
            score = 4 * (t == title) + 2 * same_artist + exact
            if (t == title or (similar and same_artist) or (same_artist and exact)) \
                    and (score, len(cues)) > best[:2]:
                best = (score, len(cues), cues)
        return best[2]

    def why_no_cues(self, title, artist, duration):
        """Terminal hint: are there similar tracks with cue points that do not quite match?"""
        t = simple(title)
        near = [f"'{a}', {length:.1f} s, {len(cues)} cues" for x, a, length, cues in self.cue_index
                if t and x and (x == t or x in t or t in x) and len(x) > 3]
        if not near:
            return " (djay has none stored for this title)"
        return f" (looked for: '{simple(artist)}', {duration:.1f} s; similar: " + "; ".join(near[:3]) + ")"

    @staticmethod
    def parse(blob):
        """Title, artist, duration and source URIs from a record (the value precedes the field name)."""
        def before(name):
            m = re.search(rb"\x08([^\0]+)\0\x08" + name + rb"\0", blob)
            return m.group(1).decode("utf-8", "replace") if m else ""

        uris = [u.decode("utf-8", "replace")
                for u in re.findall(rb"[\x08\x21]([A-Za-z][A-Za-z0-9+.-]+:[^\0]+)\0(?!\x08(?:title|artist)\0)", blob)]
        m = re.search(rb"\x13\0{0,3}(.{4})\x08duration\0", blob, re.S)
        duration = struct.unpack("<f", m.group(1))[0] if m else None
        return (before(b"title"), before(b"artist"), duration, uris) if uris else None

    def sources(self, title, artist, duration):
        """Source URIs of the track, best match first."""
        try:
            for attempt in range(3):                    # newly loaded tracks may show up a little later
                changed = self.refresh()
                hits = []
                for t, a, length, uris in self.tracks:
                    if length and abs(length - duration) > 1.5:
                        continue
                    same_title = simple(t) == simple(title)
                    # Titles with characters that do not survive OSC: exact duration and artist
                    odd = length and abs(length - duration) < 0.05 and simple(a) == simple(artist)
                    if same_title or odd:
                        hits.append((not same_title, simple(a) != simple(artist), uris))
                if hits or (not changed and attempt):
                    hits.sort(key=lambda h: h[:2])
                    return [u for h in hits for u in h[2]]
                time.sleep(1)
        except (OSError, sqlite3.Error) as e:
            print(f"  Cannot read djay's library: {e}")
        return []


class FileFinder:
    """Finds the audio file: djay's library first, then --music and Spotlight."""

    AUDIO = {".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff", ".flac", ".alac"}

    def __init__(self, folder=None, library=None):
        self.folder, self.index = folder, None
        self.library = library or DjayLibrary()
        self.note = ""                                  # why there is no file

    def find(self, title, artist, duration):
        found, self.note = [], "no file found"
        for uri in self.library.sources(title, artist, duration):
            scheme = uri.split(":", 1)[0].lower()
            if scheme != "file":
                self.note = f"streaming or app library: {scheme}"
                continue
            path = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
            if os.path.isfile(path):
                found.append(path)
            else:
                self.note = f"file missing: {path}"
        if found:                                       # path straight from djay
            self.note = "file unreadable or different length: " + found[0]
            return found[:5]
        if self.folder:
            if self.index is None:
                self.index = [(simple(p.stem), str(p)) for p in Path(self.folder).expanduser().rglob("*")
                              if p.suffix.lower() in self.AUDIO]
            t = simple(title)
            if t:
                found += [p for stem, p in self.index if t in stem]
        if shutil.which("mdfind"):
            q = re.sub(r'(["\\*])', r"\\\1", title)
            for test in (f'kMDItemTitle == "{q}"cd', f'kMDItemDisplayName == "*{q}*"cd'):
                r = subprocess.run(["mdfind", "-0", f'kMDItemContentTypeTree == "public.audio" && {test}'],
                                   capture_output=True, timeout=15)
                found += [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]
        a = simple(artist)
        found = list(dict.fromkeys(found))
        found.sort(key=lambda p: not (a and a in simple(p)))    # matching artist first
        return found[:5]


def decode_audio(path):
    """Mono, 16 bit, 12 kHz. Uses afconvert (part of macOS), otherwise ffmpeg."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "a.wav")
        if shutil.which("afconvert"):
            cmd = ["afconvert", "-f", "WAVE", "-d", "LEI16@12000", "-c", "1", path, out]
        else:
            cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "12000", out]
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
        with wave_module.open(out) as w:
            return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def analyse(samples):
    hop, size = 12000 // RATE, 256
    n = len(samples) // hop
    amp = np.abs(samples[:n * hop].reshape(n, hop)).max(1)
    padded = np.pad(samples, (size // 2, size))
    window = np.hanning(size).astype(np.float32)
    freqs = np.fft.rfftfreq(size, 1 / 12000)
    masks = [freqs < 180, (freqs >= 180) & (freqs < 2000), freqs >= 2000]
    bands = np.empty((n, 3), np.float32)
    for start in range(0, n, 4096):
        idx = np.arange(start, min(n, start + 4096))[:, None] * hop + np.arange(size)
        power = np.abs(np.fft.rfft(padded[idx] * window, axis=1)) ** 2
        for b, mask in enumerate(masks):
            bands[start:start + 4096, b] = np.sqrt(power[:, mask].sum(1))
    attack = np.hypot(bands[:, 0], bands[:, 1])         # kick with its attack, without hi-hats
    bands /= np.maximum(np.percentile(bands, 98, axis=0), 1e-6)
    onset = np.maximum(np.diff(attack / max(np.percentile(attack, 98), 1e-6), prepend=0), 0)
    low = (np.clip(bands, 0, 1) * 255).astype(np.uint8)
    bands = np.clip(bands, 0, 1) ** 1.5
    weight = bands / np.maximum(bands.sum(1, keepdims=True), 1e-6)
    colors = np.array([(255, 70, 60), (70, 220, 120), (90, 170, 255)], np.float32)  # bass, mids, highs
    w = Wave(n, "file")
    w.amp = (np.clip(amp / max(np.percentile(amp, 99.5), 1e-3), 0, 1) * 255).astype(np.uint8)
    # No matrix product (@): it triggers spurious warnings on newer Macs
    mix = sum(weight[:, i:i + 1] * colors[i] for i in range(3))
    w.rgb = np.clip(mix * 1.15, 0, 255).astype(np.uint8)
    w.bass = low
    w.onset = onset.astype(np.float16).astype(np.float32)
    return w


def find_shift(onset, grid, t):
    """Offset (s) between the attacks in the file and djay's grid, None if unclear."""
    middle = round(grid.beat_at(t))
    beats = np.array([grid.time_of(n) for n in range(middle - 32, middle + 33)]) * RATE
    reach = int(grid.beat * RATE / 2)
    beats = beats[(beats > reach + 2) & (beats < len(onset) - reach - 2)]
    if len(beats) < 16:
        return None
    lags = np.arange(-reach, reach + 1)
    score = np.array([np.interp(beats + lag, np.arange(len(onset)), onset).mean() for lag in lags])
    i = int(score.argmax())
    if not 0 < i < len(lags) - 1 or score[i] < 0.02 or score[i] < 4 * np.median(score):
        return None                                     # no clear beat
    a, b, c = score[i - 1:i + 2]                        # estimate the maximum between columns
    curve = a - 2 * b + c
    shift = (lags[i] + (0.5 * (a - c) / curve if curve else 0)) / RATE
    return shift if abs(shift) <= 0.06 else None


class WaveLoader(threading.Thread):
    def __init__(self, state, finder, align=True, offset=0.0):
        super().__init__(daemon=True)
        self.align, self.offset = align, offset
        self.state, self.finder, self.jobs = state, finder, queue.Queue()

    def check(self):
        """Starts loading once title and duration of a deck are known."""
        now = time.monotonic()
        with self.state.lock:
            for d in self.state.decks.values():
                title, duration = d.meta.get("title"), d.meta.get("duration")
                if not d.active or now - d.meta_at < 0.5:
                    continue
                if not duration:                        # program was not running when the track was loaded
                    if d.wave is None:
                        d.wave = Wave(RATE * 60 * 20, "live")
                    continue
                key = (title, d.meta.get("artist"), round(duration)) if title else None
                if d.wave is not None and key == d.wave_key:
                    continue
                d.wave_key = key
                d.wave = Wave(int(duration * RATE) + RATE, "live")
                d.segments = load_segments(key, duration) if key else Segments(duration)
                if key:
                    self.jobs.put((d, key, duration))

    def align_waves(self):
        """Shifts file waveforms onto djay's grid (median of up to 5 measurements)."""
        now = time.monotonic()
        with self.state.lock:
            for d in self.state.decks.values():
                if d.wave is None or d.wave.source != "file":
                    d.shift = 0.0
                    continue
                d.shift = self.offset + (float(np.median(d.shifts)) if d.shifts else 0.0)
                if (self.align and d.wave.onset is not None and len(d.shifts) < 5 and d.speed
                        and len(d.grid.samples) >= 60 and now - d.aligned_at > 2):
                    d.aligned_at = now
                    found = find_shift(d.wave.onset, d.grid, d.time)
                    if found is not None:
                        d.shifts.append(found)
                        if len(d.shifts) == 5:
                            print(f"  Deck {d.number}: waveform aligned by {np.median(d.shifts) * 1000:+.0f} ms")

    def run(self):
        while True:
            d, key, duration = self.jobs.get()
            cached = load_cached(key)
            if cached is not None:
                self.assign(d, key, cached)
            if cached is None or cached.source != "file":
                try:
                    wave = self.from_file(key, duration)
                except Exception as e:
                    print(f"  Deck {d.number}: file search failed ({type(e).__name__})")
                    wave = None
                if wave is not None:
                    save_wave(key, wave)
                    self.assign(d, key, wave)
            with self.state.lock:
                if d.wave_key != key:                   # a different track by now
                    continue
                source = d.wave.source if d.wave is not None else "live"
            print(f"  Deck {d.number}: {key[0]} - waveform "
                  + ("from the audio file" if source == "file" else f"builds up live ({self.finder.note})"))

    def assign(self, d, key, wave):
        with self.state.lock:
            if d.wave_key == key:
                d.wave = wave

    def from_file(self, key, duration):
        for path in self.finder.find(key[0], key[1], duration):
            try:
                samples = decode_audio(path)
            except (subprocess.SubprocessError, OSError, wave_module.Error, EOFError):
                continue
            if abs(len(samples) / 12000 - duration) <= 2:   # rule out other versions
                return analyse(samples)
        return None


class CueWatcher(threading.Thread):
    """Keeps all cue points in memory so that they are there as soon as a track loads."""

    def __init__(self, state, library):
        super().__init__(daemon=True)
        self.state, self.library = state, library

    def run(self):
        stamp, next_read, warned, version = None, 0.0, "", 0
        while not self.state.stop.wait(0.1):
            begin = time.monotonic()
            if begin >= next_read:
                next_read = begin + 1
                try:
                    now = self.library.get_stamp()
                    if now[0] is None:
                        raise OSError(f"{self.library.path} is missing")
                    if now != stamp:
                        self.library.read_cues()
                        stamp, version = now, version + 1
                        if version == 1:
                            print(f"  djay library: {len(self.library.cue_blobs)} track(s) with cue points")
                        next_read = time.monotonic() + max(1, 10 * (time.monotonic() - begin))
                except (OSError, sqlite3.Error) as e:
                    if str(e) != warned:
                        warned = str(e)
                        print(f"  Cannot read cue points: {e}")
                    next_read = time.monotonic() + 5
            self.update(version)
            self.sections()

    def sections(self):
        """Remembers sections jumped to and estimates upcoming ones from the audio file."""
        jobs, now = [], time.monotonic()
        with self.state.lock:
            for d in self.state.decks.values():
                if d.segments is None:
                    d.jumped = None
                    continue
                if d.jumped and now - d.jumped[0] > 0.25:
                    t, name = d.jumped[1], d.play.get("segment/type")
                    d.jumped = None
                    if name and now - d.meta_at > 1.5:
                        on_bar = True
                        if d.grid.ref:
                            off = (d.grid.beat_at(t) + 2) % 4 - 2
                            on_bar = abs(off * d.grid.beat) < 0.06
                        d.segments.point(t, name, d.play.get("segment/upcomingType"), on_bar)
                if d.wave is not None and d.wave.bass is not None and d.grid.ref and d.meta.get("duration"):
                    start = d.grid.time_of(0) % (4 * d.grid.beat)
                    stamp, old = (d.wave, d.grid.beat, start, d.shift), d.estimated
                    # Estimate again only after a real change, not on every twitch of the grid
                    changed = (old is None or old[0] is not d.wave or abs(d.grid.beat / old[1] - 1) > 0.001
                               or 0.04 < abs(start - old[2]) < 4 * d.grid.beat - 0.04 or abs(d.shift - old[3]) > 0.02)
                    if changed and (old is None or now - d.estimated_at > 3):
                        d.estimated, d.estimated_at = stamp, now
                        grid = Grid()
                        grid.beat, grid.ref = d.grid.beat, d.grid.ref
                        jobs.append((d, d.segments, d.wave, grid, d.meta["duration"], d.shift))
        for d, segments, wave, grid, duration, shift in jobs:
            estimate = estimate_sections(wave, grid, duration, shift)
            with self.state.lock:
                segments.estimate = estimate

    def update(self, version):
        with self.state.lock:
            for d in self.state.decks.values():
                title, artist, duration = d.meta.get("title"), d.meta.get("artist"), d.meta.get("duration")
                key = (title, artist, duration, version)
                if not title or not duration or not version or key == d.cue_key:
                    continue
                first = d.cue_key is None or d.cue_key[:3] != key[:3]
                d.cue_key, cues = key, self.library.cues(title, artist, duration)
                if first or cues != d.cues:
                    d.cue_note = True
                d.cues = cues
            for d in self.state.decks.values():         # report only once all details are there
                if d.cue_note and d.cue_key and time.monotonic() - d.meta_at > 0.5:
                    d.cue_note = False
                    title, artist, duration, _ = d.cue_key
                    print(f"  Deck {d.number}: {len(d.cues)} cue point(s) for {title}"
                          + ("" if d.cues else self.library.why_no_cues(title, artist, duration)))
                    for start, _, number, name, stored in d.cues:
                        color = "#%02X%02X%02X" % cue_color(d, start, number, name, stored)
                        print(f"      {number}: {clock(start)}  {color} "
                              f"({'stored' if stored else 'by section or number'})  {name}")


# ---------- Drawing ----------

BG = (12, 15, 19)
MAJOR = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


# djay's default colors (Settings > Appearance > Sections), measured in the picture in its manual
SEGMENT_COLORS = {
    "intro": (1, 122, 251), "outro": (1, 122, 251), "verse": (0, 152, 114), "prechorus": (193, 100, 1),
    "chorus": (209, 71, 109), "postchorus": (180, 87, 171), "bridge": (149, 105, 187),
    "break": (113, 130, 148), "instrumental": (24, 160, 190), "groove": (0, 167, 166),
    "breakdown": (138, 128, 95), "buildup": (226, 125, 14), "drop": (106, 77, 254), "trim": (125, 128, 134)}


def section_of(text):
    """Section type at the start of a name: "Buildup + 11" -> buildup, otherwise None."""
    word = re.sub(r"[^a-z]", "", (text or "").lower())
    return max((n for n in SEGMENT_COLORS if word.startswith(n)), key=len, default=None)


def segment_color(name):
    return SEGMENT_COLORS.get(section_of(name), (125, 128, 134))


def cue_color(d, start, number, name, stored):
    """Like djay 6: stored color, else the section's color, finally the old default per number."""
    if stored:
        return stored
    if section_of(name):
        return segment_color(name)
    here = d.segments.runs(start + 0.1, start + 0.1) if d.segments is not None else []
    if here:
        return segment_color(here[0][2])
    return visible(bytes.fromhex(CUE_COLORS.get(number, "#CCCCCC")[1:]))


def pale(color):
    return tuple(c * 45 // 100 for c in color)


def ink(color):
    """Readable text color on a colored background."""
    return (12, 15, 19) if color[0] * 0.3 + color[1] * 0.59 + color[2] * 0.11 > 120 else (255, 255, 255)


# Colors of the classic Camelot wheel, 1 to 12
CAMELOT_COLORS = {
    "A": ("56F1DA", "7DF2AA", "AEF589", "E8DAA1", "FEBFA7", "FDAFB7", "FDAACC", "F2ABE4", "DDB4FD", "BECDFD",
          "8EE4F9", "55F0F0"),
    "B": ("01EDCA", "3CEE81", "86F24F", "DFCA73", "FFA07C", "FF8894", "FF81B4", "EE82D9", "CE8FFF", "9FB6FF",
          "56D9F9", "00EBEB")}


def key_name(k):
    """0 = C major, 1 = A minor, 2 = D flat major, ... as (key, Camelot, color) or None."""
    if not isinstance(k, (int, float)) or not 0 <= k < 24:
        return None
    root, minor = divmod(int(k), 2)
    number, letter = (root * 7 + 7) % 12 + 1, "A" if minor else "B"
    name = MAJOR[(root - 3) % 12] + "m" if minor else MAJOR[root]
    return name, f"{number}{letter}", tuple(bytes.fromhex(CAMELOT_COLORS[letter][number - 1]))


def clock(s):
    s = max(0, s)
    return f"{int(s // 60)}:{int(s % 60):02d}.{int(s * 10 % 10)}"


class Fonts:
    FILES = {False: [("/System/Library/Fonts/HelveticaNeue.ttc", 0), ("/System/Library/Fonts/Helvetica.ttc", 0),
                     ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0)],
             True: [("/System/Library/Fonts/HelveticaNeue.ttc", 1), ("/System/Library/Fonts/Helvetica.ttc", 1),
                    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0)]}

    def __init__(self):
        self.cache = {}

    def __call__(self, size, bold=False):
        if (size, bold) not in self.cache:
            for path, index in self.FILES[bold]:
                try:
                    f = ImageFont.truetype(path, size, index=index)
                    break
                except OSError:
                    continue
            else:
                f = ImageFont.load_default(size)
            self.cache[size, bold] = f
        return self.cache[size, bold]


def steady(plan, t, grid):
    """Steadies the sections for display.

    Boundaries snap to the downbeat. The current section counts as confirmed up to its end
    instead of growing in small steps along with the playhead.
    """
    def snap(x):
        if not grid.ref or x <= 0:
            return x
        bar = grid.time_of(4 * round(grid.beat_at(x) / 4))
        return bar if abs(bar - x) < 0.12 else x

    out = []
    for a, b, name, sure in plan:
        growing = t is not None and sure and a < t and abs(b - t) < 0.3     # the end is moving along right now
        out.append([snap(a), t if growing else snap(b), name, sure, growing])
    i = 0
    while i < len(out):
        if out[i][4] and i + 1 < len(out) and not out[i + 1][3] and out[i + 1][0] - out[i][1] < 0.4:
            if out[i + 1][2] == out[i][2]:
                out[i][1] = out.pop(i + 1)[1]
            else:
                out[i][1] = out[i + 1][0] = max(out[i][1], out[i + 1][0])
        i += 1
    return [tuple(x[:4]) for x in out]


class View:
    ZOOMS = [4, 8, 16, 32]                  # visible seconds

    def __init__(self, w, h, size=0.6):
        self.w, self.h, self.font, self.size = w, h, Fonts(), size
        self.zoom = 8                       # the same for all decks so that their grids can be compared
        self.canvas = Image.new("RGB", (w, h), BG)
        self.overview, self.phase = {}, {}
        self.layout = []

    def tap(self, x, y):
        if any(a <= y < b for a, b in self.layout):
            self.zoom = self.ZOOMS[(self.ZOOMS.index(self.zoom) + 1) % len(self.ZOOMS)]

    def draw(self, state):
        """Redraws everything and returns (picture, areas).

        Decks are mirrored in pairs so that their waveforms sit next to each other.
        """
        with state.lock:
            at = time.monotonic()                       # one common point in time for all decks
            alive = at - state.heard < 3
            four = state.decks[3].active or state.decks[4].active
            pairs = ((1, 2), (3, 4)) if four else ((1, 2),)
            height = self.h // len(pairs)
            head, over, meter = (50, 52, 14) if four else (84, 122, 26)
            wave_h = (height - 2 * (head + over) - meter) // 2
            self.layout, boxes = [], []

            def put(img, y):
                self.canvas.paste(img, (0, y))
                boxes.append((0, y, self.w, y + img.height))

            for d in state.decks.values():
                if d.active:
                    d.grid.guess(d.time, d.play.get("bar"), d.play.get("barPhase"), d.song_bpm)
                d.plan = steady(d.segments.plan(d.now(at), d.play.get("segment/upcomingType")),
                                d.now(at), d.grid) if d.segments is not None else []
            for i, (a, b) in enumerate(pairs):
                a, b, y = state.decks[a], state.decks[b], i * height
                put(self.header(a, head, alive, at), y)
                put(self.overview_strip(a, over, at), y + head)
                y += head + over
                self.layout += [(y, y + wave_h), (y + wave_h + meter, y + 2 * wave_h + meter)]
                put(self.scroll(a, wave_h, at), y)
                put(self.phase_meter(a, b, meter, at), y + wave_h)
                y += wave_h + meter
                put(self.scroll(b, wave_h, at, flip=True), y)
                put(self.overview_strip(b, over, at), y + wave_h)
                put(self.header(b, head, alive, at), y + wave_h + over)
        return self.canvas, boxes

    def phase_meter(self, a, b, h, at):
        """Beat offset between two decks: center = aligned, far end = half a beat."""
        img = Image.new("RGB", (self.w, h), (26, 31, 38))
        g, c = ImageDraw.Draw(img), self.w // 2
        if a.active and b.active and a.speed and b.speed and a.grid.ref and b.grid.ref:   # only while both are playing
            diff = (b.grid.beat_at(b.now(at)) - a.grid.beat_at(a.now(at)) + 0.5) % 1 - 0.5
            last = self.phase.get(a.number)
            if last is not None and abs(diff - last) < 0.1:     # smooth small fluctuations
                diff = last + 0.2 * (diff - last)
            self.phase[a.number] = diff
            bpm = a.play.get("bpm") or a.meta.get("bpm") or 60 / a.grid.beat
            ms = diff * 60000 / bpm
            color = (80, 220, 130) if abs(ms) < 10 else (255, 196, 70) if abs(ms) < 30 else (255, 96, 80)
            x = c + int(diff * 600)
            g.rectangle([min(c, x), 3, max(c, x), h - 4], fill=color)
            for k in (-300, -150, 150, 300):
                g.line([(c + k, h // 3), (c + k, h - h // 3)], fill=(90, 100, 112))
            f = self.font(max(12, h - 8), True)
            g.text((c + 330, h // 2), f"{ms:+.0f} ms", font=f, fill=color, anchor="lm")
        g.line([(c, 0), (c, h)], fill=(255, 255, 255), width=3)
        return img

    def fit(self, text, font, width):
        if font.getlength(text) <= width:
            return text
        while text and font.getlength(text + "...") > width:
            text = text[:-1]
        return text + "..."

    def header(self, d, h, alive, at):
        img = Image.new("RGB", (self.w, h), (22, 27, 34))
        g, color = ImageDraw.Draw(img), DECK_COLORS[d.number]
        big, small, heading = (34, 22, 27) if h > 80 else (22, 15, 18)
        g.rectangle([0, 0, h * 3 // 4, h], fill=color if d.active else (50, 58, 68))
        g.text((h * 3 // 8, h // 2), str(d.number), font=self.font(big + 14, True), fill=(12, 15, 19), anchor="mm")
        x = h * 3 // 4 + 18
        if not alive or not d.active:
            text = "No track loaded" if alive else "No OSC signal from djay"
            g.text((x, h // 2), text, font=self.font(big), fill=(120, 132, 146), anchor="lm")
            return img

        t, duration = d.now(at) or 0, d.meta.get("duration")
        bpm, base = d.play.get("bpm") or d.meta.get("bpm"), d.song_bpm
        y1, y2 = (h * 0.34, h * 0.75) if h > 80 else (h * 0.31, h * 0.79)
        right = self.w - 18
        g.text((right, y1), ("-" + clock(duration - t)) if duration else clock(t),
               font=self.font(big, True), fill=(255, 255, 255), anchor="rm")
        g.text((right, y2), clock(t), font=self.font(small), fill=(150, 162, 176), anchor="rm")
        bx = right - 190 * big // 40 - 30
        if bpm:
            g.text((bx, y1), f"{bpm:.2f}", font=self.font(big, True), fill=color, anchor="rm")
        info, key, ix = "", key_name(d.play.get("key", d.meta.get("key"))), bx
        if key:                                         # Camelot box on the far right
            f, pad = self.font(small, True), small // 3
            left = bx - f.getlength(key[1]) - 2 * pad
            g.rectangle([left, y2 - small * 0.62, bx, y2 + small * 0.62], fill=key[2])
            g.text((left + pad, y2), key[1], font=f, fill=(12, 15, 19), anchor="lm")
            info, ix = key[0], left - 10
        if bpm and base:
            info = f"{(bpm / base - 1) * 100:+.1f} %   {info}".rstrip()
        g.text((ix, y2), info, font=self.font(small), fill=(200, 210, 220), anchor="rm")

        if d.grid.ref:                                  # beat within the bar, downbeat in red
            current, size = math.floor(d.grid.beat_at(t) + 1e-6) % 4, h // 7
            for i in range(4):
                x0 = bx - 330 * big // 40 - (3 - i) * (size + 6)
                on = (255, 70, 60) if i == 0 else (235, 240, 245)
                g.rectangle([x0, h // 2 - size // 2, x0 + size, h // 2 + size // 2],
                            fill=on if i == current else (52, 60, 70))
        limit = bx - 460 * big // 40 - x
        title = d.meta.get("title") or "Unknown title (reload the track)"
        g.text((x, y1), self.fit(title, self.font(heading, True), limit), font=self.font(heading, True),
               fill=(255, 255, 255), anchor="lm")
        f, y = self.font(small), int(y2)
        segment, coming = d.play.get("segment/type"), d.play.get("segment/upcomingType")
        ahead = next(((a, n, sure) for a, _, n, sure in d.plan if a > t + 0.05 and (n != segment or n == coming)), None)
        x0 = x
        if segment:                                     # current section in color, then the next one with a countdown
            color, pad = segment_color(segment), small // 3
            width = f.getlength(segment) + 2 * pad
            g.rectangle([x0, y - small * 0.62, x0 + width, y + small * 0.62], fill=color)
            g.text((x0 + pad, y), segment, font=f, fill=ink(color), anchor="lm")
            x0 += width + 12
        if ahead or coming:
            name = ahead[1] if ahead else coming
            text = "> " + name
            if ahead and d.grid.ref:
                bars = max(1, math.ceil((ahead[0] - t) / (4 * d.grid.beat) - 0.05))
                text += f" in {'' if ahead[2] else '~'}{bars} {'bar' if bars == 1 else 'bars'}"
            g.text((x0, y), text, font=f, fill=visible(segment_color(name)) if ahead and ahead[2] else (235, 240, 245),
                   anchor="lm")
            x0 += f.getlength(text) + 18
        if x + limit - x0 > 60:
            g.text((x0, y), self.fit(d.meta.get("artist") or "", f, x + limit - x0), font=f,
                   fill=(150, 162, 176), anchor="lm")
        return img

    def bars(self, amp, rgb, h, size=None):
        """Columns (height 0..255, color) as a picture, mirrored around the center."""
        dist = np.abs(np.arange(h) - (h - 1) / 2)[:, None]
        mask = dist <= amp[None, :] * (h / 2 * (size or self.size) / 255)
        out = np.empty((h, len(amp), 3), np.uint8)
        out[:] = BG
        np.copyto(out, rgb[None], where=mask[..., None])
        return out

    def scroll(self, d, h, at, flip=False):
        # Scale in real seconds: at the same tempo, the beats of both decks are equally far apart.
        t, span = d.now(at), self.zoom * d.rate
        if not d.active or t is None:
            return Image.new("RGB", (self.w, h), BG)
        t0, per_px = t - span / 2, span / self.w
        amp, rgb = np.zeros(self.w, np.uint8), np.zeros((self.w, 3), np.uint8)
        wave = d.wave
        if wave is not None:
            k = max(1, round(per_px * RATE))        # pool columns, anchored to the track
            col = np.floor((t0 + d.shift + np.arange(self.w) * per_px) * RATE / k).astype(int)
            first, last = max(0, col[0]), min(len(wave.amp) // k - 1, col[-1])
            if last >= first:
                a = wave.amp[first * k:(last + 1) * k].reshape(-1, k)
                peak = a.argmax(1)
                c = wave.rgb[np.arange(first, last + 1) * k + peak]
                ok = (col >= first) & (col <= last)
                amp[ok], rgb[ok] = wave.heights(a.max(1))[col[ok] - first], c[col[ok] - first]
        out = self.bars(amp, rgb, h)

        def px(sec):
            return int(round((sec - t0) / per_px))

        band = 20 if h > 120 else 13                    # section band on the inner side
        a, b = d.play.get("loop/inTime"), d.play.get("loop/outTime")
        if d.play.get("loop/active") and a is not None and b is not None and b > a:
            l, r = max(0, px(a)), min(self.w, px(b))
            if r > l:
                out[:, l:r] = out[:, l:r] // 4 * 3 + np.array((10, 60, 20), np.uint8)
        labels = []
        if d.grid.ref:
            grid = d.grid
            for n in range(math.ceil(grid.beat_at(t0)), math.floor(grid.beat_at(t0 + span)) + 1):
                x = px(grid.time_of(n))
                if not 0 <= x < self.w or grid.time_of(n) < -0.02:
                    continue
                if n % 4 == 0:                          # downbeat: bright line, red markers
                    out[:, max(0, x - 1):x + 1] = out[:, max(0, x - 1):x + 1] // 4 + 165
                    size = h // 14
                    for y in range(size):
                        l, r = max(0, x - (size - y) // 2 - 1), x + (size - y) // 2 + 1
                        upper, lower = (y + band, h - 1 - y) if flip else (y, h - 1 - y - band)
                        out[upper, l:r] = out[lower, l:r] = (255, 60, 50)
                    if n >= 0 and d.play.get("bar") is not None and (self.zoom <= 8 or n // 4 % 4 == 0):
                        labels.append((x, n // 4 + 1))
                elif self.zoom <= 8:
                    out[:, x] = out[:, x] // 2 + 55
                elif self.zoom <= 16:
                    out[:h // 12, x] = out[h - h // 12:, x] = (130, 140, 152)
        img = Image.fromarray(out)
        g, f = ImageDraw.Draw(img), self.font(20 if h > 120 else 14, True)
        small, y0 = self.font(band - 4, True), 0 if flip else h - band
        for a, b, name, sure in d.plan:
            if b < t0 or a > t0 + span:
                continue
            l, r, color = max(0, px(a)), min(self.w, px(b)), segment_color(name)
            if r - l < 2:
                continue
            if not sure:
                color = pale(color)
            g.rectangle([l, y0, r - 2, y0 + band - 1], fill=color)
            if small.getlength(name) + 12 < r - l:
                g.text((l + 6, y0 + band // 2), name, font=small, fill=ink(color), anchor="lm")
        row = 26 if h > 120 else 17                     # cue flags below the bar numbers
        for start, stop, number, name, stored in d.cues:
            color = cue_color(d, start, number, name, stored)
            x = px(start)
            if stop and px(stop) > 0 and x < self.w:    # saved loop
                y = h - row - 3 if flip else row
                g.rectangle([max(0, x), y, min(self.w, px(stop)), y + 3], fill=color)
            if not -200 < x < self.w:
                continue
            label = f"{number}  {name[:16]}" if name else str(number)
            width = int(small.getlength(label)) + 12
            y = h - row - band if flip else row
            g.rectangle([x - 1, band if flip else 0, x + 1, h if flip else h - band - 1], fill=color)
            g.rectangle([x - 1, y, x + width, y + band], fill=color)
            g.text((x + 6, y + band // 2 + 1), label, font=small, fill=ink(color), anchor="lm")
        c = self.w // 2
        g.rectangle([c - 1, 0, c + 1, h], fill=(255, 255, 255))
        for x, number in labels:                        # bar numbers on the outer side
            y = h - 4 if flip else 3
            g.text((x + 9, y), str(number), font=f, fill=(255, 255, 255), stroke_width=2,
                   stroke_fill=BG, anchor="ls" if flip else "lt")
        return img

    def condense(self, wave, starts):
        """Height and color per pixel of the overview.

        Averages instead of peaks: with loudly mastered music, almost everything would hit the limit.
        """
        heights = wave.heights(wave.amp).astype(np.float32)
        known = np.maximum(np.add.reduceat((wave.amp > 0).astype(np.float32), starts), 1)
        mean = np.add.reduceat(heights, starts) / known
        top = np.percentile(mean[mean > 0], 99) if (mean > 0).any() else 1
        weight = np.maximum(np.add.reduceat(heights, starts), 1)[:, None]
        rgb = np.add.reduceat(wave.rgb * heights[:, None], starts, axis=0) / weight
        return np.clip(mean / top, 0, 1) ** 1.3 * 255, np.clip(rgb, 0, 255).astype(np.uint8)

    def overview_strip(self, d, h, at):
        duration, wave = d.meta.get("duration"), d.wave
        if not d.active or not duration or wave is None:
            return Image.new("RGB", (self.w, h), BG)
        band = 18 if h > 40 else 7                      # sections at the bottom, waveform above
        stamp = (id(wave), wave.version // 50, h, duration)
        if self.overview.get(d.number, (None,))[0] != stamp:
            edges = np.linspace(0, min(len(wave.amp), duration * RATE), self.w + 1).astype(int)
            starts = np.minimum(edges[:-1], len(wave.amp) - 1)
            amp, rgb = self.condense(wave, starts)
            strip = np.empty((h, self.w, 3), np.uint8)
            strip[:] = BG
            strip[:h - band] = self.bars(amp, rgb, h - band, 0.8)
            self.overview[d.number] = (stamp, strip)
        out = self.overview[d.number][1].copy()
        x = int(min(1, max(0, (d.now(at) or 0) / duration)) * (self.w - 1))
        out[:, :x] //= 3
        labels = []
        for a, b, name, sure in d.plan:
            l, r = max(0, int(a / duration * self.w)), max(int(b / duration * self.w) - 1, 0)
            color = segment_color(name) if sure else pale(segment_color(name))
            out[h - band:, l:r] = color
            labels.append((l, r, name, color))
        for start, _, number, name, stored in d.cues:   # cue points: line with a head
            color = cue_color(d, start, number, name, stored)
            i = int(start / duration * (self.w - 1))
            if 0 <= i < self.w:
                out[:h - band, i:i + 2] = color
                out[:h // 8, max(0, i - 4):i + 6] = color
        out[:, max(0, x - 1):x + 2] = (255, 255, 255)
        img = Image.fromarray(out)
        if band > 10:
            g, f = ImageDraw.Draw(img), self.font(13, True)
            for l, r, name, color in labels:
                if f.getlength(name) + 6 < r - l:
                    g.text((l + 4, h - band // 2 - 1), name, font=f, fill=ink(color), anchor="lm")
        return img


# ---------- Main program ----------

def run(screen, state, loader, view, fps, seconds=None):
    session, shown, down = None, None, set()
    end = time.monotonic() + seconds if seconds else None
    deadline = time.monotonic() + 15
    while not screen.stopping.is_set() and (end is None or time.monotonic() < end):
        begin = time.monotonic()
        loader.check()
        loader.align_waves()
        if not screen.connected.is_set():
            session = None
            if begin > deadline:
                raise OSError("The device is not responding. Restart it, or use --window for the browser.")
            time.sleep(0.05)
            continue
        deadline = begin + 15
        while not screen.touches.empty():
            index, x, y, pressed = screen.touches.get()
            if pressed and index not in down:
                view.tap(x, y)
            (down.add if pressed else down.discard)(index)

        img, boxes = view.draw(state)
        if session != screen.session:               # full picture needed after (re)connecting
            print("Screen connected.")
            session, shown = screen.session, img.copy()
            screen.show(img)
        else:
            for box in boxes:                       # send only what changed in each area
                new = img.crop(box)
                diff = ImageChops.difference(new, shown.crop(box)).getbbox()
                if diff:
                    screen.show(new.crop(diff), box[0] + diff[0], box[1] + diff[1])
                    shown.paste(new, box[:2])
        screen.flush()
        time.sleep(max(0, 1 / fps - (time.monotonic() - begin)))
    if screen.error:
        raise screen.error


def adopt_old_cache():
    """Keeps the waveforms and sections saved by earlier versions."""
    if OLD_CACHE.is_dir() and not CACHE.exists():
        try:
            OLD_CACHE.rename(CACHE)
        except OSError as e:
            print(f"Cannot take over the saved waveforms from {OLD_CACHE}: {e}")


def main():
    p = argparse.ArgumentParser(description="Denon DJ Display Integration for djay Pro 6: shows your decks on the screen of the device")
    p.add_argument("--port", type=int, default=10000, help="OSC port (default: 10000)")
    p.add_argument("--fps", type=float, default=20, help="frames per second (default: 20)")
    p.add_argument("--music", help="additional music folder, for example on an external drive")
    p.add_argument("--offset", type=float, default=0, metavar="MS",
                   help="shift the waveform by hand, positive = to the left")
    p.add_argument("--no-align", action="store_true", help="do not align the waveform to the beatgrid automatically")
    p.add_argument("--height", type=float, default=60, metavar="PERCENT",
                   help="maximum waveform height in percent of its row (default: 60)")
    p.add_argument("--window", action="store_true",
                   help="show the screen in the browser even if a device is connected")
    p.add_argument("--size", default="1280x800", metavar="WxH",
                   help="screen resolution of the device (default: 1280x800)")
    a = p.parse_args()
    w, h = (int(v) for v in a.size.lower().split("x"))

    state = DjayState()
    state.listen(a.port)
    adopt_old_cache()
    loader = WaveLoader(state, FileFinder(a.music), not a.no_align, a.offset / 1000)
    loader.start()
    CueWatcher(state, DjayLibrary()).start()
    print(f"Waiting for OSC on 127.0.0.1:{a.port} ...")
    screen = open_screen(a.window)
    code = 0
    try:
        screen.start()
        run(screen, state, loader, View(w, h, min(100, max(10, a.height)) / 100), max(1, a.fps))
    except KeyboardInterrupt:
        print("\nStopped.")
    except Exception as e:
        print(f"Error: {type(e).__name__}: {e}")
        code = 1
    finally:
        state.stop.set()
        with state.lock:
            for d in state.decks.values():
                save_live(d)
        screen.close()
    sys.exit(code)


if __name__ == "__main__":
    main()
