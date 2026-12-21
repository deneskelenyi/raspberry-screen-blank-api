#!/usr/bin/env python3
"""PS3 Eye face watcher -> panel /wake endpoint + LAN MJPEG preview.

The PS3 Eye (gspca_ov534) only outputs raw 8-bit Bayer GRBG, which OpenCV's
V4L2 backend cannot read directly - so ffmpeg debayers it into BGR24 on a
pipe. YuNet (cv2.FaceDetectorYN) runs on downscaled frames; while a face is
present the panel daemon gets /wake calls with a lease (refreshed at most
every --cooldown seconds while the face stays in view).

--min-face-frac gates wake calls on face box width as a fraction of the
detect frame width (0 disables): a face near the panel is much larger in
frame than one across the room, so only people close to the panel wake it.

--stream-port serves the debayered feed as browser-viewable MJPEG on the
LAN (e.g. http://<pi>:8200/ ) so the camera aim can be checked live.
"""
import argparse
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np


def log(msg):
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)


def ffmpeg_cmd(dev, w, h, fps, fmt):
    return ["ffmpeg", "-loglevel", "error",
            "-f", "v4l2", "-input_format", fmt,
            "-video_size", "%dx%d" % (w, h), "-framerate", str(fps),
            "-i", dev,
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]


def wake(url, lease):
    sep = "&" if "?" in url else "?"
    urllib.request.urlopen("%s%slease=%d" % (url, sep, lease), timeout=5).read()


class StreamHub:
    def __init__(self):
        self.lock = threading.Lock()
        self.latest = None

    def set(self, jpeg):
        with self.lock:
            self.latest = jpeg

    def get(self):
        with self.lock:
            return self.latest


CONTROL_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pi5 Panel Control</title>
<style>
 body{font-family:system-ui,sans-serif;background:#111;color:#eee;max-width:720px;margin:0 auto;padding:16px;text-align:center}
 img{width:100%;border-radius:8px;background:#000;min-height:80px}
 .btns{display:flex;gap:12px;justify-content:center;margin:14px 0}
 button{font-size:1.1rem;padding:12px 28px;border:none;border-radius:8px;cursor:pointer;color:#fff}
 .wake{background:#2e7d32}.blank{background:#c62828}
 .status{font-size:1.05rem;line-height:1.7}
 .on{color:#4caf50;font-weight:700}.off{color:#f44336;font-weight:700}
 .err{color:#ff9800}
</style></head>
<body>
<h2>Raspi5 Panel</h2>
<img id="cam" src="/stream" alt="camera preview">
<div class="btns">
 <button class="wake" onclick="act('wake')">Wake</button>
 <button class="blank" onclick="act('blank')">Blank</button>
</div>
<div class="status" id="status">loading...</div>
<script>
const DAEMON = "http://" + location.hostname + ":8199";
async function act(what){
  try{ await fetch(DAEMON + "/" + what, {mode:"cors"}); }catch(e){}
  refresh();
}
async function refresh(){
  const el = document.getElementById("status");
  try{
    const s = await (await fetch(DAEMON + "/status", {mode:"cors"})).json();
    el.innerHTML =
      "screen <span class=\\" " + (s.screen_on?"on":"off") + "\\">" +
      (s.screen_on?"ON":"OFF") + "</span>" +
      " &middot; idle " + Math.round(s.idle_seconds) + "s" +
      " &middot; lease " + s.lease_seconds_left + "s";
  }catch(e){
    el.innerHTML = "<span class=\\"err\\">daemon unreachable on :8199</span>";
  }
}
setInterval(refresh, 5000); refresh();
</script>
</body></html>
"""


def make_stream_handler(hub, boundary):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                data = CONTROL_PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.path not in ("/stream", "/mjpeg"):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type",
                             "multipart/x-mixed-replace; boundary=%s" % boundary)
            self.end_headers()
            try:
                while True:
                    jpg = hub.get()
                    if jpg:
                        self.wfile.write(
                            b"--%s\r\nContent-Type: image/jpeg\r\n"
                            b"Content-Length: %d\r\n\r\n"
                            % (boundary.encode(), len(jpg)))
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                    time.sleep(0.08)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *a):
            pass

    return Handler


def main():
    default_model = os.path.expanduser(
        "~/panelblank/models/face_detection_yunet_2023mar.onnx")
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="/dev/video0")
    ap.add_argument("--input-format", default="bayer_grbg8",
                    help="v4l2 input format: bayer_grbg8 for the PS3 Eye, "
                         "mjpeg or yuyv422 for most USB webcams")
    ap.add_argument("--url", default="http://127.0.0.1:8199/wake")
    ap.add_argument("--lease", type=int, default=120)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--framerate", type=int, default=30)
    ap.add_argument("--detect-w", type=int, default=320)
    ap.add_argument("--every", type=int, default=2, help="detect every Nth frame")
    ap.add_argument("--cooldown", type=float, default=5.0,
                    help="min seconds between wake calls")
    ap.add_argument("--score", type=float, default=0.6)
    ap.add_argument("--min-face-frac", type=float, default=0.0,
                    help="min face-box width as fraction of frame width "
                         "to count as a panel-approaching face")
    ap.add_argument("--model", default=default_model)
    ap.add_argument("--retry", type=float, default=10.0)
    ap.add_argument("--stream-port", type=int, default=8200,
                    help="LAN MJPEG preview port (0 disables)")
    ap.add_argument("--stream-every", type=int, default=3,
                    help="encode a stream frame every Nth frame")
    args = ap.parse_args()

    detect_h = int(args.detect_w * args.height / args.width)
    det = cv2.FaceDetectorYN.create(args.model, "",
                                    (args.detect_w, detect_h),
                                    score_threshold=args.score)
    log("YuNet loaded: %s (min-face-frac %.2f)" % (args.model,
                                                   args.min_face_frac))

    fb = args.width * args.height * 3
    last_wake, face_on, n = 0.0, False, 0
    gate_px = args.min_face_frac * args.detect_w

    hub = StreamHub()
    if args.stream_port:
        server = ThreadingHTTPServer(("0.0.0.0", args.stream_port),
                                      make_stream_handler(hub, "frame"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log("MJPEG preview on http://0.0.0.0:%d/" % args.stream_port)

    log("watching %s %dx%d@%d -> %s (lease %ss)"
        % (args.device, args.width, args.height, args.framerate,
           args.url, args.lease))

    while True:
        try:
            p = subprocess.Popen(
                ffmpeg_cmd(args.device, args.width, args.height, args.framerate,
                           args.input_format),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception as e:
            log("ffmpeg spawn failed: %s; retry in %ss" % (e, args.retry))
            time.sleep(args.retry)
            continue

        buf = b""
        frames, t0 = 0, time.monotonic()
        died = False
        while not died:
            chunk = p.stdout.read(fb - len(buf))
            if not chunk:
                rc = p.poll()
                if rc is None:
                    p.terminate()
                    rc = p.wait()
                log("camera stream ended (rc=%s); retry in %ss"
                    % (rc, args.retry))
                time.sleep(args.retry)
                died = True
                break
            buf += chunk
            while len(buf) >= fb:
                data, buf = buf[:fb], buf[fb:]
                frames += 1
                n += 1
                if args.stream_port and n % args.stream_every == 0:
                    img = np.frombuffer(data, np.uint8).reshape(
                        args.height, args.width, 3)
                    ok, jpg = cv2.imencode(
                        ".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                    if ok:
                        hub.set(jpg.tobytes())
                if n % args.every:
                    continue
                if not args.stream_port or n % args.stream_every:
                    img = np.frombuffer(data, np.uint8).reshape(
                        args.height, args.width, 3)
                small = cv2.resize(img, (args.detect_w, detect_h),
                                   interpolation=cv2.INTER_AREA)
                _, faces = det.detect(small)
                frac, bi = 0.0, -1
                if faces is not None and len(faces) > 0:
                    fracs = faces[:, 2] / float(args.detect_w)
                    bi = int(np.argmax(fracs))
                    frac = fracs[bi]
                got = bi >= 0 and (faces[bi, 2] >= gate_px if gate_px > 0
                                   else True)
                now = time.monotonic()
                if got and now - last_wake > args.cooldown:
                    try:
                        wake(args.url, args.lease)
                        last_wake = now
                    except Exception as e:
                        log("wake call failed: %s" % e)
                if got != face_on:
                    face_on = got
                    log("face %s" % ("acquired x%d (score %.2f, w-frac %.2f)"
                                     % (len(faces), faces[bi, 14], frac)
                                     if got else "lost"))
                elif bi >= 0 and not got and n % 30 == 0:
                    log("face seen but below gate (w-frac %.2f < %.2f)"
                        % (frac, args.min_face_frac))
            if frames and time.monotonic() - t0 > 10:
                log("stream ok: %.1f fps in" % (frames / (time.monotonic() - t0)))
                frames, t0 = 0, time.monotonic()


if __name__ == "__main__":
    main()
