#!/bin/bash
# Install flatstream on the headset: the patcher in /var/opt/flatstream, its watch service,
# the steamos-owned mode dir, the "Toggle flat stream" launcher, then check that the
# installed steamui.so still has the patch sites. Idempotent; keeps the on/off mode; never
# restarts Steam.
#   ./install.sh         from the PC, over ssh frame (needs passwordless sudo there)
#   ./install.sh local   on the headset itself as steamos; sudo may ask for the password
# Exit: 0 ok, 3 NEEDS-PORT (steamui.so changed shape), other = failed.
# Last stdout line is the status detail for ../install.sh.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MODE=${1:-}

if [ "$MODE" = local ]; then
    printf -v SRC %q "$HERE"
    on_headset() { SUDO=sudo bash -c "$1"; }
else
    SSH=(ssh -o BatchMode=yes -o ConnectTimeout=5 -o ConnectionAttempts=1 frame)
    SRC='~/.flatstream-deploy'
    # BatchMode ssh has no tty to ask for a password on: fail instead
    on_headset() { "${SSH[@]}" "SUDO='sudo -n'; $1"; }
    on_headset "mkdir -p $SRC"
    scp -q -o BatchMode=yes "$HERE/flatstream.py" "$HERE/flatstream.service" "$HERE/flatstream-toggle.desktop" frame:.flatstream-deploy/
fi
rc=0
on_headset "set -e; cd $SRC"'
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
        $SUDO systemctl enable flatstream.service
        $SUDO systemctl restart flatstream.service
    fi
    systemctl is-active -q flatstream.service || { echo "flatstream.service not active"; exit 1; }
    for _ in $(seq 25); do [ -s /run/flatstream/status ] && break; sleep 0.2; done' || rc=$?
[ "$MODE" = local ] || "${SSH[@]}" 'rm -r ~/.flatstream-deploy'
[ $rc -eq 0 ] || exit $rc
out=$(on_headset '/var/opt/flatstream/flatstream check && /var/opt/flatstream/flatstream status' 2>&1) || rc=$?
echo "$out"
[ $rc -eq 0 ] || exit $rc
echo "$(grep -o '^mode: [a-z]*' <<<"$out"), $(grep '^service:' <<<"$out")"
