# flatstream

Steam Remote Play from a **Steam Frame** to a TV, monitor or another PC, streaming the flat
game or desktop instead of the VR Headset View.

When Steam on the Frame is in VR mode, Remote Play always streams the VR Headset View, and
Steam has no setting to change that. flatstream patches the running Steam client so it
streams what a flat Steam machine would: the game window, or the Desktop app. It also fixes
two Remote Play bugs that show up on the Frame:

| Patch | What it changes | Applied |
|---|---|---|
| **flat** | Remote Play streams the flat game/desktop capture instead of the VR Headset View | when the mode is on (toggle) |
| **cursor** | With the Desktop app focused, the stream shows the real KDE cursor, aligned with the pointer, instead of an idle X cursor | always |
| **encoder** | Remote Play keeps hardware (V4L2) H.264 encoding when the captured window changes size, instead of falling back to libx264 for the rest of the session (much higher latency) | always |

Tested on SteamOS 0.5.10 and 0.5.11 (build 20261201.6121205), streaming to a Steam Link
(hardware, build 930).

## How it works

- **Memory only.** flatstream patches the running `steam` process through
  `/proc/<pid>/mem`. Nothing on disk changes. A Steam restart starts stock, and the service
  patches the new process within about 2 seconds.
- **Found by shape, not by address.** Each patch site is located by its instruction
  pattern in `steamui.so`, so Steam updates that only move code keep working. If an update
  changes the code itself, that patch is reported as `NEEDS-PORT` and skipped, and the other
  patches still apply.
- **A root service.** `flatstream.service` runs `flatstream watch`, which keeps every Steam
  process in the chosen mode. The mode is a flag file in a directory owned by `steamos`, so
  switching it needs no sudo.

The module docstring at the top of [`flatstream.py`](flatstream.py) explains each patch in
detail: the code paths involved, the instruction shapes, and the code caves.

## Requirements

- A Steam Frame running SteamOS. `python3` and `git` ship with it.
- Developer mode enabled in the headset's settings, with a password set there. That
  password is the `steamos` user's: sudo asks for it during the install, and it's also the
  ssh login for installing from a PC, which developer mode turns on.

## Install

### On the headset

In the Desktop app, open Konsole and run:

```sh
git clone https://github.com/koma-cute/deckard-remoteplay-flatstream.git ~/flatstream
cd ~/flatstream
./install.sh local
```

### From a PC over ssh

```sh
./install.sh steamos@<headset address>
```

It asks for the `steamos` password up to twice: once to log in over ssh (unless you've set
up key login), and once for sudo on the headset (`--status` doesn't need sudo).

The host argument is any ssh destination. It defaults to `frame`, so a `Host frame` entry in
`~/.ssh/config` lets you run plain `./install.sh`. Run without a terminal (from another
script, or with its output captured), it never prompts: it then needs key login with the key
in your ssh agent, and passwordless sudo on the headset.

### What gets installed

| Path | What |
|---|---|
| `/var/opt/flatstream/flatstream` | the patcher (`flatstream.py`) |
| `/var/opt/flatstream/mode/` | the mode flag, owned by `steamos` |
| `/var/opt/flatstream/sites.json` | cache of patch sites per `steamui.so` build |
| `/etc/systemd/system/flatstream.service` | the watch service, enabled at boot |
| `~/.local/share/applications/flatstream-toggle.desktop` | the "Toggle flat stream" launcher |

The installer is idempotent, keeps the current mode, and never restarts Steam. It first checks
that the target is a Steam Frame (SteamOS on arm64, user `steamos`, the arm64 Steam client)
and changes nothing otherwise. It exits 0 when everything applied, 3 when a patch needs
porting (the others still apply), 2 when the target isn't a Steam Frame, and anything else on
failure.

## Usage

The mode starts **on** (flat capture). A mode change takes effect at the next Remote Play
stream start, so end the stream on the client and reconnect.

- **Launcher:** run *Toggle flat stream* from the application menu. A notification shows
  the new mode, in the headset when SteamVR is running, and on the desktop.
- **Command line** (as `steamos`):

  ```sh
  /var/opt/flatstream/flatstream status   # mode and what the service applied
  /var/opt/flatstream/flatstream on       # flat capture
  /var/opt/flatstream/flatstream off      # stock VR Headset View
  /var/opt/flatstream/flatstream toggle
  /var/opt/flatstream/flatstream check    # find the patch sites in the installed steamui.so
  ```

`status` looks like this:

```
mode: on (flat capture)
service: on patched pid 2732 flat=patched cursor=patched encoder=patched
```

Each patch shows `patched`, `stock`, `needs-port` or `error`. Anything other than `patched`
or `stock` is followed by the reason after a `|`.

When no window is focused, gamescope's capture is black with an X cursor until something
gets focus.

## After a SteamOS or Steam update

Run `./install.sh --status` (or `./install.sh` again, which also refreshes the installed
files). `check` finds the patch sites in the new `steamui.so` and caches them:

- **All patches listed with addresses:** nothing to do.
- **`NEEDS-PORT: <patch>: <reason>`:** that patch's code changed shape in this Steam build,
  so it's skipped until `flatstream.py` is updated for it. The other patches keep working.

## Uninstall

```sh
./install.sh --uninstall local         # on the headset
./install.sh --uninstall [ssh host]    # from a PC
```

This stops and removes the service, puts the running Steam back to stock without restarting
it, and removes every file listed above, including the mode setting.

## Troubleshooting

- **Service log:** `journalctl -u flatstream`. The service logs every change of state;
  failures go to stderr.
- **`service: no status`:** the service isn't running. Check `systemctl status flatstream`.
- **The stream still shows the VR view:** the mode only applies at stream start. Reconnect
  from the client.
- **Steam's own view of the stream:** `~/.local/share/Steam/logs/streaming_log.txt`. The
  capture method should read `Desktop PipeWire NV12 + V4L2 H264`. If it says `libx264`, the
  hardware encoder was lost (or the encoder patch isn't applied); reconnect.

### Streaming to a Steam Link (hardware)

These came up with the original Steam Link box. They are Link-side, not flatstream:

- **No sound on the TV:** the Link's client can mute stream audio the first time it
  streams. Hold the Back button during the stream and unmute in the volume slider; the
  Link remembers it.
- **Crackling audio:** the Link has a single CPU core, and USB input devices compete with
  audio playback for it. Controllers in XInput (Xbox 360) mode are read by the Link's
  client through libusb, which took about a third of its CPU. Switching one to DInput mode
  took that to about 4%. Mice at very high polling rates (4 kHz and up) add a lot of
  interrupt load; use 1000 Hz or less. Lowering the stream quality (Balanced instead of
  Beautiful) helps as well.

## Development

The finder tests run anywhere with Python 3.8 or later and need no headset:

```sh
python3 -m unittest discover tests
```

## License

[GPL-3.0-or-later](LICENSE).
