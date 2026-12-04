#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Install flatstream on the headset: the patcher in /var/opt/flatstream, its watch service,
# the steamos-owned mode dir and the "Toggle flat stream" launcher, then check that the
# installed steamui.so still has the patch sites. Idempotent; keeps the on/off mode; never
# restarts Steam. Re-run it after a SteamOS or Steam client update.
#
# Usage:  ./install.sh [--status | --uninstall] [host]
#   host     "local" runs it on the headset itself, as the steamos user.
#            Anything else is an ssh destination (default "frame"), logging in as steamos.
#            From a terminal, ssh and sudo on the headset may each ask for the steamos
#            password, once; otherwise both must work without one.
#   --status     check the patch sites and show the mode and what the service applied.
#   --uninstall  stop the service, put the running Steam back to stock and remove
#                everything this installed.
# Exit: 0 ok, 3 NEEDS-PORT (a patch's code shape changed in this Steam build; the other
# patches are still applied), other = failed. The last stdout line is a one-line summary.
set -euo pipefail
ACTION=install
case "${1:-}" in
    --status) ACTION=status; shift ;;
    --uninstall) ACTION=uninstall; shift ;;
    -h | --help) sed -n '8,17p' "$0" | cut -c3-; exit 0 ;;
    -*) echo "unknown option $1 (try --help)" >&2; exit 2 ;;
esac
HOST=${1:-frame}
HERE=$(cd "$(dirname "$0")" && pwd)
FILES=(flatstream.py flatstream.service flatstream-toggle.desktop)

if [ "$HOST" = local ]; then
    printf -v SRC %q "$HERE"
    on_headset() { SUDO=sudo bash -c "$1"; }
    as_root() { on_headset "$1"; }
else
    SRC='~/.flatstream-deploy'
    # With a terminal here, ssh may ask for the password and the steps that need sudo get a
    # tty so it can ask too. Otherwise (called from another script, output captured)
    # nothing may prompt, as nobody would see it.
    if [ -t 0 ] && [ -t 1 ]; then INTERACTIVE=1; else INTERACTIVE=; fi
    # One connection, authenticated once; every ssh and scp below reuses it.
    MUX=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/flatstream-ssh.XXXXXX")
    OPTS=(-o ConnectTimeout=5 -o ConnectionAttempts=1 -o ControlPath="$MUX/%C")
    [ -n "$INTERACTIVE" ] || OPTS+=(-o BatchMode=yes)
    trap 'ssh "${OPTS[@]}" -O exit "$HOST" 2>/dev/null; rm -rf "$MUX"' EXIT
    ssh "${OPTS[@]}" -o ControlMaster=yes -fN "$HOST"
    on_headset() { ssh "${OPTS[@]}" "$HOST" "SUDO='sudo -n'; $1"; }
    if [ -n "$INTERACTIVE" ]; then
        as_root() { ssh "${OPTS[@]}" -qt "$HOST" "SUDO=sudo; $1"; }
    else
        as_root() { on_headset "$1"; }
    fi
fi

# Refuse anything but a Steam Frame (SteamOS on arm64, as steamos, with the arm64 Steam
# client), e.g. `local` run on a PC, or a host that's a Steam Deck.
not_frame=$(on_headset '. /etc/os-release 2>/dev/null
    if [ "${ID:-}" != steamos ] || [ "$(uname -m)" != aarch64 ]; then
        echo "not SteamOS on arm64 (${PRETTY_NAME:-unknown OS}, $(uname -m))"
    elif [ "$(id -un)" != steamos ]; then
        echo "logged in as $(id -un), not steamos"
    elif [ ! -f ~/.local/share/Steam/steamrtarm64/steamui.so ]; then
        echo "no arm64 Steam client (~/.local/share/Steam/steamrtarm64/steamui.so)"
    fi')
if [ -n "$not_frame" ]; then
    [ "$HOST" = local ] && where="this machine" || where=$HOST
    echo "$where is not a Steam Frame: $not_frame" >&2
    exit 2
fi

if [ "$ACTION" = uninstall ]; then
    as_root 'set -e
        if [ -f /etc/systemd/system/flatstream.service ]; then
            $SUDO systemctl disable --now flatstream.service
        fi
        if [ -x /var/opt/flatstream/flatstream ]; then
            echo "restore: $($SUDO /var/opt/flatstream/flatstream restore 2>&1)"
        fi
        $SUDO rm -f /etc/systemd/system/flatstream.service
        $SUDO systemctl daemon-reload
        $SUDO rm -rf /var/opt/flatstream
        rm -f ~/.local/share/applications/flatstream-toggle.desktop
        ! command -v update-desktop-database >/dev/null || update-desktop-database ~/.local/share/applications
        echo "flatstream uninstalled"'
    exit
fi

rc=0
if [ "$ACTION" = install ]; then
    if [ "$HOST" != local ]; then
        on_headset "mkdir -p $SRC"
        (cd "$HERE" && scp -q "${OPTS[@]}" "${FILES[@]}" "$HOST:.flatstream-deploy/")
    fi
    as_root "set -e; cd $SRC"'
        changed=
        cmp -s flatstream.py /var/opt/flatstream/flatstream || changed=1
        cmp -s flatstream.service /etc/systemd/system/flatstream.service || changed=1
        $SUDO install -Dm755 flatstream.py /var/opt/flatstream/flatstream
        $SUDO install -d -o steamos -g steamos -m755 /var/opt/flatstream/mode
        $SUDO install -m644 flatstream.service /etc/systemd/system/flatstream.service
        install -Dm644 flatstream-toggle.desktop ~/.local/share/applications/flatstream-toggle.desktop
        ! command -v update-desktop-database >/dev/null || update-desktop-database ~/.local/share/applications
        if [ -n "$changed" ]; then
            $SUDO systemctl daemon-reload
            $SUDO systemctl restart flatstream.service
        fi
        $SUDO systemctl enable -q --now flatstream.service
        systemctl is-active -q flatstream.service || { echo "flatstream.service not active"; exit 1; }
        for _ in $(seq 25); do [ -s /run/flatstream/status ] && break; sleep 0.2; done' || rc=$?
    [ "$HOST" = local ] || on_headset 'rm -r ~/.flatstream-deploy'
    [ $rc -eq 0 ] || exit $rc
fi
# check's exit code (3 = NEEDS-PORT) is the result; the status still shows what applied
out=$(on_headset 'rc=0; /var/opt/flatstream/flatstream check || rc=$?
    /var/opt/flatstream/flatstream status; exit $rc' 2>&1) || rc=$?
echo "$out"
echo "$(grep -o '^mode: [a-z]*' <<<"$out"), $(grep '^service:' <<<"$out")"
exit $rc
