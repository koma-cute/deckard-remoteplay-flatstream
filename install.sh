#!/bin/bash
# Install flatstream on the headset (run from the PC): the patcher in
# /var/opt/flatstream, its watch service, the steamos-owned mode dir, the "Toggle flat
# stream" launcher, then check that the installed steamui.so still has the patch sites.
# Idempotent; keeps the on/off mode; never restarts Steam.
# Exit: 0 ok, 3 NEEDS-PORT (steamui.so changed shape), other = failed.
# Last stdout line is the status detail for ../install.sh.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=5 -o ConnectionAttempts=1 frame)

"${SSH[@]}" 'mkdir -p ~/.flatstream-deploy'
scp -q -o BatchMode=yes "$HERE/flatstream.py" "$HERE/flatstream.service" "$HERE/flatstream-toggle.desktop" frame:.flatstream-deploy/
"${SSH[@]}" 'set -e; cd ~/.flatstream-deploy
    changed=
    cmp -s flatstream.py /var/opt/flatstream/flatstream || changed=1
    cmp -s flatstream.service /etc/systemd/system/flatstream.service || changed=1
    sudo -n install -Dm755 flatstream.py /var/opt/flatstream/flatstream
    sudo -n install -d -o steamos -g steamos -m755 /var/opt/flatstream/mode
    sudo -n install -m644 flatstream.service /etc/systemd/system/flatstream.service
    install -Dm644 flatstream-toggle.desktop ~/.local/share/applications/flatstream-toggle.desktop
    ! command -v update-desktop-database >/dev/null || update-desktop-database ~/.local/share/applications
    cd; rm -r ~/.flatstream-deploy
    if [ -n "$changed" ]; then
        sudo -n systemctl daemon-reload
        sudo -n systemctl enable flatstream.service
        sudo -n systemctl restart flatstream.service
    fi
    systemctl is-active -q flatstream.service || { echo "flatstream.service not active"; exit 1; }
    for _ in $(seq 25); do [ -s /run/flatstream/status ] && break; sleep 0.2; done'
rc=0
out=$("${SSH[@]}" '/var/opt/flatstream/flatstream check && /var/opt/flatstream/flatstream status' 2>&1) || rc=$?
echo "$out"
[ $rc -eq 0 ] || exit $rc
echo "$(grep -o '^mode: [a-z]*' <<<"$out"), $(grep '^service:' <<<"$out")"
