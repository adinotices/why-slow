#!/usr/bin/env bash
# Installs Why Slow? for every account on this machine and removes the old
# Memory Viewer it replaces. Run with: sudo bash install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with: sudo bash $0"; exit 1; }
cd "$(dirname "$0")"
umask 022
python3 -I -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' why_slow.py
# Stop before replacing anything if the window could not open.
python3 -I -c 'import cairo, gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
gi.require_foreign("cairo")
from gi.repository import Adw
assert (Adw.MAJOR_VERSION, Adw.MINOR_VERSION) >= (1, 5)' || {
  echo "Needs GTK 4 and libadwaita 1.5 or newer. Nothing was installed."
  echo "On Debian, Ubuntu or Pop!_OS: apt install python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1"
  exit 1
}
install -d -m 0755 /usr/local/lib/why-slow /usr/local/bin /usr/local/share/applications
install -m 0755 why_slow.py /usr/local/lib/why-slow/why_slow.py
printf '#!/bin/sh\nexec /usr/bin/python3 -I /usr/local/lib/why-slow/why_slow.py "$@"\n' \
  | install -m 0755 /dev/stdin /usr/local/bin/why-slow
install -m 0644 why-slow.desktop /usr/local/share/applications/why-slow.desktop
# The app's icon (all sizes) and its single-colour icons.
(cd data/icons && find hicolor -type f \( -name 'why-slow*.png' -o -name 'why-slow*.svg' \) -print0) \
  | while IFS= read -r -d '' f; do
      install -D -m 0644 "data/icons/$f" "/usr/local/share/icons/$f"
    done
# Lets running programs notice the new icons.
touch /usr/local/share/icons/hicolor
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
