#!/bin/sh
# Install presenter-dictation for the current user: the script, a udev rule
# that gives you the presenter's receiver and /dev/uinput (needs sudo), and a
# systemd user service that starts with your session.
# ./install.sh --uninstall removes all three again.
set -eu

NAME=presenter-dictation
BIN="$HOME/.local/bin/$NAME"
UNIT="$HOME/.config/systemd/user/$NAME.service"
RULE=/etc/udev/rules.d/70-$NAME.rules

# The person at the seat may read the Spotlight receiver (046d:c53e) and
# create a virtual keyboard. Must sort before 73-seat-late.rules.
RULE_TEXT='# presenter-dictation: the Logitech Spotlight receiver and a virtual keyboard
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="046d", ATTRS{idProduct}=="c53e", TAG+="uaccess"
SUBSYSTEM=="input", KERNEL=="event*", ATTRS{idVendor}=="046d", ATTRS{idProduct}=="c53e", TAG+="uaccess"
KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"'

if [ "${1:-}" = "--uninstall" ]; then
    systemctl --user disable --now "$NAME.service" 2>/dev/null || true
    rm -f "$BIN" "$UNIT"
    systemctl --user daemon-reload
    if [ -e "$RULE" ]; then
        sudo rm -f "$RULE"
        sudo udevadm control --reload
    fi
    echo "$NAME removed"
    exit 0
fi

command -v hex >/dev/null || echo "warning: Hex (hex) is not installed; dictation needs it"

install -Dm755 "$(dirname "$0")/$NAME.py" "$BIN"

if [ "$(cat "$RULE" 2>/dev/null)" != "$RULE_TEXT" ]; then
    echo "installing $RULE (sudo)"
    printf '%s\n' "$RULE_TEXT" | sudo tee "$RULE" >/dev/null
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=hidraw --subsystem-match=input --subsystem-match=misc
    sleep 1
fi

mkdir -p "$(dirname "$UNIT")"
cat > "$UNIT" <<EOF
[Unit]
Description=Logitech presenter as a Hex dictation button
PartOf=graphical-session.target
After=graphical-session.target hex.service

[Service]
ExecStart=$BIN run
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF

"$BIN" check || true    # before the service starts, so the two don't talk at once
systemctl --user daemon-reload
systemctl --user enable "$NAME.service"
systemctl --user restart "$NAME.service"

echo "$NAME installed: hold Back to switch to dictation"
