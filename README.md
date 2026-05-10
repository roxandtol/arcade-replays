# NDI Recorder

Multi-client video recording system using NDI for transport, with OBS Studio integration and a web dashboard.

> [!IMPORTANT]  
> vibe coded. i forgot how to program, but i somehow know how to explain stuff

```
┌─────────────────────┐         NDI          ┌─────────────────────────────────┐
│   SBC Client (×N)   │ ───────────────────▶ │         Server (CachyOS)        │
│                     │                      │                                 │
│ • USB Capture Card  │                      │ • NDI Receiver (per stream)     │
│ • 0-3 USB Cameras   │                      │ • FFmpeg H.265 Recorder         │
│ • GPIO Button       │    WebSocket         │ • Clip Extractor                │
│ • NDI Sender        │ ◀──────────────────▶ │ • OBS Manager (per client)      │
│                     │                      │ • Web Dashboard (:8080)         │
└─────────────────────┘                      └─────────────────────────────────┘
```

---

## Prerequisites

All machines must be on the **same LAN**. Both server and clients run Linux.

| Component | Where to get it |
|---|---|
| **NDI Runtime** | Download from [ndi.video/tools/download](https://ndi.video/tools/download/) — required on ALL machines |
| **FFmpeg** | `pacman -S ffmpeg` (Arch) or `apt install ffmpeg` (Debian) |
| **Python 3.10+** | `pacman -S python` or `apt install python3` |
| **OBS Studio** *(server only)* | `pacman -S obs-studio` + obs-ndi plugin |
| **v4l-utils** | `pacman -S v4l-utils` or `apt install v4l-utils` |

### Installing the NDI Runtime

NDI is not open source — you must download and install it manually:

1. Go to <https://ndi.video/tools/download/>
2. Download **NDI SDK for Linux**
3. Extract and run the installer:
   ```bash
   chmod +x Install_NDI_SDK_v6_Linux.sh
   ./Install_NDI_SDK_v6_Linux.sh
   # Follow prompts, then copy libs:
   sudo cp -r NDI\ SDK\ for\ Linux/lib/x86_64-linux-gnu/* /usr/lib/
   sudo ldconfig
   ```

---

## Server Setup (CachyOS / Arch)

The server is the central machine that receives all NDI streams, records them, manages OBS instances, and hosts the web dashboard. **You only need one server.**

### 1. Clone the project

```bash
git clone <repo-url> recorder
cd recorder
```

### 2. Run the install script

```bash
chmod +x scripts/install_server.sh
./scripts/install_server.sh
```

This will:
- Install system packages (python, ffmpeg, obs-studio, v4l-utils)
- Create a Python virtual environment at `.venv/`
- Install all Python dependencies
- Create the `clips/`, `config/clients/`, and `obs_profiles/` directories

### 3. Start the server

```bash
source .venv/bin/activate
python -m server.main
```

The dashboard is now available at **http://YOUR_SERVER_IP:8080**

#### Server options

```bash
python -m server.main --help

# Common examples:
python -m server.main --port 9090              # different port
python -m server.main --log-level DEBUG         # verbose logging
python -m server.main --config my_config.yaml   # custom config file
```

#### Server config file (`config/server_config.yaml`)

The defaults work out of the box. Edit only if needed:

```yaml
server:
  host: "0.0.0.0"
  port: 8080
  ndi_group: "recorder"

defaults:
  clip_duration_seconds: 300       # 5 minutes
  recording_codec: "libx265"       # H.265 / HEVC
  recording_preset: "fast"
  save_path: "./clips"

obs:
  executable: "/usr/bin/obs"
  base_websocket_port: 4455
```

### 4. That's it for the server

**No per-client configuration is needed on the server.** When a client connects, it auto-registers and appears in the dashboard. All per-client settings (clip duration, save path, codec, OBS profile) are managed from the web dashboard.

---

## Client Setup (SBC — Raspberry Pi / OrangePi)

Each SBC runs a client that captures video and sends it to the server over NDI. **Repeat these steps for each SBC.**

### 1. Clone the project

```bash
git clone <repo-url> recorder
cd recorder
```

### 2. Run the interactive install script

```bash
chmod +x scripts/install_client.sh
./scripts/install_client.sh
```

The script will:
1. Install system packages
2. Check for the NDI runtime
3. Create a Python virtual environment
4. **Detect connected video devices** (shows `/dev/videoN` with device names)
5. **Interactively prompt** for all settings:
   - **Client ID** (defaults to hostname)
   - **Server IP** (required)
   - **Capture card device** and resolution/FPS
   - **Number of cameras** and their devices
   - **GPIO pins** for button and LED
   - **GPIO backend** (auto, gpiozero, orangepi, or keyboard)
6. Write `client_config.yaml`
7. Optionally install and start a systemd service

### 3. Connect to the server

Once the client starts, it will:
- Open the capture card and cameras
- Start sending NDI streams to the network
- Connect to the server via WebSocket
- **Auto-register** — the client appears in the dashboard immediately

No server-side config changes are needed. The server creates default settings for the client automatically.

---

## Client Configuration Reference

Every parameter can be set in **three ways** (highest priority first):

1. **CLI flags** — `python -m client.main --server ws://192.168.1.100:8080/ws/client`
2. **Environment variables** — `RECORDER_SERVER_URL=ws://... python -m client.main`
3. **Config file** — `client_config.yaml`

### Config file (`client_config.yaml`)

```yaml
# ── Identity ────────────────────────────────
client_id: "studio-a"                              # Unique name for this client
server_url: "ws://192.168.1.100:8080/ws/client"    # Server WebSocket URL

# ── Capture Card ────────────────────────────
capture_device: "/dev/video0"      # V4L2 device path
capture_width: 1920                # Output width
capture_height: 1080               # Output height
capture_fps: 30                    # Target FPS

# ── Cameras ─────────────────────────────────
num_cameras: 1                     # 0 to 3
camera_devices:
  - "/dev/video2"                  # Camera 0
  # - "/dev/video4"               # Camera 1 (uncomment for more)
  # - "/dev/video6"               # Camera 2
camera_width: 1280                 # Camera capture width
camera_height: 720                 # Camera capture height
camera_fps: 30                     # Camera FPS

# ── GPIO ────────────────────────────────────
button_gpio_pin: 17                # BCM pin for save button
led_gpio_pin: 27                   # BCM pin for status LED (0 = disabled)
gpio_backend: "auto"               # auto | gpiozero | orangepi | keyboard

# ── NDI ─────────────────────────────────────
ndi_group: "recorder"              # Must match server's ndi_group
```

### CLI flags

```bash
python -m client.main --help

# Minimal — just needs the server IP:
python -m client.main --server ws://192.168.1.100:8080/ws/client

# Override any parameter without touching the config file:
python -m client.main \
  --id studio-a \
  --server ws://192.168.1.100:8080/ws/client \
  --capture-device /dev/video0 \
  --capture-res 1920x1080 \
  --capture-fps 30 \
  --num-cameras 2 \
  --camera-devices /dev/video2,/dev/video4 \
  --camera-res 1280x720 \
  --button-pin 17 \
  --led-pin 27 \
  --gpio-backend orangepi \
  --log-level DEBUG
```

### Environment variables

All settings can be overridden via `RECORDER_` prefixed env vars:

| Variable | Maps to |
|---|---|
| `RECORDER_CLIENT_ID` | `client_id` |
| `RECORDER_SERVER_URL` | `server_url` |
| `RECORDER_CAPTURE_DEVICE` | `capture_device` |
| `RECORDER_CAPTURE_WIDTH` | `capture_width` |
| `RECORDER_CAPTURE_HEIGHT` | `capture_height` |
| `RECORDER_CAPTURE_FPS` | `capture_fps` |
| `RECORDER_NUM_CAMERAS` | `num_cameras` |
| `RECORDER_CAMERA_DEVICES` | `camera_devices` (comma-separated) |
| `RECORDER_CAMERA_WIDTH` | `camera_width` |
| `RECORDER_CAMERA_HEIGHT` | `camera_height` |
| `RECORDER_CAMERA_FPS` | `camera_fps` |
| `RECORDER_BUTTON_GPIO` | `button_gpio_pin` |
| `RECORDER_LED_GPIO` | `led_gpio_pin` |
| `RECORDER_NDI_GROUP` | `ndi_group` |

---

## Web Dashboard

Access at **http://YOUR_SERVER_IP:8080**

### What you can do from the dashboard

| Feature | Description |
|---|---|
| **View all clients** | See connection status, stream count, buffer duration, uptime |
| **Save clip** | Click "Save Clip" on any client card, or press the physical button |
| **Configure per-client** | Set display name, clip duration, save path, codec, preset, enabled streams |
| **Manage OBS** | Start/stop OBS instances per client, each with its own profile |
| **Download clips** | Browse and download saved clips per client |
| **Monitor system** | CPU, RAM, disk usage, active recordings in the top bar |

### Per-client settings (configured in the dashboard)

These settings are **server-side** — they control how the server records and manages this client's streams:

| Setting | Default | Description |
|---|---|---|
| Display Name | client_id | Human-readable label |
| Clip Duration | 300s (5 min) | How many seconds to save on button press |
| Save Path | ./clips | Directory on the server for saved clips |
| Recording Codec | H.265 (libx265) | Can also use H.264 or AV1 |
| Encoding Preset | Fast | Trade-off between CPU usage and quality |
| Enabled Streams | (all) | Which streams to record (empty = all) |
| OBS Profile | (auto) | Custom OBS profile name |
| OBS Scene Collection | (auto) | Custom OBS scene collection |

---

## How It Works

### Recording flow

1. **Client** captures frames from capture card + cameras via OpenCV/V4L2
2. **Client** sends frames over **NDI** to the network (with audio from capture card)
3. **Server** discovers NDI streams and starts receiving frames
4. **Server** pipes frames to **FFmpeg** which writes 30-second H.265 segment files
5. Segments **rotate** automatically (circular buffer) — keeping the last N minutes
6. When the **button is pressed**, the server concatenates the relevant segments into a single clip file

### OBS integration

- Each client gets its own **portable OBS instance** on the server
- OBS uses the **obs-ndi plugin** to receive the same NDI streams directly
- The capture card stream appears as the main source; cameras appear as PiP overlays
- You can customize scenes, overlays, and layouts per-client in OBS
- Start/stop OBS instances from the web dashboard

### Button press

1. Physical button press on the SBC triggers a WebSocket message to the server
2. Server acknowledges immediately (LED flashes on the SBC)
3. Server collects all segment files for that client's streams
4. FFmpeg concatenates them into a clip (lossless remux — no re-encoding)
5. Clip is saved to the configured path
6. Dashboard shows a notification

---

## Systemd Service Management

### Client (on each SBC)

```bash
# View logs
journalctl -u recorder-client -f

# Restart
sudo systemctl restart recorder-client

# Stop
sudo systemctl stop recorder-client

# Disable auto-start
sudo systemctl disable recorder-client
```

### Server

Create a service manually if desired:

```bash
sudo tee /etc/systemd/system/recorder-server.service > /dev/null <<EOF
[Unit]
Description=NDI Recorder Server
After=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$(pwd)
ExecStart=$(pwd)/.venv/bin/python -m server.main
Restart=on-failure
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl enable --now recorder-server
```

---

## API Reference

All endpoints are relative to `http://SERVER_IP:8080`.

| Endpoint | Method | Description |
|---|---|---|
| `/api/clients` | GET | List all clients with status |
| `/api/clients/{id}` | GET | Get client details + config |
| `/api/clients/{id}/config` | PUT | Update server-side config (JSON body) |
| `/api/clients/{id}/clip` | POST | Trigger clip save |
| `/api/clients/{id}/clips` | GET | List saved clips |
| `/api/clients/{id}/clips/{file}` | DELETE | Delete a clip |
| `/api/clients/{id}/clips/{file}/download` | GET | Download a clip |
| `/api/obs/instances` | GET | List OBS instances |
| `/api/obs/{id}/start` | POST | Start OBS for client |
| `/api/obs/{id}/stop` | POST | Stop OBS for client |
| `/api/obs/{id}/status` | GET | OBS instance status |
| `/api/system/status` | GET | Server health metrics |

WebSocket endpoints:
- `/ws/client/{client_id}` — Client connection (used by the SBC client)
- `/ws/dashboard` — Dashboard real-time updates (used by the web UI)

---

## Troubleshooting

### Client can't connect to server
- Verify the server is running: `curl http://SERVER_IP:8080/api/system/status`
- Check firewall: `sudo ufw allow 8080` or equivalent
- Ensure both machines are on the same network

### No video from capture card
- Check devices: `v4l2-ctl --list-devices`
- Test capture: `ffplay /dev/video0`
- Check supported formats: `v4l2-ctl -d /dev/video0 --list-formats-ext`

### NDI streams not visible
- Verify NDI runtime is installed: `ldconfig -p | grep libndi`
- Check both machines are on the same subnet (NDI uses mDNS discovery)
- Try setting a specific NDI group in both client and server configs

### GPIO not working (OrangePi)
- Set `gpio_backend: "orangepi"` in config (or `--gpio-backend orangepi` on CLI)
- Run as root or add user to gpio group
- Use `--gpio-backend keyboard` for testing without hardware
# arcade-replays
