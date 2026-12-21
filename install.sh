#!/usr/bin/env bash
# Raspberry Screen Blank API installer.
# Run ON the panel, from the repo root:
#   ./install.sh <wlr-randr-output-name> [--camera /dev/videoN] [--input-format bayer_grbg8]
set -euo pipefail

OUTPUT="${1:?usage: ./install.sh <wlr-randr-output-name> [--camera /dev/videoN] [--input-format bayer_grbg8]}"
shift || true
CAM_DEVICE=""
INPUT_FORMAT="bayer_grbg8"
while [ $# -gt 0 ]; do
  case "$1" in
    --camera) CAM_DEVICE="${2:?--camera needs a device path}"; shift 2 ;;
    --input-format) INPUT_FORMAT="${2:?--input-format needs a value}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 1 ;;
  esac
done

command -v wlr-randr >/dev/null || { echo "ERROR: wlr-randr not found" >&2; exit 1; }
command -v ffmpeg  >/dev/null || { echo "ERROR: ffmpeg not found" >&2; exit 1; }
command -v python3 >/dev/null || { echo "ERROR: python3 not found" >&2; exit 1; }

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"

echo "Visible outputs on this panel:"
wlr-randr | grep -E '^[A-Za-z]' || true
echo "Installing for output: $OUTPUT"

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
PANEL_DIR="$HOME/panelblank"

mkdir -p "$PANEL_DIR/models"
cp "$REPO_DIR/panelblankd.py" "$REPO_DIR/camera_wake.py" "$PANEL_DIR/"

python3 -m venv "$PANEL_DIR/.venv"

EXTRA_ARGS=""
if [ -n "$CAM_DEVICE" ]; then
  echo "Installing opencv-python-headless (camera wake enabled)..."
  "$PANEL_DIR/.venv/bin/pip" install --disable-pip-version-check -q opencv-python-headless
  echo "Downloading YuNet face model..."
  curl -fsSL -o "$PANEL_DIR/models/face_detection_yunet_2023mar.onnx" \
    https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
  EXTRA_ARGS="--input-format $INPUT_FORMAT"
fi

mkdir -p "$HOME/.config/systemd/user"
sed "s|__OUTPUT__|$OUTPUT|" "$REPO_DIR/systemd/panelblankd.service" \
  > "$HOME/.config/systemd/user/panelblankd.service"
if [ -n "$CAM_DEVICE" ]; then
  sed -e "s|__DEVICE__|$CAM_DEVICE|" -e "s|__EXTRA__|$EXTRA_ARGS|" \
    "$REPO_DIR/systemd/camerawake.service" \
    > "$HOME/.config/systemd/user/camerawake.service"
fi

systemctl --user daemon-reload
systemctl --user enable --now panelblankd.service
[ -n "$CAM_DEVICE" ] && systemctl --user enable --now camerawake.service

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Done. Status:  http://${IP:-<pi-ip>}:8199/status"
echo "Control page:  http://${IP:-<pi-ip>}:8200/   (camera panels only)"
