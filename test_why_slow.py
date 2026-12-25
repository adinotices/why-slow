import os
import unittest

os.environ["WHY_SLOW_NO_LOCAL_CAUSES"] = "1"  # ignore this machine's causes.json
import why_slow as w  # noqa: E402

# Tests must not depend on the causes.json files of the machine they run on.
w.KNOWN_CAUSES[:] = [k for k in w.KNOWN_CAUSES if k["label"] in {
    "Déjà Dup backup", "System updates", "File index update", "Disk trim",
    "Test run (pytest / vitest)"}]
w.add_causes([
    {"label": "Déjà Dup backup", "units": ["backup-at-night.service"]},
    {"label": "Screen reader (OCR)", "res": ["cpu"], "job": False,
     "units": ["ocr.service"], "comms": ["tesseract"],
     "tip": "It settles down on its own."},
])
w._KNOWN_BY_LABEL.clear()
w._KNOWN_BY_LABEL.update({k["label"]: k for k in w.KNOWN_CAUSES})


def app(name, cpu=None, disk=None, mem=0, known=None, hidden=False, waiting=0):
    return dict(name=name, cpu=cpu, disk=disk, disk_hidden=hidden, mem=mem,
                swap=0, procs=1, approx=False, known=known, waiting=waiting)


def psi(cpu=0, mem=0, io=0, io300=None):
    def one(v, v300=None):
        return {"avg10": v, "avg60": v, "avg300": v if v300 is None else v300}
    return {"cpu": one(cpu), "memory": one(mem), "io": one(io, io300)}


class Pressure(unittest.TestCase):
    def test_parse(self):
        t = ("some avg10=2.91 avg60=31.83 avg300=21.70 total=1\n"
             "full avg10=2.81 avg60=30.86 avg300=20.92 total=1\n")
        self.assertEqual(w.parse_pressure(t),
                         {"avg10": 2.91, "avg60": 31.83, "avg300": 21.70})

    def test_levels(self):
        self.assertEqual(w.level(1), "ok")
        self.assertEqual(w.level(5), "busy")
        self.assertEqual(w.level(25), "slow")
        self.assertEqual(w.level(None), "unknown")


class Stat(unittest.TestCase):
    def test_parse_stat_with_spaces_and_parens(self):
        rest = "D 1 1 1 0 -1 4194560 " + " ".join(["0"] * 4) + " 100 50 " + \
            " ".join(["0"] * 6) + " 12345 " + " ".join(["0"] * 30)
        comm, state, ticks, start, kthread = w.parse_stat(f"42 (a (b) c) {rest}")
        self.assertEqual((comm, state, ticks, start, kthread),
                         ("a (b) c", "D", 150, 12345, False))

    def test_kernel_thread_flag(self):
        rest = "S 2 0 0 0 -1 2129984 " + " ".join(["0"] * 40)
        self.assertTrue(w.parse_stat(f"7 (kworker/0:1) {rest}")[4])


class Naming(unittest.TestCase):
    def test_known_by_unit(self):
        line = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/backup-at-night.service"
        self.assertEqual(w.app_name("/usr/bin/gpg", line, "gpg", ["/usr/bin/gpg"]),
                         ("Déjà Dup backup", "Déjà Dup backup"))

    def test_known_by_cmdline(self):
        name, known = w.app_name("/x/.venv/bin/python", "0::/run-u1.scope",
                                 "python", ["/x/.venv/bin/python", "-m", "pytest", "-q"])
        self.assertEqual(known, "Test run (pytest / vitest)")
        _, known = w.app_name("node", "0::/x.scope", "node",
                              ["node", "/r/node_modules/vitest/vitest.mjs", "run"])
        self.assertEqual(known, "Test run (pytest / vitest)")

    def test_word_in_argument_is_not_a_test_run(self):
        for args in (["vim", "notes/pytest-tips.md"], ["bash", "-c", "pytest"],
                     ["grep", "-r", "vitest"]):
            self.assertIsNone(w.app_name(args[0], "0::/x.scope", args[0], args)[1], args)

    def test_interpreter_gets_service_name(self):
        name, _ = w.app_name("/usr/bin/python3", "0::/system.slice/foo-bar.service",
                             "python3", ["/usr/bin/python3", "/opt/x.py"])
        self.assertEqual(name, "foo-bar (python3)")

    def test_service_from_cgroup(self):
        self.assertEqual(w.service_from_cgroup("0::/system.slice/cron.service"), "cron.service")
        self.assertIsNone(w.service_from_cgroup("0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-x@y.service"))
        self.assertIsNone(w.service_from_cgroup("0::/init.scope"))


class Verdict(unittest.TestCase):
    def test_fine(self):
        self.assertEqual(w.verdict(psi(), [])[0],
                         "Nothing is holding things up right now.")

    def test_recently(self):
        head, worst, _ = w.verdict(psi(io=1, io300=20), [])
        self.assertIsNone(worst)
        self.assertIn("disk was busy", head)

    def test_backup_named(self):
        apps = [app("Browser", disk=1e6), app("Déjà Dup backup", disk=5e6, known="Déjà Dup backup")]
        head, worst, who = w.verdict(psi(io=30), apps)
        self.assertEqual((worst, who), ("io", "Déjà Dup backup"))

    def test_idle_job_not_blamed(self):
        apps = [app("Browser", disk=4e6, cpu=2), app("Déjà Dup backup", cpu=0, disk=0, known="Déjà Dup backup")]
        self.assertEqual(w.verdict(psi(io=30), apps)[2], "Browser")

    def test_job_waiting_on_disk_blamed(self):
        t = "Test run (pytest / vitest)"
        apps = [app(w.UNSEEN_DISK, disk=3e6), app(t, cpu=0.5, disk=50e3, known=t, waiting=1)]
        self.assertEqual(w.verdict(psi(io=20), apps)[2], t)

    def test_hidden_system_disk(self):
        apps = [app(w.UNSEEN_DISK, disk=9e6), app("Browser", disk=1e5)]
        self.assertEqual(w.verdict(psi(io=30), apps)[2],
                         "something run by the system or another account")

    def test_always_on_cause_only_when_busy(self):
        ocr = "Screen reader (OCR)"
        apps = [app("Browser", cpu=40), app(ocr, cpu=2, known=ocr, hidden=True)]
        self.assertEqual(w.verdict(psi(cpu=30), apps)[2], "Browser")
        apps = [app("Browser", cpu=10), app(ocr, cpu=60, known=ocr, hidden=True)]
        self.assertEqual(w.verdict(psi(cpu=30), apps)[2], ocr)

    def test_visible_idle_job_loses_to_busy_app(self):
        t = "Test run (pytest / vitest)"
        apps = [app("Browser", disk=50e6), app(t, cpu=3, disk=0.0, known=t)]
        self.assertEqual(w.verdict(psi(io=30), apps)[2], "Browser")

    def test_wording_by_level(self):
        self.assertTrue(w.verdict(psi(io=10), [])[0].startswith("A bit slow because the disk"))
        self.assertTrue(w.verdict(psi(io=30), [])[0].startswith("Slow because the disk"))
        self.assertIn("Also, the processor is busy",
                      w.verdict(psi(io=40, cpu=25), [])[0])

    def test_red_other_resource_makes_it_slow(self):
        head, worst, _ = w.verdict(psi(io=40, mem=6), [], swapping=True)
        self.assertEqual(worst, "memory")
        self.assertTrue(head.startswith("Slow because memory"), head)
        self.assertIn("Also, the disk is busy", head)

    def test_vitest_worker(self):
        args = ["/usr/bin/node", "/r/node_modules/vitest/dist/workers/forks.js"]
        self.assertEqual(w.app_name(args[0], "0::/x.scope", "node", args)[1],
                         "Test run (pytest / vitest)")

    def test_swapping_blames_memory(self):
        self.assertEqual(w.verdict(psi(io=30, mem=8), [], swapping=True)[1], "memory")
        self.assertEqual(w.verdict(psi(io=30, mem=8), [], swapping=False)[1], "io")

    def test_short_lived_cpu(self):
        apps = [app("Browser", cpu=5)]
        w.add_unseen_cpu(apps, 60)
        self.assertEqual(w.verdict(psi(cpu=30), apps)[2],
                         "programs that start and stop quickly (a build or install?)")

    def test_steady_culprit(self):
        recent = [("io", "A"), ("io", "B"), ("io", "A"), ("io", "B")]
        self.assertEqual(w.steady_culprit(recent, "io", "B"), "B")
        recent = [("io", "A"), ("io", "A"), ("io", "B")]
        self.assertEqual(w.steady_culprit(recent, "io", "B"), "A")


class Grouping(unittest.TestCase):
    def test_rates_and_unseen(self):
        prev = {("1", 5): dict(name="A", known=None, ticks=0, io=0, ram=10, swap=0,
                               exact=True, waiting=False)}
        cur = {("1", 5): dict(name="A", known=None, ticks=w.CLK_TCK * w.NCPU, io=2_000_000,
                              ram=10, swap=0, exact=True, waiting=False),
               ("2", 9): dict(name="B", known=None, ticks=0, io=None, ram=5, swap=0,
                              exact=False, waiting=True)}
        apps = {a["name"]: a for a in w.group_apps(cur, prev, 1.0)}
        self.assertAlmostEqual(apps["A"]["cpu"], 100.0)
        self.assertEqual(apps["A"]["disk"], 2_000_000)
        self.assertTrue(apps["B"]["disk_hidden"])
        self.assertEqual(apps["B"]["waiting"], 1)
        lst = list(apps.values())
        w.add_unseen_disk(lst, 5_000_000)
        self.assertEqual(lst[-1]["name"], w.UNSEEN_DISK)
        self.assertEqual(lst[-1]["disk"], 3_000_000)

    def test_pid_reuse_not_counted_as_huge_cpu(self):
        prev = {}
        cur = {("1", 7): dict(name="A", known=None, ticks=10**7, io=None, ram=1,
                              swap=0, exact=True, waiting=False)}
        self.assertEqual(w.group_apps(cur, prev, 1.0)[0]["cpu"], 0.0)


class SamplerBaselines(unittest.TestCase):
    def _run(self, readings):
        """readings: list of (t, uptime, procs); returns last snapshot's apps."""
        it = iter(readings)
        orig = (w.time.monotonic, w.read_uptime, w.scan_processes, w.read_cpu_times,
                w.read_disk_bytes, w.read_swap_pages, w.read_pressure,
                w.memory_summary, w.physical_disks, w.read_net_bytes)
        state = {}

        def nxt():
            state["cur"] = next(it)
            return state["cur"][0]
        w.time.monotonic = nxt
        w.read_uptime = lambda: state["cur"][1]
        w.scan_processes = lambda: state["cur"][2]
        w.read_cpu_times = lambda: (0, 1)
        w.read_disk_bytes = lambda d: (0, 0)
        w.read_swap_pages = lambda: (0, 0)
        w.read_pressure = lambda: {r: None for r in w.RESOURCES}
        w.memory_summary = lambda: dict(total=1, used=0, available=1,
                                         swap_total=0, swap_used=0)
        w.physical_disks = lambda: []
        w.read_net_bytes = lambda: {}
        try:
            sm = w.Sampler()
            snap = None
            for _ in readings:
                snap = sm.sample()
            return {a["name"]: a for a in snap["apps"]}
        finally:
            (w.time.monotonic, w.read_uptime, w.scan_processes, w.read_cpu_times,
             w.read_disk_bytes, w.read_swap_pages, w.read_pressure,
             w.memory_summary, w.physical_disks, w.read_net_bytes) = orig

    @staticmethod
    def proc(name, io):
        return dict(name=name, known=None, ticks=0, io=io, ram=1, swap=0,
                    exact=True, waiting=False)

    def test_new_process_keeps_full_window(self):
        new = ("9", int(1005 * w.CLK_TCK))     # started at 1005 s
        r = [(0.0, 1000.0, {}),
             (3.0, 1003.0, {}),
             (6.0, 1006.0, {new: self.proc("N", 600_000)}),
             (9.0, 1009.0, {new: self.proc("N", 600_000)})]
        self.assertAlmostEqual(self._run(r)["N"]["disk"], 600_000 / 9.0)

    def test_window_emptied_by_long_gap_falls_back_to_prev(self):
        old = ("1", 10 * w.CLK_TCK)
        r = [(0.0, 1000.0, {old: self.proc("A", 0)}),
             (60.0, 1060.0, {old: self.proc("A", 6_000_000)})]
        self.assertAlmostEqual(self._run(r)["A"]["disk"], 100_000)


class LocalCauses(unittest.TestCase):
    def test_bad_entries_skipped_and_merge(self):
        causes = [dict(label="A", res=("io",), job=True, comms={"a"})]
        n = w.add_causes([{"label": "A", "comms": ["b"]}, {"nolabel": 1}, "x",
                          {"label": "B", "res": ["bogus"], "units": "notalist"}],
                         causes)
        self.assertEqual(n, 2)
        self.assertEqual(causes[0]["comms"], {"a", "b"})
        self.assertEqual(causes[1]["res"], ("cpu",))
        self.assertEqual(causes[1]["units"], set())

    def test_res_types(self):
        causes = []
        w.add_causes([{"label": "A", "res": "io"}, {"label": "B", "res": 5},
                      {"label": "C", "res": None}], causes)
        self.assertEqual([c["res"] for c in causes], [("io",), ("cpu",), ("cpu",)])

    def test_not_a_list(self):
        self.assertEqual(w.add_causes({"label": "A"}, []), 0)


class Hero(unittest.TestCase):
    def test_tip_only_for_matching_resource(self):
        d = dict(state="slow", worst="memory", who="Screen reader (OCR)",
                 also=[], recent=None, value=30)
        self.assertEqual(w.hero_text(d)[4], w.GENERIC_TIP["memory"])
        d.update(worst="cpu")
        self.assertEqual(w.hero_text(d)[4], "It settles down on its own.")

    def test_ok_has_tip_line(self):
        self.assertTrue(w.hero_text(w.diagnose(psi(), []))[4])


class Gauge(unittest.TestCase):
    def test_zones_match_levels(self):
        for value, lv in ((0, "ok"), (4.9, "ok"), (5, "busy"), (19.9, "busy"),
                          (20, "slow"), (50, "slow"), (100, "slow")):
            zone = min(2, int(w.gauge_position(value) * 3 + 1e-9))
            self.assertEqual(("ok", "busy", "slow")[zone], lv, value)
        self.assertEqual((w.gauge_position(0), w.gauge_position(99)), (0.0, 1.0))


class Internet(unittest.TestCase):
    def setUp(self):
        self.orig = (w.SPEED_WARMUP, w.SPEED_SECONDS)
        w.SPEED_WARMUP, w.SPEED_SECONDS = 0.05, 0.3

    def tearDown(self):
        w.SPEED_WARMUP, w.SPEED_SECONDS = self.orig

    def test_rates_skip_new_and_reset_interfaces(self):
        prev = {"wifi": (1000, 100), "usb": (5000, 5000)}
        cur = {"wifi": (4000, 400), "usb": (0, 0), "new": (9999, 9999)}
        self.assertEqual(w.net_rates(cur, prev, 3), (1000, 100))
        self.assertEqual(w.net_rates({}, prev, 3), (None, None))

    def test_megabits(self):
        self.assertEqual([w.megabits(n) for n in (0, 125_000, 1_250_000, 12_500_000)],
                         ["0.0", "1.0", "10", "100"])

    def test_speed_adds_up_the_streams(self):
        def request(_kind, stop, add):
            stop.wait(0.01)
            add(1000)
        speed = w.measure_speed("down", request)
        self.assertGreater(speed, 50_000)
        self.assertLessEqual(speed, 1000 / 0.01 * w.SPEED_STREAMS * 1.2)

    def test_refusal_and_silence_are_errors(self):
        def refuse(*_):
            raise w.SpeedTestError("429")

        def offline(*_):
            raise OSError("unreachable")
        with self.assertRaises(w.SpeedTestError):
            w.measure_speed("down", refuse)
        with self.assertRaisesRegex(OSError, "Are you online"):
            w.measure_speed("up", offline)

    def test_one_refused_stream_keeps_the_result(self):
        first = []

        def request(_kind, stop, add):
            if not first:
                first.append(1)
                raise w.SpeedTestError("429")
            stop.wait(0.01)
            add(1000)
        self.assertGreater(w.measure_speed("down", request), 0)


class Human(unittest.TestCase):
    def test_short_figures(self):
        self.assertEqual([w.human(n) for n in (512, 7 * 1024**2, 79.4 * 1024**2,
                                               19 * 1024**3)],
                         ["512 B", "7.0 MB", "79 MB", "19.0 GB"])


class Episodes(unittest.TestCase):
    def test_brief_dips_dropped_and_repeats_merged(self):
        log = w.EpisodeLog()
        log.note(0, "io", "A", 6)
        log.note(3, None, None, 0)          # 3 s at 6 %: dropped
        self.assertEqual(log.past(), [])
        for t in range(10, 40, 3):
            log.note(t, "io", "A", 25)
        log.note(40, None, None, 0)
        log.note(70, "io", "A", 25)          # same cause 30 s later: merged
        log.note(73, None, None, 0)
        past = log.past()
        self.assertEqual(len(past), 1)
        self.assertEqual((past[0]["start"], past[0]["end"]), (10, 70))


class EpisodeCauses(unittest.TestCase):
    def test_flipping_cause_is_one_entry(self):
        log = w.EpisodeLog()
        for i, who in enumerate(["A", "B", "A", "A", "B", "A"]):
            log.note(i * 3, "io", who, 25)
        log.note(20, None, None, 0)
        past = log.past()
        self.assertEqual(len(past), 1)
        self.assertEqual(past[0]["who"], "A")


class DiskWindow(unittest.TestCase):
    def test_process_missed_by_old_reading_is_not_counted_whole(self):
        # started at 10 s after boot; the readings were at 100 s and 117 s
        key = ("1", 10 * w.CLK_TCK)
        cur = {key: dict(name="Editor", known=None, ticks=500, io=7_000_000_000,
                         ram=1, swap=0, exact=True, waiting=False)}
        prev = {key: dict(cur[key], io=6_999_000_000, ticks=490)}
        a = w.group_apps(cur, prev, 3.0, {}, 20.0, 117.0, 100.0)[0]
        self.assertIsNone(a["disk"])
        self.assertGreater(a["cpu"], 0)

    def test_new_process_counts_full_io_over_window(self):
        old = {}
        prev = {("1", 5): dict(name="A", known=None, ticks=0, io=1_000_000, ram=1,
                               swap=0, exact=True, waiting=False)}
        cur = {("1", 5): dict(name="A", known=None, ticks=0, io=4_000_000, ram=1,
                              swap=0, exact=True, waiting=False)}
        a = w.group_apps(cur, prev, 3.0, old, 20.0)[0]
        self.assertEqual(a["disk"], 200_000)


if __name__ == "__main__":
    unittest.main()
