#!/usr/bin/env bash
# NDI Recorder — Server setup script for CachyOS / Arch Linux
set -euo pipefail

echo "=== NDI Recorder Server Setup ==="

# System dependencies
echo "[1/4] Installing system packages..."
sudo pacman -Syu --noconfirm --needed \
    python python-pip ffmpeg obs-studio v4l-utils git base-devel

# NDI Runtime (must be installed manually — download from ndi.video)
if ! ldconfig -p 2>/dev/null | grep -q libndi; then
    echo ""
    echo "⚠  NDI Runtime not found."
    echo "   Download from https://ndi.video/tools/download/ and install."
    echo "   Then re-run this script."
    echo ""
fi

# OBS NDI plugin (AUR)
if ! pacman -Qi obs-ndi &>/dev/null; then
    echo "[*] Installing obs-ndi plugin (AUR)..."
    echo "    You may need to install it via your AUR helper (yay/paru):"
    echo "    yay -S obs-ndi"
fi

# Python virtual environment
echo "[2/4] Creating Python virtual environment..."
cd "$(dirname "$0")/.."
python -m venv .venv
source .venv/bin/activate

echo "[3/4] Installing Python packages..."
pip install --upgrade pip
pip install -e ".[server]"

# Create directories
echo "[4/4] Setting up directories..."
mkdir -p clips config/clients obs_profiles

echo ""
echo "✅  Server setup complete!"
echo ""
echo "  Start the server:"
echo "    source .venv/bin/activate"
echo "    python -m server.main"
echo ""
echo "  Or with options:"
echo "    python -m server.main --port 8080 --log-level DEBUG"
echo ""
