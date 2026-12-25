#!/usr/bin/env python3
"""Development aid: opens the window with made-up readings and saves a PNG.

    python3 tools/preview.py ok|busy|slow OUT.png [--dark|--light] [--width N]
                             [--sort cpu|mem|disk] [--help-dialog]
"""
import argparse
import os
import random
import sys
import warnings

os.environ["WHY_SLOW_NO_LOCAL_CAUSES"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import why_slow as w  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("state", choices=("ok", "busy", "slow"))
ap.add_argument("out")
ap.add_argument("--dark", action="store_true")
ap.add_argument("--light", action="store_true")
ap.add_argument("--width", type=int)
ap.add_argument("--sort", choices=("cpu", "mem", "disk"))
ap.add_argument("--help-dialog", action="store_true")
opt = ap.parse_args()
random.seed(4)
warnings.simplefilter("ignore", DeprecationWarning)   # lookup_color, only used here
MB, GB = 1024 ** 2, 1024 ** 3


def app(name, cpu, disk, mem, procs=1, known=None):
    return dict(name=name, cpu=cpu, disk=disk, disk_hidden=False, mem=mem, swap=0,
                procs=procs, approx=False, known=known, waiting=0)


def snap(cpu, mem, io):
    backup = "Déjà Dup backup"
    apps = [app("Firefox", 9, 0.4 * MB, 3.1 * GB, 14), app("Files", 1, 0, 160 * MB),
            app("Text Editor", 2, 0, 210 * MB), app("Calculator", 0.6, 0, 60 * MB),
            app(w.KERNEL, 1.2, None, 0), app("Terminal", 3, 0.2 * MB, 120 * MB, 3),
            app("Settings", 1, 0, 140 * MB), app("Music", 2, 0.3 * MB, 300 * MB)]
    if io >= w.BUSY_AT:
        apps.append(app(backup, 6, 84 * MB, 240 * MB, 3, backup))
        apps.append(app(w.UNSEEN_DISK, None, 7 * MB, 0, 0))
    return dict(pressure={r: dict(avg10=v, avg60=v, avg300=v) for r, v in
                          (("cpu", cpu), ("memory", mem), ("io", io))},
                mem=dict(total=32 * GB, used=13 * GB, available=19 * GB,
                         swap_total=8 * GB, swap_used=0.4 * GB),
                rates=True, cpu_used=24.0, disk_read=12.0 * MB if io > 5 else 0.1 * MB,
                disk_write=79.0 * MB if io > 5 else 0.6 * MB,
                swap_in=0.0, swap_out=0.0, net_down=1.6 * MB,
                net_up=0.05 * MB, apps=apps)


LAST = {"ok": (1.4, 0.0, 0.8), "busy": (3.0, 0.0, 12.0), "slow": (7.0, 1.0, 38.0)}[opt.state]


class FakeSampler:
    def sample(self):
        return snap(*LAST)


w.Sampler = FakeSampler
w.NCPU = 8

import gi  # noqa: E402
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Graphene, Gtk  # noqa: E402


class SizedWindow(Adw.ApplicationWindow):
    def __init__(self, **props):
        if opt.width:
            props["default_width"] = opt.width
        super().__init__(**props)


Adw.ApplicationWindow = SizedWindow


def prepare():
    tops = Gtk.Window.get_toplevels()
    if not tops.get_n_items():
        return True
    win = tops.get_item(0)
    if opt.dark or opt.light:
        Adw.StyleManager.get_default().set_color_scheme(
            Adw.ColorScheme.FORCE_DARK if opt.dark else Adw.ColorScheme.FORCE_LIGHT)
    win.episodes = w.EpisodeLog()   # forget readings made with the real clock
    clock, real = [w.time.time() - 900], w.time.time
    w.time.time = lambda: clock[0]
    for i in range(98):
        clock[0] += 9
        bump = 30 if 20 < i < 32 else 0
        ease = min(1, max(0, (i - 80) / 12))
        win._apply(snap(*(max(0, (0.6 + ease * (v - 0.6)) * random.uniform(0.75, 1.2)
                               + (bump if j == 2 else 0)) for j, v in enumerate(LAST))), None)
    win._apply(snap(*LAST), None)
    w.time.time = real
    if opt.sort:
        win._choose(opt.sort)
    if opt.help_dialog:
        win.activate_action("win.help", None)
    GLib.timeout_add(1800, save, win)
    return False


def save(win):
    # The whole page, also the part below the fold; dialogs belong to the window.
    target = win if opt.help_dialog else win.page
    paint = Gtk.WidgetPaintable.new(target)
    ww, wh = target.get_width(), target.get_height()
    shot = Gtk.Snapshot()
    if target is not win:
        found, bg = win.get_style_context().lookup_color("window_bg_color")
        rect = Graphene.Rect()
        pad = 20
        rect.init(0, 0, ww + 2 * pad, wh + 2 * pad)
        shot.append_color(bg, rect)
        offset = Graphene.Point()
        offset.init(pad, pad)
        shot.translate(offset)
    paint.snapshot(shot, ww, wh)
    win.get_native().get_renderer().render_texture(shot.to_node(), None).save_to_png(opt.out)
    print(opt.out, ww, wh)
    win.destroy()   # close() would only close an open dialog
    return False


GLib.timeout_add(300, prepare)
w.run_gui()
