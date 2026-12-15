import subprocess
import tempfile
import unittest
from pathlib import Path

import linux_laptop_kit as lt

HOT = dict(on_mains=True, profile="balanced", temp_c=92.0, busy=0.10)
CALM = dict(on_mains=True, profile="balanced", temp_c=60.0, busy=0.05)


def reading(**overrides) -> lt.Reading:
    return lt.Reading(**{**HOT, **overrides})


def run_policy(policy: lt.PerfPolicy, samples: list[tuple[float, lt.Reading]]) -> list[tuple[float, lt.Decision]]:
    return [(t, d) for t, r in samples if (d := policy.decide(r, t)) is not lt.Decision.STAY]


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = lt.PerfPolicy(lt.Thresholds(rise_s=20, calm_s=180, backoff_s=1800))

    def test_holds_once_heat_has_lasted_the_rise_time(self):
        decisions = run_policy(self.policy, [(t, reading()) for t in range(0, 30, 2)])
        self.assertEqual(decisions, [(20, lt.Decision.HOLD)])

    def test_one_cool_reading_in_a_hot_spell_does_not_restart_the_count(self):
        samples = [(t, reading()) for t in range(0, 12, 2)] + [(12, reading(**CALM))]
        samples += [(t, reading()) for t in range(14, 40, 2)]
        self.assertEqual(run_policy(self.policy, samples), [(20, lt.Decision.HOLD)])

    def test_brief_dips_in_a_hot_spell_do_not_restart_the_rise_count(self):
        samples = [(t, reading(temp_c=80.0) if t % 6 == 0 else reading()) for t in range(2, 40, 2)]
        self.assertEqual(run_policy(self.policy, samples), [(22, lt.Decision.HOLD)])

    def test_a_single_hot_reading_in_a_cool_spell_does_not_hold(self):
        samples = [(t, reading(temp_c=100.0) if t == 30 else reading(**CALM)) for t in range(0, 60, 2)]
        self.assertEqual(run_policy(self.policy, samples), [])

    def test_a_long_cool_spell_before_a_build_does_not_delay_the_switch_up(self):
        samples = [(t, reading(**CALM)) for t in range(0, 300, 2)] + [(t, reading()) for t in range(300, 340, 2)]
        # At 314 s the last 20 s hold eight 92 °C readings and two 60 °C ones: 85.6 °C on average.
        self.assertEqual(run_policy(self.policy, samples), [(314, lt.Decision.HOLD)])

    def test_busy_cpu_alone_holds_even_when_cool(self):
        samples = [(t, reading(temp_c=60.0, busy=0.6)) for t in range(0, 22, 2)]
        self.assertEqual(run_policy(self.policy, samples), [(20, lt.Decision.HOLD)])

    def test_never_holds_on_battery(self):
        samples = [(t, reading(on_mains=False)) for t in range(0, 100, 2)]
        self.assertEqual(run_policy(self.policy, samples), [])

    def test_leaves_a_mode_the_user_picked_alone(self):
        for profile in ("power-saver", "performance"):
            samples = [(t, reading(profile=profile)) for t in range(0, 100, 2)]
            self.assertEqual(run_policy(lt.PerfPolicy(), samples), [], profile)

    def test_hands_back_after_calm_lasts_the_calm_time(self):
        samples = [(t, reading()) for t in range(0, 22, 2)]
        samples += [(t, reading(**CALM)) for t in range(22, 210, 2)]
        self.assertEqual(run_policy(self.policy, samples),
                         [(20, lt.Decision.HOLD), (200, lt.Decision.RELEASE)])

    def test_short_spikes_in_a_calm_spell_do_not_restart_the_calm_count(self):
        samples = [(t, reading()) for t in range(0, 22, 2)]
        samples += [(t, reading(temp_c=80.0) if t % 60 == 0 else reading(**CALM)) for t in range(22, 260, 2)]
        self.assertEqual(run_policy(self.policy, samples),
                         [(20, lt.Decision.HOLD), (200, lt.Decision.RELEASE)])

    def test_keeps_holding_while_the_calm_spell_averages_hot(self):
        samples = [(t, reading()) for t in range(0, 22, 2)]
        samples += [(t, reading() if t % 4 == 0 else reading(**CALM)) for t in range(22, 400, 2)]
        self.assertEqual(run_policy(self.policy, samples), [(20, lt.Decision.HOLD)])

    def test_hands_back_at_once_when_unplugged(self):
        samples = [(t, reading()) for t in range(0, 22, 2)] + [(22, reading(on_mains=False))]
        self.assertEqual(run_policy(self.policy, samples),
                         [(20, lt.Decision.HOLD), (22, lt.Decision.RELEASE)])

    def test_after_someone_else_changes_the_mode_it_waits_out_the_backoff(self):
        run_policy(self.policy, [(t, reading()) for t in range(0, 22, 2)])
        self.policy.hold_lost(now=100)
        samples = [(t, reading()) for t in range(100, 1950, 10)]
        self.assertEqual(run_policy(self.policy, samples), [(1920, lt.Decision.HOLD)])


class CpuTests(unittest.TestCase):
    def test_busy_fraction_counts_iowait_as_idle(self):
        before = lt.parse_cpu_times("cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3")
        after = lt.parse_cpu_times("cpu  200 0 200 1300 300 0 0 0 0 0\ncpu0 1 2 3")
        self.assertAlmostEqual(lt.busy_fraction(before, after), 0.2)


class FakeTree:
    """A temporary home, /etc, /sys and /proc with the files the tool reads."""

    def __init__(self, root: Path):
        self.paths = lt.Paths(home=root / "home", etc=root / "etc", sys=root / "sys", proc=root / "proc")
        for folder in ("sysctl.d", "tmpfiles.d", "modules-load.d"):
            (self.paths.etc / folder).mkdir(parents=True)
        self.write(self.paths.swappiness, "60\n")
        self.write(self.paths.zswap_param("enabled"), "N\n")
        self.write(self.paths.zswap_param("compressor"), "lzo\n")
        self.root_dev = self.add_disk("nvme1n1", partition="nvme1n1p3", dev="259:8")

    def add_disk(self, disk: str, partition: str, dev: str) -> tuple[int, int]:
        """A disk in sysfs whose partition is the block device at major:minor `dev`."""
        part = self.paths.sys / "devices/pci0000:00/nvme" / disk / partition
        self.write(part / "partition", "3\n")
        self.write(self.paths.sys / "block" / disk / "queue/scheduler", "[none] mq-deadline\n")
        link = self.paths.sys / "dev/block" / dev
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(part)
        major, minor = dev.split(":")
        return int(major), int(minor)

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class RecordingRunner:
    def __init__(self):
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, input=None, **_):
        self.calls.append((argv, input))
        return subprocess.CompletedProcess(argv, 0)


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tree = FakeTree(Path(self._tmp.name))
        self.paths = self.tree.paths
        self.runner = RecordingRunner()
        self.lines: list[str] = []

    def tearDown(self):
        self._tmp.cleanup()

    def executor(self, dry_run: bool) -> lt.Executor:
        return lt.Executor(dry_run, out=self.lines.append, runner=self.runner)

    def features(self):
        serials = {"nvme1n1": "KINGSTON_SNV2S1000G_SERIAL_1"}
        return lt.all_features(self.paths, root_dev=self.tree.root_dev, serial_of=serials.get)

    def change(self, names, enable, dry_run=False):
        features = lt.select_features(names, self.features())
        lt.change(self.paths, features, enable, dry_run, self.executor(dry_run))

    def test_dry_run_enable_changes_nothing_and_prints_every_step(self):
        self.change(["all"], enable=True, dry_run=True)
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.paths.unit.exists())
        self.assertFalse(self.paths.state.exists())
        self.assertIn("  would run sudo sysctl -q -w vm.swappiness=10", self.lines)
        self.assertTrue(any(line.startswith("  would write") and "zswap" in line for line in self.lines))

    def test_disable_puts_back_the_swappiness_found_before_enable(self):
        self.change(["swappiness"], enable=True)
        self.tree.write(self.paths.sysctl_conf, "vm.swappiness = 10\n")  # what sudo tee wrote
        self.tree.write(self.paths.swappiness, "10\n")
        self.change(["swappiness"], enable=False)
        self.assertIn((["sudo", "sysctl", "-q", "-w", "vm.swappiness=60"], None), self.runner.calls)
        self.assertIn((["sudo", "rm", "-f", str(self.paths.sysctl_conf)], None), self.runner.calls)
        self.assertFalse(self.paths.state.exists())

    def test_disable_without_a_recorded_value_leaves_swappiness_alone(self):
        self.change(["swappiness"], enable=False)
        self.assertEqual(self.runner.calls, [])
        self.assertIn("  note: no value recorded before enable; swappiness left as it is now", self.lines)

    def test_zswap_enable_sets_the_compressor_before_switching_on(self):
        self.change(["zswap"], enable=True)
        writes = [(argv[-1], text) for argv, text in self.runner.calls if argv[:2] == ["sudo", "tee"]]
        sysfs = [w for w in writes if "/module/zswap/" in w[0]]
        self.assertEqual(sysfs, [(str(self.paths.zswap_param("compressor")), "zstd"),
                                 (str(self.paths.zswap_param("enabled")), "Y")])

    def test_zswap_disable_restores_the_original_switch_and_compressor(self):
        self.change(["zswap"], enable=True)
        self.tree.write(self.paths.tmpfiles_conf, "w- ...\n")
        self.runner.calls.clear()
        self.change(["zswap"], enable=False)
        sysfs = [(argv[-1], text) for argv, text in self.runner.calls if argv[:2] == ["sudo", "tee"]]
        self.assertEqual(sysfs, [(str(self.paths.zswap_param("enabled")), "N"),
                                 (str(self.paths.zswap_param("compressor")), "lzo")])

    def test_enabling_twice_keeps_the_first_recorded_original(self):
        self.change(["swappiness"], enable=True)
        self.tree.write(self.paths.swappiness, "10\n")
        self.change(["swappiness"], enable=True)
        self.assertEqual(lt.State(self.paths.state).original("swappiness"), "60")

    def test_watcher_service_runs_the_installed_copy(self):
        self.change(["watcher"], enable=True)
        self.assertTrue(self.paths.installed_script.exists())
        self.assertIn(f"ExecStart=/usr/bin/python3 -I {self.paths.installed_script} watch",
                      self.paths.unit.read_text())
        self.assertIn((["systemctl", "--user", "enable", lt.UNIT_NAME], None), self.runner.calls)

    def test_disabling_a_watcher_that_is_off_runs_nothing(self):
        self.change(["watcher"], enable=False)
        self.assertEqual(self.runner.calls, [])

    def test_revert_removes_every_file_the_tool_made(self):
        self.change(["watcher", "swappiness"], enable=True)
        lt.cmd_revert(self.paths, dry_run=False, executor=self.executor(False))
        for path in (self.paths.unit, self.paths.installed_script, self.paths.install_dir, self.paths.state):
            self.assertFalse(path.exists(), path)

    def tee_writes(self):
        return [(argv[-1], text) for argv, text in self.runner.calls if argv[:2] == ["sudo", "tee"]]

    def test_disk_priority_rule_names_the_system_disk_by_serial_not_by_its_kernel_name(self):
        self.change(["disk-priority"], enable=True)
        rule = dict(self.tee_writes())[str(self.paths.udev_rule)]
        self.assertIn('ENV{ID_SERIAL}=="KINGSTON_SNV2S1000G_SERIAL_1"', rule)
        self.assertIn('ATTR{queue/scheduler}="bfq"', rule)
        self.assertNotIn("nvme1n1", rule)

    def test_disk_priority_switches_the_system_disk_to_bfq_now(self):
        self.change(["disk-priority"], enable=True)
        scheduler = str(self.paths.sys / "block/nvme1n1/queue/scheduler")
        self.assertIn((scheduler, "bfq"), self.tee_writes())

    def test_disk_priority_disable_restores_the_scheduler_found_before_enable(self):
        self.change(["disk-priority"], enable=True)
        self.tree.write(self.paths.udev_rule, "rule\n")
        self.runner.calls.clear()
        self.change(["disk-priority"], enable=False)
        self.assertEqual(self.tee_writes(), [(str(self.paths.sys / "block/nvme1n1/queue/scheduler"), "none")])
        self.assertIn((["sudo", "rm", "-f", str(self.paths.udev_rule)], None), self.runner.calls)

    def test_system_disk_is_found_under_an_encrypted_root(self):
        self.tree.add_disk("nvme0n1", partition="nvme0n1p2", dev="259:2")
        dm = self.paths.sys / "devices/virtual/block/dm-0"
        (dm / "slaves").mkdir(parents=True)
        (dm / "slaves/nvme0n1p2").symlink_to(self.paths.sys / "devices/pci0000:00/nvme/nvme0n1/nvme0n1p2")
        (self.paths.sys / "dev/block/252:0").symlink_to(dm)
        self.assertEqual(lt.system_disk(self.paths, (252, 0)), "nvme0n1")

    def test_disk_priority_without_a_known_disk_changes_nothing(self):
        features = lt.all_features(self.paths, root_dev=(8, 99), serial_of=lambda disk: None)
        lt.change(self.paths, lt.select_features(["disk-priority"], features), True, False, self.executor(False))
        self.assertEqual(self.runner.calls, [])
        self.assertTrue(any("could not find" in line for line in self.lines))

    def test_unknown_feature_is_refused(self):
        with self.assertRaises(SystemExit):
            lt.select_features(["turbo"], lt.all_features(self.paths))


class FakeProfiles:
    def __init__(self):
        self.held = False
        self.mode = "balanced"

    def active_profile(self):
        return self.mode

    def our_hold_alive(self):
        return self.held

    def hold_performance(self, reason):
        self.held, self.mode = True, "performance"
        return 7

    def release(self, cookie):
        self.held, self.mode = False, "balanced"


class FakeSensors:
    def __init__(self):
        self.temp, self._idle, self._total = 92.0, 0, 0

    def cpu_times(self):
        self._idle, self._total = self._idle + 90, self._total + 100
        return lt.CpuTimes(self._idle, self._total)

    def on_mains(self):
        return True

    def package_temp_c(self):
        return self.temp


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.log: list[str] = []
        self.profiles = FakeProfiles()
        self.watcher = lt.Watcher(FakeSensors(), self.profiles, lt.PerfPolicy(lt.Thresholds(rise_s=4)),
                                  dry_run=False, log=self.log.append, clock=lambda: self.now)

    def tick(self, seconds):
        self.now += seconds
        return self.watcher.tick()

    def test_backs_off_when_the_user_changes_the_mode_it_held(self):
        for _ in range(3):
            self.tick(2)
        self.assertTrue(self.profiles.held)
        self.profiles.held, self.profiles.mode = False, "balanced"  # the user picks balanced by hand
        decisions = [self.tick(2) for _ in range(10)]
        self.assertNotIn(lt.Decision.HOLD, decisions)
        self.assertTrue(any("changed by someone else" in line for line in self.log))

    def test_dry_run_holds_nothing(self):
        self.watcher.dry_run = True
        for _ in range(5):
            self.tick(2)
        self.assertFalse(self.profiles.held)
        self.assertTrue(any(line.startswith("would hold performance mode") for line in self.log))

    def test_stopping_hands_the_mode_back(self):
        for _ in range(3):
            self.tick(2)
        self.watcher.close()
        self.assertFalse(self.profiles.held)


if __name__ == "__main__":
    unittest.main()
