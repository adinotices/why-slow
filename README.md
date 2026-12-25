# Why Slow?

<img src="data/icons/hicolor/128x128/apps/why-slow.png" alt="A snail whose shell is a speed gauge" width="96">

A small Linux desktop app that tells you, in plain words, why your computer
feels slow right now — and which app is behind it.

Linux records how often programs have to **wait** for the processor, for
memory and for the disk ([pressure stall information](https://docs.kernel.org/accounting/psi.html),
`/proc/pressure/*`). Why Slow? shows those three as cards, names the most likely
cause ("The disk is busy · Most likely cause: Déjà Dup backup"), and lists apps
by processor, disk and memory use.

![Why Slow? naming a backup as the likely cause](data/screenshot.png)

- An Internet card shows how much is being downloaded and uploaded right now.
  Its Test Speed button measures how fast your connection can go.
- No root needed; it only reads `/proc` and `/sys`. It goes online only when you
  press Test Speed, which exchanges test data with speed.cloudflare.com.
- GTK 4, libadwaita 1.5 or newer and Python 3. Follows your light or dark theme.
  On Debian, Ubuntu or Pop!_OS: `sudo apt install python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1`.
- `why-slow --text` prints the same diagnosis in a terminal.

## Install

```sh
sudo bash install.sh
```

This installs to `/usr/local` for every account. Run `python3 -m unittest test_why_slow` for the tests,
and `python3 tools/preview.py slow out.png` to see the window with made-up readings.

## Teaching it your own causes

Recurring culprits that are specific to your machine (a backup service, a
sync tool, a local model) can be named in a JSON file:
`/etc/why-slow/causes.json` (all accounts) or `~/.config/why-slow/causes.json`.

```json
[
  {"label": "Nightly backup", "res": ["io"], "job": true,
   "units": ["my-backup.service"],
   "tip": "It speeds up again when the backup finishes."},
  {"label": "Local AI model", "res": ["cpu"], "job": false,
   "comms": ["llama-server"]}
]
```

`units` match the systemd service a process runs in, `comms` the process name,
`progs` the program in the first words of the command line. An entry with
the label of an existing cause adds its `units`/`comms`/`progs` to it. `job: true` means
it counts as a cause whenever it runs; `false` means only while it is busy.
If `install.sh` finds a `causes.local.json` next to it, it installs that file
as `/etc/why-slow/causes.json`.

## Limits

Disk use per app is only visible for your own account's processes; the rest
appears as one "System or other accounts" row. Per-app disk rates are averaged
over 20 seconds, because writes reach the disk after a delay.

## License

MIT. See [LICENSE](LICENSE).
