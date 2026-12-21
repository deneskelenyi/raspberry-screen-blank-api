#!/usr/bin/env python3
"""Panel blank/wake daemon for Wayland kiosk panels (labwc + wlr-randr).

Blanks the compositor output when there has been no local input
(touch/keyboard/mouse) for --idle seconds AND no wake lease is active.
Any input event wakes a blanked screen instantly.

HTTP on 0.0.0.0:<port>:
  GET /wake[?lease=N]   -> screen on + lease N seconds (default --lease)
  GET /blank            -> screen off now
  GET /status           -> JSON state
"""
import argparse
import glob
import json
import os
import select
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def log(msg):
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)


class Panel:
    def __init__(self, args):
        self.output = args.output
        self.idle_s = args.idle
        self.default_lease = args.lease
        self.port = args.port
        self.env = dict(os.environ)
        self.env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
        self.env["WAYLAND_DISPLAY"] = args.wayland
        self.lock = threading.Lock()
        self.cmd_lock = threading.Lock()
        self.screen_on = True          # kiosk session always starts lit
        self.last_input = time.monotonic()
        self.lease_until = 0.0
        self.started = time.monotonic()

    def _randr(self, on):
        with self.cmd_lock:
            r = subprocess.run(
                ["wlr-randr", "--output", self.output, "--on" if on else "--off"],
                env=self.env, capture_output=True, text=True, timeout=10)
        return r.returncode == 0

    def set_screen(self, on, reason):
        with self.lock:
            already = self.screen_on == on
        if already:
            return
        if self._randr(on):
            with self.lock:
                self.screen_on = on
            log("screen %s (%s)" % ("ON" if on else "OFF", reason))
        else:
            log("wlr-randr %s FAILED (%s)" % ("on" if on else "off", reason))

    def input_event(self):
        now = time.monotonic()
        with self.lock:
            self.last_input = now
            was_off = not self.screen_on
        if was_off:
            self.set_screen(True, "input")

    def http_wake(self, lease_s, reason):
        now = time.monotonic()
        with self.lock:
            self.lease_until = max(self.lease_until, now + max(0, lease_s))
            was_off = not self.screen_on
        if was_off:
            self.set_screen(True, reason)
        else:
            log("lease extended +%ss (%s)" % (lease_s, reason))

    def http_blank(self):
        self.set_screen(False, "http-blank")

    def maybe_blank(self):
        now = time.monotonic()
        with self.lock:
            idle = now - self.last_input
            lease_left = self.lease_until - now
            on = self.screen_on
        if on and idle > self.idle_s and lease_left <= 0:
            self.set_screen(False, "idle")

    def status(self):
        now = time.monotonic()
        with self.lock:
            return {
                "screen_on": self.screen_on,
                "idle_seconds": round(now - self.last_input, 1),
                "idle_timeout_s": self.idle_s,
                "lease_seconds_left": max(0, round(self.lease_until - now, 1)),
                "output": self.output,
                "port": self.port,
                "uptime_s": round(now - self.started, 1),
            }


class Inputs:
    """Watches /dev/input/event* for any activity; rescans for hotplug."""

    def __init__(self, on_event):
        self.on_event = on_event
        self.fds = {}
        self.last_scan = 0.0

    def _scan(self):
        now = time.monotonic()
        if self.fds and now - self.last_scan < 5:
            return
        self.last_scan = now
        wanted = set(glob.glob("/dev/input/event*"))
        for path in sorted(wanted - set(self.fds)):
            try:
                self.fds[path] = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as e:
                log("cannot open %s: %s" % (path, e))
        for path in list(self.fds):
            if path not in wanted:
                self._drop(path)

    def _drop(self, path):
        fd = self.fds.pop(path, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        log("input gone: %s" % path)

    def wait(self, timeout):
        self._scan()
        if not self.fds:
            time.sleep(timeout)
            return
        r, _, _ = select.select(list(self.fds.values()), [], [], timeout)
        for fd in r:
            try:
                os.read(fd, 65536)
                self.on_event()
            except BlockingIOError:
                pass
            except OSError:
                for path, f in list(self.fds.items()):
                    if f == fd:
                        self._drop(path)
                        break


def make_handler(panel):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path in ("/wake", "/on"):
                qs = urllib.parse.parse_qs(parsed.query)
                lease = int(qs.get("lease", [panel.default_lease])[0])
                panel.http_wake(lease, "http-wake")
                self._json({"ok": True, "wake": True, **panel.status()})
            elif parsed.path in ("/blank", "/off"):
                panel.http_blank()
                self._json({"ok": True, "blanked": True, **panel.status()})
            elif parsed.path in ("/status", "/"):
                self._json(panel.status())
            else:
                self.send_error(404)

        def _json(self, obj):
            data = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", required=True, help="wlr-randr output name")
    ap.add_argument("--port", type=int, default=8199)
    ap.add_argument("--idle", type=int, default=120,
                    help="blank after this many seconds without input")
    ap.add_argument("--lease", type=int, default=120,
                    help="default /wake lease seconds")
    ap.add_argument("--wayland", default=os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
    args = ap.parse_args()

    panel = Panel(args)
    inputs = Inputs(panel.input_event)
    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(panel))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("panelblankd: output=%s port=%s idle=%ss lease=%ss"
        % (args.output, args.port, args.idle, args.lease))
    try:
        while True:
            inputs.wait(0.25)
            panel.maybe_blank()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
