#!/usr/bin/env bash
# Installs Why Slow? for every account on this machine and removes the old
# Memory Viewer it replaces. Run with: sudo bash install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with: sudo bash $0"; exit 1; }
cd "$(dirname "$0")"
umask 022
python3 -I -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' why_slow.py
install -d -m 0755 /usr/local/lib/why-slow /usr/local/bin /usr/local/share/applications
install -m 0755 why_slow.py /usr/local/lib/why-slow/why_slow.py
printf '#!/bin/sh\nexec /usr/bin/python3 -I /usr/local/lib/why-slow/why_slow.py "$@"\n' \
  | install -m 0755 /dev/stdin /usr/local/bin/why-slow
install -m 0644 why-slow.desktop /usr/local/share/applications/why-slow.desktop
# Machine-specific causes (kept out of the public repo), if present.
if [ -f causes.local.json ]; then
  python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' causes.local.json
  install -d -m 0755 /etc/why-slow
  install -m 0644 causes.local.json /etc/why-slow/causes.json
fi
# The old name, if it was installed.
rm -f /usr/local/bin/memory-viewer /usr/local/share/applications/memory-viewer.desktop
rm -rf /usr/local/lib/memory-viewer
update-desktop-database /usr/local/share/applications 2>/dev/null || true
# Quick check, as the account that ran sudo (what you will see). Not fatal.
sudo -u "${SUDO_USER:-root}" /usr/local/bin/why-slow --text 2>&1 | head -5 || true
echo
echo "Installed. Open 'Why Slow?' from the app launcher (both accounts), or run: why-slow --text"
