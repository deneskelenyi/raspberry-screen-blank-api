# Raspberry Screen Blank API

Turn any Raspberry Pi Wayland kiosk panel (Chromium kiosk, magic mirror, HA dashboard, ...)
into a blankable screen with a tiny HTTP wake API — plus optional camera-based
face wake that lights the screen when a person actually walks up to it.

Runs as a normal user (no root), as two small systemd --user services:

- **panelblankd** — the daemon. Watches all `/dev/input/event*` (touch, keyboard,
  mouse) and blanks the compositor output via `wlr-randr` when nobody has touched
  anything for a while. Serves the wake/blank/status API on the LAN.
- **camera_wake** (optional) — watches a camera for faces and wakes the screen
  when one appears, holding it lit for a lease that refreshes while the face
  stays in view. Also serves a browser control page with the live feed.

```
        touch ──┐
                ├─► panelblankd ◄── HTTP :8199  ◄── anything on the LAN
      idle clock ┘       │  ▲                      (HA automation, phone, ESP32, ...)
                        off │  on
                           ▼
                      wlr-randr ──► screen

   PS3 Eye / webcam ──► camera_wake ──► /wake + control page :8200
```

## Behavior

- No input for `--idle` seconds (default 120) **and** no wake lease → screen blanks.
- Any touch/keyboard/mouse event on a blanked screen wakes it instantly.
  Touch controllers keep reporting while the output is off, so this always works.
- `GET /wake` turns the screen on and starts a wake lease (default 120 s).
  A camera face, an HA automation, or anything else can call it repeatedly to
  hold the screen on; when the calls stop, the screen blanks again.
- `GET /blank` forces the screen off immediately.

## Requirements

- Raspberry Pi OS with a **labwc-pi / labwc Wayland session** (Bookworm/Trixie
  default for the desktop/lite-pi sessions) or any wlroots compositor with
  `wlr-randr` (sway, labwc, wayfire).
- `wlr-randr`, `ffmpeg`, `python3` (with `venv`).
- The auto-login user must be a member of the `input` group (default on
  Raspberry Pi OS) so the daemon can read input devices; `video` group for camera access.
- Optional face wake: any V4L2 camera. A **PS3 Eye** works great (60 fps, wide
  angle, cheap) — it outputs raw Bayer, which the watcher handles via ffmpeg.
  Regular UVC webcams work with `--input-format mjpeg`.

## Quick start

On the panel (over ssh or in a terminal):

```bash
# find your output name
export XDG_RUNTIME_DIR=/run/user/$(id -u) WAYLAND_DISPLAY=wayland-0
wlr-randr            # e.g. "DSI-2" (official 7" touch) or "HDMI-A-1"

git clone https://github.com/deneskelenyi/raspberry-screen-blank-api.git
cd raspberry-screen-blank-api

# daemon only:
./install.sh DSI-2

# daemon + camera face wake (PS3 Eye on /dev/video0):
./install.sh DSI-2 --camera /dev/video0

# daemon + camera with a regular UVC webcam:
./install.sh DSI-2 --camera /dev/video0 --input-format mjpeg
```

The installer creates `~/panelblank/` (code + venv), installs the systemd --user
units, and starts them. The camera option also downloads the YuNet face model.

## HTTP API (port 8199)

| Endpoint | Effect |
|---|---|
| `GET /wake` | screen on + wake lease (default 120 s) |
| `GET /wake?lease=300` | screen on + custom 5-minute lease |
| `GET /blank` | screen off now |
| `GET /status` | JSON state |

`/status` example:

```json
{"screen_on": false, "idle_seconds": 185.4, "idle_timeout_s": 120,
 "lease_seconds_left": 0, "output": "DSI-2", "port": 8199, "uptime_s": 1851.2}
```

The API binds `0.0.0.0` so anything on the LAN can call it, e.g.:

```bash
curl http://192.168.1.50:8199/wake        # from Home Assistant, a phone, an ESP32, ...
```

A Home Assistant automation can wake the panel from a presence sensor:

```yaml
# configuration.yaml
rest_command:
  wake_kiosk_panel:
    url: http://192.168.1.50:8199/wake
```

## Camera face wake (port 8200)

The watcher uses **YuNet** (`cv2.FaceDetectorYN`) — a small CNN that detects
frontal, profile and rotated faces. Detection runs at 320 px on every 2nd
frame (~13 detections/s at 30 fps input); each detection above the size gate
hits the daemon's `/wake` with the lease.

The watcher also serves a **control page** at `http://<pi>:8200/`:

- live camera feed (MJPEG),
- Wake / Blank buttons,
- a status line that refreshes every 5 s.

The raw feed is at `http://<pi>:8200/stream` (open in VLC).

### Tuning

| Flag | Default | Notes |
|---|---|---|
| `--score` | 0.6 | YuNet confidence threshold |
| `--min-face-frac` | 0 (off) | only faces wider than this fraction of the frame count as "someone at the panel". **Recommended if the camera can see far-away people**: a face standing at the panel is much larger in frame than one across the room (measured ~0.39 vs ~0.09). A back-of-head across the room can read as a face and, ungated, will keep the screen lit forever. |
| `--cooldown` | 5 s | min seconds between /wake calls |
| `--lease` | 120 s | lease passed to /wake |

Calibrate `--min-face-frac` by watching the log while you sit/stand where
people should *not* wake the panel, then walk up to the panel:

```bash
journalctl _SYSTEMD_USER_UNIT=camerawake.service -f
# face acquired x1 (score 0.66, w-frac 0.39)   <- at the panel
# face seen but below gate (w-frac 0.09)       <- across the room
```

Set the gate between the two values, e.g. `--min-face-frac 0.20` in
`~/.config/systemd/user/camerawake.service`, then
`systemctl --user daemon-reload && systemctl --user restart camerawake`.

## Configuration

Everything is flags in the unit files (`~/.config/systemd/user/*.service`):

- `panelblankd`: `--output`, `--port`, `--idle`, `--lease`
- `camerawake`: `--device`, `--input-format`, `--score`, `--min-face-frac`,
  `--cooldown`, `--lease`, `--stream-port` (0 disables the control page)

After edits: `systemctl --user daemon-reload && systemctl --user restart <unit>`.

Logs:

```bash
journalctl _SYSTEMD_USER_UNIT=panelblankd.service -f
journalctl _SYSTEMD_USER_UNIT=camerawake.service -f
# (plain `journalctl --user` finds no journal files on Raspberry Pi OS —
#  the _SYSTEMD_USER_UNIT form works.)
```

## Notes and gotchas (learned the hard way)

- The Wayland env must be set for any wlr-randr call made over ssh:
  `export XDG_RUNTIME_DIR=/run/user/$(id -u) WAYLAND_DISPLAY=wayland-0`.
- Don't parse `wlr-randr` output to infer power state — the listing goes
  multi-output/ambiguous while an output is off. Track your own state
  (`/sys/class/drm/card*-<OUTPUT>/enabled` is the truth if you need it).
- `vcgencmd display_power` does nothing on Pi 5 (KMS pipeline); on Pi 3 and
  older it works as a fallback lever.
- The PS3 Eye (`gspca_ov534`) is NOT UVC: raw 8-bit Bayer GRBG only
  (640x480@60, 320x240@187). OpenCV cannot open it directly — hence the ffmpeg
  debayer pipe. `dd`-style raw reads need a buffer ≥ 24 bytes (one input event),
  smaller reads fail instantly with EINVAL.
- OpenCV 5.x ships **no Haar cascades** (`cv2/data/` is empty) — use YuNet with
  a model file, which is both easier and better.
- Reading `/dev/input/event*` for idle detection needs the `input` group; the
  session user on Raspberry Pi OS has it.
- If a blanked panel must wake on touch, don't rely on the compositor: no
  wlroots compositor re-enables an output on input by itself. Watch the events
  yourself (that's what the daemon does).

## License

MIT — see [LICENSE](LICENSE).
