#!/usr/bin/python3
"""linux-laptop-kit: set up a Linux laptop (made on Ubuntu) to stay cool and responsive under load.

Features, each enabled or disabled on its own:
  watcher     hold the laptop's performance power mode while the CPU is hot or busy,
              on mains power only, and hand it back once things calm down
  zswap       keep swapped-out memory compressed in RAM (zstd) before it reaches the disk
  swappiness  push app memory out to swap less eagerly (vm.swappiness 10)
  disk-priority
              the BFQ scheduler on the system disk, so the desktop waits less behind
              background writes such as builds

Commands:
  status                 what is on, and the live values behind it
  check [FEATURE...]     change nothing: test every prerequisite, print the exact enable
                         and disable steps, and simulate the watcher on live readings
  enable FEATURE...      turn features on (asks per feature when none are named)
  disable FEATURE...     turn features off and restore the values found before enable
  revert                 turn everything off and remove every file this tool made
  monitor                live view of temperature, power mode, swap and disk stalls
  watch                  the watcher loop itself (the background service runs this)

FEATURE is watcher, zswap, swappiness, disk-priority or all. enable, disable, revert and watch take
--dry-run: every step is printed and nothing is changed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

APP_ID = "linux-laptop-kit"
UNIT_NAME = "linux-laptop-kit-watcher.service"
SYSTEM_PYTHON = "/usr/bin/python3"  # the watcher needs the distro's python3-gi bindings
SWAPPINESS = 10
ZSWAP_COMPRESSOR = "zstd"
PPD_NAME = "org.freedesktop.UPower.PowerProfiles"
PPD_PATH = "/org/freedesktop/UPower/PowerProfiles"
HOLD_ACTION = "org.freedesktop.UPower.PowerProfiles.hold-profile"


# ---------------------------------------------------------------- paths and state


@dataclass(frozen=True)
class Paths:
    """Every location the tool reads or writes; tests point them at a temporary tree."""

    home: Path
    etc: Path = Path("/etc")
    sys: Path = Path("/sys")
    proc: Path = Path("/proc")

    @property
    def install_dir(self) -> Path:
        return self.home / ".local/share/linux-laptop-kit"

    @property
    def installed_script(self) -> Path:
        return self.install_dir / "linux_laptop_kit.py"

    @property
    def unit(self) -> Path:
        return self.home / ".config/systemd/user" / UNIT_NAME

    @property
    def state(self) -> Path:
        return self.home / ".local/state/linux-laptop-kit/state.json"

    @property
    def sysctl_conf(self) -> Path:
        return self.etc / "sysctl.d/90-linux-laptop-kit.conf"

    @property
    def tmpfiles_conf(self) -> Path:
        return self.etc / "tmpfiles.d/linux-laptop-kit-zswap.conf"

    @property
    def modules_conf(self) -> Path:
        return self.etc / "modules-load.d/linux-laptop-kit.conf"

    @property
    def udev_rule(self) -> Path:
        # after 60-persistent-storage.rules, which sets the ID_SERIAL the rule matches on
        return self.etc / "udev/rules.d/65-linux-laptop-kit-disk-priority.rules"

    @property
    def bfq_modules_conf(self) -> Path:
        return self.etc / "modules-load.d/linux-laptop-kit-bfq.conf"

    def scheduler(self, disk: str) -> Path:
        return self.sys / "block" / disk / "queue/scheduler"

    def zswap_param(self, name: str) -> Path:
        return self.sys / "module/zswap/parameters" / name

    @property
    def swappiness(self) -> Path:
        return self.proc / "sys/vm/swappiness"


class State:
    """The values found before this tool first changed them, so disable can put them back."""

    def __init__(self, path: Path):
        self.path = path
        self.originals: dict[str, str] = json.loads(path.read_text()) if path.exists() else {}

    def remember(self, key: str, value: str | None) -> None:
        if value is not None:
            self.originals.setdefault(key, value)

    def original(self, key: str) -> str | None:
        return self.originals.get(key)

    def forget(self, *keys: str) -> None:
        for key in keys:
            self.originals.pop(key, None)

    def save(self) -> None:
        if self.originals:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.originals, indent=2) + "\n")
        else:
            self.path.unlink(missing_ok=True)


def read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


# ---------------------------------------------------------------- steps


Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class WriteFile:
    path: Path
    content: str
    root: bool = False

    def describe(self) -> str:
        how = "  (as root)" if self.root else ""
        if self.path.parts[1:2] in (("sys",), ("proc",)):
            return f"write {self.content.strip()!r} to {self.path}{how}"
        shown = self.content.strip().replace("\n", " | ")
        if len(shown) > 70:
            shown = f"{len(self.content.splitlines())} lines"
        return f"write {self.path}  [{shown}]{how}"

    def run(self, runner: Runner) -> None:
        if self.root:
            runner(["sudo", "tee", str(self.path)], input=self.content, text=True,
                   stdout=subprocess.DEVNULL, check=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(self.content)


@dataclass(frozen=True)
class RemoveFile:
    path: Path
    root: bool = False

    def describe(self) -> str:
        return f"remove {self.path}{'  (as root)' if self.root else ''}"

    def run(self, runner: Runner) -> None:
        if self.root:
            runner(["sudo", "rm", "-f", str(self.path)], check=True)
        else:
            self.path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Run:
    argv: tuple[str, ...]
    root: bool = False

    def describe(self) -> str:
        return "run " + " ".join(("sudo",) * self.root + self.argv)

    def run(self, runner: Runner) -> None:
        runner(["sudo"] * self.root + list(self.argv), check=True)


@dataclass(frozen=True)
class Note:
    text: str

    def describe(self) -> str:
        return f"note: {self.text}"

    def run(self, runner: Runner) -> None:
        pass


Step = WriteFile | RemoveFile | Run | Note


class Executor:
    def __init__(self, dry_run: bool, out: Callable[[str], None] = print,
                 runner: Runner = subprocess.run):
        self.dry_run = dry_run
        self.out = out
        self.runner = runner

    def apply(self, steps: list[Step]) -> None:
        if not self.dry_run and any(getattr(s, "root", False) for s in steps):
            self.out("  (sudo asks for your password once)")
        for step in steps:
            would = self.dry_run and not isinstance(step, Note)
            self.out(("  would " if would else "  ") + step.describe())
            if not self.dry_run:
                step.run(self.runner)


# ---------------------------------------------------------------- sensors


@dataclass(frozen=True)
class CpuTimes:
    idle: int
    total: int


def parse_cpu_times(proc_stat: str) -> CpuTimes:
    """The first line of /proc/stat: user nice system idle iowait irq softirq steal ..."""
    fields = [int(v) for v in proc_stat.splitlines()[0].split()[1:9]]
    return CpuTimes(idle=fields[3] + fields[4], total=sum(fields))


def busy_fraction(before: CpuTimes, after: CpuTimes) -> float:
    total = after.total - before.total
    if total <= 0:
        return 0.0
    return 1.0 - (after.idle - before.idle) / total


class Sensors:
    def __init__(self, paths: Paths):
        self.paths = paths

    def cpu_times(self) -> CpuTimes:
        return parse_cpu_times((self.paths.proc / "stat").read_text())

    def _hwmon(self, name: str) -> list[Path]:
        return [h for h in sorted((self.paths.sys / "class/hwmon").glob("hwmon*"))
                if read_text(h / "name") == name]

    def package_temp_c(self) -> float | None:
        for hwmon in self._hwmon("coretemp"):
            for label in sorted(hwmon.glob("temp*_label")):
                if read_text(label) == "Package id 0":
                    value = read_text(label.with_name(label.name.replace("_label", "_input")))
                    return int(value) / 1000 if value else None
        return None

    def fan_rpm(self) -> list[int]:
        values = (read_text(f) for f in sorted((self.paths.sys / "class/hwmon").glob("hwmon*/fan*_input")))
        return [int(v) for v in values if v and v.isdigit()]

    def on_mains(self) -> bool:
        """True on mains power, and on a machine with no mains supply listed (a desktop)."""
        supplies = [p for p in (self.paths.sys / "class/power_supply").glob("*")
                    if read_text(p / "type") == "Mains"]
        return not supplies or any(read_text(p / "online") == "1" for p in supplies)

    def throttle_ms(self) -> int | None:
        """Milliseconds the CPU package spent slowed down by heat since boot."""
        files = (self.paths.sys / "devices/system/cpu").glob("cpu*/thermal_throttle/package_throttle_total_time_ms")
        values = [int(v) for v in (read_text(f) for f in files) if v and v.isdigit()]
        return max(values) if values else None

    def meminfo_kb(self) -> dict[str, int]:
        result = {}
        for line in (self.paths.proc / "meminfo").read_text().splitlines():
            name, _, rest = line.partition(":")
            result[name] = int(rest.split()[0])
        return result

    def pressure(self, resource: str) -> dict[str, float]:
        """avg10 stall percentages from /proc/pressure: {"some": x, "full": y}."""
        result = {}
        text = read_text(self.paths.proc / "pressure" / resource) or ""
        for line in text.splitlines():
            kind, *pairs = line.split()
            result[kind] = float(dict(p.split("=") for p in pairs)["avg10"])
        return result


# ---------------------------------------------------------------- power profiles


class PowerProfiles:
    """power-profiles-daemon on the system bus. A hold lives as long as this process's
    bus connection, so the daemon hands the mode back by itself if the watcher dies."""

    def __init__(self):
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._gio, self._glib = Gio, GLib
        self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def _call(self, interface: str, method: str, signature: str | None, args: tuple):
        params = self._glib.Variant(signature, args) if signature else None
        reply = self._bus.call_sync(PPD_NAME, PPD_PATH, interface, method, params, None,
                                    self._gio.DBusCallFlags.NONE, -1, None)
        return reply.unpack() if reply else ()

    def _get(self, prop: str):
        return self._call("org.freedesktop.DBus.Properties", "Get", "(ss)", (PPD_NAME, prop))[0]

    def active_profile(self) -> str:
        return self._get("ActiveProfile")

    def profiles(self) -> list[str]:
        return [p["Profile"] for p in self._get("Profiles")]

    def holders(self) -> list[str]:
        return [h.get("ApplicationId", "?") for h in self._get("ActiveProfileHolds")]

    def our_hold_alive(self) -> bool:
        return APP_ID in self.holders()

    def hold_performance(self, reason: str) -> int:
        return self._call(PPD_NAME, "HoldProfile", "(sss)", ("performance", reason, APP_ID))[0]

    def release(self, cookie: int) -> None:
        self._call(PPD_NAME, "ReleaseProfile", "(u)", (cookie,))


# ---------------------------------------------------------------- watcher policy


@dataclass(frozen=True)
class Thresholds:
    hot_c: float = 85.0         # an average package temperature at or above this counts as hot
    busy: float = 0.50          # an average share of all CPU threads busy that counts as busy
    rise_s: float = 20.0        # watched at least this long, and hot or busy on average over it, to switch up
    cool_c: float = 75.0        # an average below this, and below idle_busy, counts as calm
    idle_busy: float = 0.20
    calm_s: float = 180.0       # held at least this long, and calm on average over this long, to hand back
    backoff_s: float = 1800.0   # leave the mode alone this long after someone else changes it


@dataclass(frozen=True)
class Reading:
    on_mains: bool
    profile: str
    temp_c: float
    busy: float


class Decision(Enum):
    STAY = "stay"
    HOLD = "hold"
    RELEASE = "release"


class RollingAverage:
    """Readings over the last `span` seconds, so one brief spike or dip does not decide alone."""

    def __init__(self, span: float):
        self.span = span
        self.started = 0.0
        self._readings: deque[tuple[float, float, float]] = deque()  # (time, temp, busy)

    def restart(self, now: float) -> None:
        self.started = now
        self._readings.clear()

    def add(self, now: float, r: Reading) -> None:
        self._readings.append((now, r.temp_c, r.busy))
        while self._readings[0][0] <= now - self.span:
            self._readings.popleft()

    def full(self, now: float) -> bool:
        return now - self.started >= self.span

    def temp(self) -> float:
        return sum(e[1] for e in self._readings) / len(self._readings)

    def busy(self) -> float:
        return sum(e[2] for e in self._readings) / len(self._readings)


class PerfPolicy:
    """Decides when to hold performance mode. Pure: readings and times in, decisions out."""

    def __init__(self, thresholds: Thresholds = Thresholds()):
        self.t = thresholds
        self.holding = False
        self._rise = RollingAverage(thresholds.rise_s)  # while allowed to switch up
        self._calm = RollingAverage(thresholds.calm_s)  # while holding
        self._watching = False
        self._backoff_until = float("-inf")

    def decide(self, r: Reading, now: float) -> Decision:
        return self._while_holding(r, now) if self.holding else self._while_idle(r, now)

    def hold_lost(self, now: float) -> None:
        """Someone else changed the mode while we held it: theirs to keep for a while."""
        self.holding = False
        self._backoff_until = now + self.t.backoff_s
        self._watching = False

    def _while_idle(self, r: Reading, now: float) -> Decision:
        if not (now >= self._backoff_until and r.on_mains and r.profile == "balanced"):
            self._watching = False
            return Decision.STAY
        if not self._watching:
            self._rise.restart(now)
            self._watching = True
            return Decision.STAY
        self._rise.add(now, r)
        if not self._rise.full(now):
            return Decision.STAY
        if self._rise.temp() < self.t.hot_c and self._rise.busy() < self.t.busy:
            return Decision.STAY
        self.holding, self._watching = True, False
        self._calm.restart(now)
        return Decision.HOLD

    def _while_holding(self, r: Reading, now: float) -> Decision:
        if not r.on_mains:
            return self._release()
        self._calm.add(now, r)
        if not self._calm.full(now):
            return Decision.STAY
        if self._calm.temp() < self.t.cool_c and self._calm.busy() < self.t.idle_busy:
            return self._release()
        return Decision.STAY

    def _release(self) -> Decision:
        self.holding, self._watching = False, False
        return Decision.RELEASE


class Watcher:
    def __init__(self, sensors: Sensors, profiles, policy: PerfPolicy, dry_run: bool,
                 log: Callable[[str], None], clock: Callable[[], float] = time.monotonic,
                 verbose: bool = False):
        self.sensors, self.profiles, self.policy = sensors, profiles, policy
        self.dry_run, self.log, self.clock, self.verbose = dry_run, log, clock, verbose
        self.cookie: int | None = None
        self._last_times = sensors.cpu_times()

    def tick(self) -> Decision:
        now = self.clock()
        if self.cookie is not None and not self.profiles.our_hold_alive():
            self.cookie = None
            self.policy.hold_lost(now)
            self.log(f"the power mode was changed by someone else; leaving it alone for "
                     f"{self.policy.t.backoff_s / 60:.0f} min")
        reading = self.read()
        decision = self.policy.decide(reading, now)
        if self.verbose:
            self.log(f"{reading.temp_c:.0f} °C  {reading.busy:4.0%} busy  mode {reading.profile}  "
                     f"{'mains' if reading.on_mains else 'battery'}  -> {decision.value}")
        if decision is not Decision.STAY:
            self._act(decision, reading, now)
        return decision

    def close(self) -> None:
        if self.cookie is not None:
            self.profiles.release(self.cookie)
            self.cookie = None
            self.log("handed the power mode back (watcher stopping)")

    def read(self) -> Reading:
        times = self.sensors.cpu_times()
        busy = busy_fraction(self._last_times, times)
        self._last_times = times
        return Reading(on_mains=self.sensors.on_mains(), profile=self.profiles.active_profile(),
                       temp_c=self.sensors.package_temp_c() or 0.0, busy=busy)

    def _act(self, decision: Decision, r: Reading, now: float) -> None:
        why = f"{r.temp_c:.0f} °C, {r.busy:.0%} busy, {'mains' if r.on_mains else 'battery'}"
        prefix = "would " if self.dry_run else ""
        if decision is Decision.HOLD:
            self.log(f"{prefix}hold performance mode ({why})")
            if not self.dry_run:
                self._hold(why, now)
        else:
            self.log(f"{prefix}hand the power mode back ({why})")
            if not self.dry_run and self.cookie is not None:
                self.profiles.release(self.cookie)
                self.cookie = None

    def _hold(self, why: str, now: float) -> None:
        try:
            self.cookie = self.profiles.hold_performance(f"CPU hot or busy: {why}")
        except Exception as error:  # D-Bus or polkit refusal: back off instead of retrying every tick
            self.policy.hold_lost(now)
            self.log(f"could not hold performance mode: {error}")


def run_watcher(watcher: Watcher, interval: float, duration: float) -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    deadline = time.monotonic() + duration if duration > 0 else float("inf")
    try:
        while time.monotonic() < deadline:
            time.sleep(interval)
            watcher.tick()
    finally:
        watcher.close()


# ---------------------------------------------------------------- features


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def command_ok(argv: list[str]) -> tuple[bool, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stdout + done.stderr).strip()


def sudo_check() -> Check:
    groups = subprocess.run(["id", "-nG"], capture_output=True, text=True).stdout.split()
    ok = shutil.which("sudo") is not None and bool({"sudo", "admin", "wheel"} & set(groups))
    return Check("sudo is available for the system files", ok,
                 "" if ok else "this user is not in the sudo, admin or wheel group")


class Feature:
    name = ""
    summary = ""

    def __init__(self, paths: Paths):
        self.paths = paths

    def configured(self) -> bool:
        raise NotImplementedError

    def status(self) -> str:
        raise NotImplementedError

    def enable_steps(self, state: State) -> list[Step]:
        raise NotImplementedError

    def disable_steps(self, state: State, assume_on: bool = False) -> list[Step]:
        """assume_on plans the disable that would follow an enable, for check."""
        raise NotImplementedError

    def checks(self) -> list[Check]:
        raise NotImplementedError


class SwappinessFeature(Feature):
    name = "swappiness"
    summary = f"push app memory to swap less eagerly (vm.swappiness {SWAPPINESS})"

    def configured(self) -> bool:
        return self.paths.sysctl_conf.exists()

    def status(self) -> str:
        now = read_text(self.paths.swappiness)
        return f"{'on' if self.configured() else 'off'}  (swappiness now {now}, kept at boot: " \
               f"{'yes' if self.configured() else 'no'})"

    def enable_steps(self, state: State) -> list[Step]:
        state.remember("swappiness", read_text(self.paths.swappiness))
        return [WriteFile(self.paths.sysctl_conf, f"# linux-laptop-kit\nvm.swappiness = {SWAPPINESS}\n", root=True),
                Run(("sysctl", "-q", "-w", f"vm.swappiness={SWAPPINESS}"), root=True)]

    def disable_steps(self, state: State, assume_on: bool = False) -> list[Step]:
        original = state.original("swappiness")
        steps: list[Step] = [RemoveFile(self.paths.sysctl_conf, root=True)] if assume_on or self.configured() else []
        if original is None:
            steps.append(Note("no value recorded before enable; swappiness left as it is now"))
        else:
            steps.append(Run(("sysctl", "-q", "-w", f"vm.swappiness={original}"), root=True))
        return steps

    def checks(self) -> list[Check]:
        later = [str(f) for f in self._other_swappiness_files()]
        return [
            Check("swappiness is readable", read_text(self.paths.swappiness) is not None),
            Check("boot settings folder exists", self.paths.sysctl_conf.parent.is_dir(),
                  str(self.paths.sysctl_conf.parent)),
            Check("no other boot setting overrides swappiness", not later, ", ".join(later)),
            sudo_check(),
        ]

    def _other_swappiness_files(self) -> Iterable[Path]:
        candidates = [self.paths.etc / "sysctl.conf", *sorted((self.paths.etc / "sysctl.d").glob("*.conf"))]
        for path in candidates:
            if path != self.paths.sysctl_conf and "vm.swappiness" in (read_text(path) or "").replace(" ", ""):
                yield path


class ZswapFeature(Feature):
    name = "zswap"
    summary = f"keep swapped-out memory compressed in RAM ({ZSWAP_COMPRESSOR}) before it reaches the disk"

    def _tmpfiles_text(self) -> str:
        return ("# linux-laptop-kit: compressed swap cache in RAM\n"
                f"w- {self.paths.zswap_param('compressor')} - - - - {ZSWAP_COMPRESSOR}\n"
                f"w- {self.paths.zswap_param('enabled')} - - - - Y\n")

    def configured(self) -> bool:
        return self.paths.tmpfiles_conf.exists()

    def status(self) -> str:
        enabled = read_text(self.paths.zswap_param("enabled"))
        compressor = read_text(self.paths.zswap_param("compressor"))
        return f"{'on' if self.configured() else 'off'}  (running: {'yes' if enabled == 'Y' else 'no'}, " \
               f"{compressor}; kept at boot: {'yes' if self.configured() else 'no'})"

    def enable_steps(self, state: State) -> list[Step]:
        state.remember("zswap.enabled", read_text(self.paths.zswap_param("enabled")))
        state.remember("zswap.compressor", read_text(self.paths.zswap_param("compressor")))
        return [WriteFile(self.paths.modules_conf, f"# linux-laptop-kit\n{ZSWAP_COMPRESSOR}\n", root=True),
                WriteFile(self.paths.tmpfiles_conf, self._tmpfiles_text(), root=True),
                Run(("modprobe", ZSWAP_COMPRESSOR), root=True),
                WriteFile(self.paths.zswap_param("compressor"), ZSWAP_COMPRESSOR, root=True),
                WriteFile(self.paths.zswap_param("enabled"), "Y", root=True)]

    def disable_steps(self, state: State, assume_on: bool = False) -> list[Step]:
        steps: list[Step] = []
        if assume_on or self.configured():
            steps += [RemoveFile(self.paths.tmpfiles_conf, root=True),
                      RemoveFile(self.paths.modules_conf, root=True)]
        enabled, compressor = state.original("zswap.enabled"), state.original("zswap.compressor")
        if enabled is None or compressor is None:
            steps.append(Note("no zswap values recorded before enable; running values left as they are"))
        else:
            steps += [WriteFile(self.paths.zswap_param("enabled"), enabled, root=True),
                      WriteFile(self.paths.zswap_param("compressor"), compressor, root=True)]
        return steps

    def checks(self) -> list[Check]:
        params = all(self.paths.zswap_param(p).exists() for p in ("enabled", "compressor"))
        loaded = ZSWAP_COMPRESSOR in (read_text(self.paths.proc / "crypto") or "")
        loadable, detail = (True, "already loaded") if loaded else command_ok(
            ["modprobe", "--dry-run", ZSWAP_COMPRESSOR])
        syntax_ok, syntax = self._tmpfiles_syntax()
        return [
            Check("the kernel has zswap", params, str(self.paths.zswap_param(""))),
            Check(f"the {ZSWAP_COMPRESSOR} compressor can be loaded", loadable, detail),
            Check("boot settings folders exist",
                  self.paths.tmpfiles_conf.parent.is_dir() and self.paths.modules_conf.parent.is_dir()),
            Check("the boot setting parses", syntax_ok, syntax),
            sudo_check(),
        ]

    def _tmpfiles_syntax(self) -> tuple[bool, str]:
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as draft:
            draft.write(self._tmpfiles_text())
            draft.flush()
            ok, output = command_ok(["systemd-tmpfiles", "--dry-run", "--create", draft.name])
        problems = [line for line in output.splitlines() if "Failed to parse" in line or "Unknown" in line]
        return ok or not problems, "; ".join(problems) or "parsed"


class WatcherFeature(Feature):
    name = "watcher"
    summary = "hold performance power mode while the CPU is hot or busy, on mains power only"

    def unit_text(self) -> str:
        return ("[Unit]\n"
                "Description=linux-laptop-kit watcher: performance power mode while the CPU is hot or busy\n\n"
                "[Service]\n"
                f"ExecStart={SYSTEM_PYTHON} -I {self.paths.installed_script} watch\n"
                "Restart=on-failure\nRestartSec=15\n\n"
                "[Install]\nWantedBy=default.target\n")

    def configured(self) -> bool:
        return self.paths.unit.exists()

    def status(self) -> str:
        _, active = command_ok(["systemctl", "--user", "is-active", UNIT_NAME])
        return f"{'on' if self.configured() else 'off'}  (service {active or 'unknown'})"

    def enable_steps(self, state: State) -> list[Step]:
        source = Path(__file__).resolve().read_text()
        return [WriteFile(self.paths.installed_script, source),
                WriteFile(self.paths.unit, self.unit_text()),
                Run(("systemctl", "--user", "daemon-reload")),
                Run(("systemctl", "--user", "enable", UNIT_NAME)),
                Run(("systemctl", "--user", "restart", UNIT_NAME))]

    def disable_steps(self, state: State, assume_on: bool = False) -> list[Step]:
        if not (assume_on or self.configured()):
            return [Note("watcher is already off")]
        return [Run(("systemctl", "--user", "disable", "--now", UNIT_NAME)),
                RemoveFile(self.paths.unit),
                Run(("systemctl", "--user", "daemon-reload")),
                RemoveFile(self.paths.installed_script)]

    def checks(self) -> list[Check]:
        checks = [self._bindings_check()]
        if checks[0].ok:
            checks += self._power_profile_checks()
        sensors = Sensors(self.paths)
        temp = sensors.package_temp_c()
        checks += [
            Check("CPU temperature is readable", temp is not None, f"{temp} °C" if temp else ""),
            Check("mains power is detectable", True, "on mains" if sensors.on_mains() else "on battery"),
            Check("systemd user services work", command_ok(["systemctl", "--user", "show-environment"])[0]),
            Check("the service file is valid", *self._unit_valid()),
        ]
        return checks

    def _bindings_check(self) -> Check:
        ok, detail = command_ok([SYSTEM_PYTHON, "-I", "-c", "import gi; gi.require_version('Gio', '2.0')"])
        return Check("python3-gi is installed", ok, detail)

    def _power_profile_checks(self) -> list[Check]:
        try:
            profiles = PowerProfiles()
            available = profiles.profiles()
            current = profiles.active_profile()
        except Exception as error:
            return [Check("power-profiles-daemon answers", False, str(error))]
        allowed, detail = command_ok(["pkcheck", "--action-id", HOLD_ACTION, "--process", str(os.getpid())])
        return [Check("power-profiles-daemon answers", True, f"mode now {current}"),
                Check("performance mode exists", "performance" in available, ", ".join(available)),
                Check("this user may hold a power mode", allowed, detail)]

    def _unit_valid(self) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as folder:
            draft = Path(folder) / UNIT_NAME
            draft.write_text(self.unit_text())
            ok, output = command_ok(["systemd-analyze", "--user", "verify", str(draft)])
        ours = [line for line in output.splitlines() if UNIT_NAME in line]
        return ok and not ours, "; ".join(ours) or "valid"


def root_device() -> tuple[int, int]:
    device = os.stat("/").st_dev
    return os.major(device), os.minor(device)


def system_disk(paths: Paths, root_dev: tuple[int, int]) -> str | None:
    """The kernel name of the disk that holds /, through encryption or LVM to the disk below."""
    node = (paths.sys / "dev/block" / f"{root_dev[0]}:{root_dev[1]}").resolve()
    if not node.exists():
        return None
    while node.name.startswith("dm-"):
        below = sorted((node / "slaves").iterdir()) if (node / "slaves").is_dir() else []
        if not below:
            return None
        node = below[0].resolve()
    return node.parent.name if (node / "partition").exists() else node.name


def udev_serial(disk: str) -> str | None:
    ok, output = command_ok(["udevadm", "info", "--query=property", f"--name=/dev/{disk}"])
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line) if ok else {}
    return values.get("ID_SERIAL")


def active_scheduler(text: str | None) -> str | None:
    """'[none] mq-deadline' -> 'none'."""
    chosen = [word[1:-1] for word in (text or "").split() if word.startswith("[")]
    return chosen[0] if chosen else None


class DiskPriorityFeature(Feature):
    name = "disk-priority"
    summary = "the BFQ scheduler on the system disk, so the desktop waits less behind background writes"
    scheduler_name = "bfq"

    def __init__(self, paths: Paths, root_dev: tuple[int, int] | None = None,
                 serial_of: Callable[[str], str | None] = udev_serial):
        super().__init__(paths)
        self.root_dev = root_dev or root_device()
        self.serial_of = serial_of

    def disk(self) -> str | None:
        return system_disk(self.paths, self.root_dev)

    def rule_text(self, serial: str) -> str:
        # Matched by serial: kernel names such as nvme0n1 can swap between boots.
        return ("# linux-laptop-kit: the BFQ scheduler on the system disk\n"
                'ACTION=="add|change", SUBSYSTEM=="block", ENV{DEVTYPE}=="disk", '
                f'ENV{{ID_SERIAL}}=="{serial}", ATTR{{queue/scheduler}}="{self.scheduler_name}"\n')

    def configured(self) -> bool:
        return self.paths.udev_rule.exists()

    def status(self) -> str:
        disk = self.disk()
        running = active_scheduler(read_text(self.paths.scheduler(disk))) if disk else None
        return f"{'on' if self.configured() else 'off'}  (system disk {disk or '?'} scheduler {running or '?'}, " \
               f"kept at boot: {'yes' if self.configured() else 'no'})"

    def enable_steps(self, state: State) -> list[Step]:
        disk = self.disk()
        serial = self.serial_of(disk) if disk else None
        if not (disk and serial):
            return [Note("could not find the system disk or its serial number; nothing changed")]
        state.remember("disk-priority.scheduler", active_scheduler(read_text(self.paths.scheduler(disk))))
        return [WriteFile(self.paths.bfq_modules_conf, f"# linux-laptop-kit\n{self.scheduler_name}\n", root=True),
                WriteFile(self.paths.udev_rule, self.rule_text(serial), root=True),
                Run(("modprobe", self.scheduler_name), root=True),
                WriteFile(self.paths.scheduler(disk), self.scheduler_name, root=True)]

    def disable_steps(self, state: State, assume_on: bool = False) -> list[Step]:
        steps: list[Step] = []
        if assume_on or self.configured():
            steps += [RemoveFile(self.paths.udev_rule, root=True),
                      RemoveFile(self.paths.bfq_modules_conf, root=True)]
        original, disk = state.original("disk-priority.scheduler"), self.disk()
        if original is None or disk is None:
            steps.append(Note("no scheduler recorded before enable; the running one is left as it is"))
        else:
            steps.append(WriteFile(self.paths.scheduler(disk), original, root=True))
        return steps

    def checks(self) -> list[Check]:
        disk = self.disk()
        serial = self.serial_of(disk) if disk else None
        offered = read_text(self.paths.scheduler(disk)) if disk else None
        loadable, detail = (True, "offered") if offered and self.scheduler_name in offered.split() \
            else command_ok(["modprobe", "--dry-run", self.scheduler_name])
        rule_ok, rule_detail = self._rule_valid(serial or "check")
        return [
            Check("the system disk is found", disk is not None, disk or "no disk under /"),
            Check("its serial number is known", serial is not None, serial or ""),
            Check("its scheduler can be changed", offered is not None, offered or ""),
            Check("the BFQ scheduler can be loaded", loadable, detail),
            Check("boot settings folders exist",
                  self.paths.udev_rule.parent.is_dir() and self.paths.bfq_modules_conf.parent.is_dir()),
            Check("the boot rule parses", rule_ok, rule_detail),
            sudo_check(),
        ]

    def _rule_valid(self, serial: str) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as folder:
            draft = Path(folder) / self.paths.udev_rule.name
            draft.write_text(self.rule_text(serial))
            ok, output = command_ok(["udevadm", "verify", str(draft)])
        problems = [line for line in output.splitlines() if "ignoring" in line or "failed" in line]
        return ok, "; ".join(problems) or "parsed"


def all_features(paths: Paths, root_dev: tuple[int, int] | None = None,
                 serial_of: Callable[[str], str | None] = udev_serial) -> list[Feature]:
    return [WatcherFeature(paths), ZswapFeature(paths), SwappinessFeature(paths),
            DiskPriorityFeature(paths, root_dev, serial_of)]


def select_features(names: list[str], features: list[Feature]) -> list[Feature]:
    by_name = {f.name: f for f in features}
    if "all" in names:
        return features
    unknown = [n for n in names if n not in by_name]
    if unknown:
        raise SystemExit(f"unknown feature: {', '.join(unknown)} (choose from {', '.join(by_name)}, all)")
    return [by_name[n] for n in names]


def ask_features(verb: str, features: list[Feature]) -> list[Feature]:
    if not sys.stdin.isatty():
        raise SystemExit(f"name the features to {verb} (watcher, zswap, swappiness, disk-priority or all)")
    chosen = []
    for feature in features:
        answer = input(f"{verb.capitalize()} {feature.name}: {feature.summary}? [y/N] ")
        if answer.strip().lower() in ("y", "yes"):
            chosen.append(feature)
    return chosen


# ---------------------------------------------------------------- commands


def change(paths: Paths, features: list[Feature], enable: bool, dry_run: bool,
           executor: Executor | None = None) -> None:
    state = State(paths.state)
    executor = executor or Executor(dry_run)
    for feature in features:
        print(f"{'enable' if enable else 'disable'} {feature.name}:")
        steps = feature.enable_steps(state) if enable else feature.disable_steps(state)
        executor.apply(steps)
        if not enable and not dry_run:
            state.forget(*[k for k in list(state.originals) if k.split(".")[0] == feature.name])
    if not dry_run:
        state.save()
        print()
        cmd_status(paths)


def cmd_revert(paths: Paths, dry_run: bool, executor: Executor | None = None) -> None:
    change(paths, all_features(paths), enable=False, dry_run=dry_run, executor=executor)
    leftovers = [str(p) for p in (paths.state, paths.install_dir) if p.exists()]
    if dry_run:
        print("  would remove " + ", ".join(leftovers) if leftovers else "  nothing else to remove")
        return
    paths.state.unlink(missing_ok=True)
    for folder in (paths.state.parent, paths.install_dir):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


def cmd_status(paths: Paths) -> None:
    for feature in all_features(paths):
        print(f"  {feature.name:<14} {feature.status()}")


def cmd_check(paths: Paths, features: list[Feature], simulate_s: float) -> int:
    failed = 0
    scratch = State(paths.state)  # enable_steps records originals here; never saved
    for feature in features:
        print(f"{feature.name}: {feature.summary}")
        for check in feature.checks():
            failed += not check.ok
            print(f"  [{'ok' if check.ok else 'FAIL'}] {check.name}" + (f"  ({check.detail})" if check.detail else ""))
        print("  enable would:")
        for step in feature.enable_steps(scratch):
            print("    " + step.describe())
        print("  disable, after that enable, would:")
        for step in feature.disable_steps(scratch, assume_on=True):
            print("    " + step.describe())
        print()
    if simulate_s > 0 and any(f.name == "watcher" for f in features):
        print(f"watcher simulation on live readings for {simulate_s:.0f} s (holds nothing):")
        watcher = Watcher(Sensors(paths), PowerProfiles(), PerfPolicy(), dry_run=True, log=timestamped)
        deadline = time.monotonic() + simulate_s
        while time.monotonic() < deadline:
            time.sleep(2)
            reading = watcher.read()
            print(f"  {time.strftime('%H:%M:%S')}  {reading.temp_c:.0f} °C  {reading.busy:4.0%} busy  "
                  f"mode {reading.profile}  {'mains' if reading.on_mains else 'battery'}  -> "
                  f"{watcher.policy.decide(reading, time.monotonic()).value}")
    print("all checks passed" if not failed else f"{failed} check(s) failed")
    return 1 if failed else 0


def timestamped(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def snapshot(paths: Paths, sensors: Sensors, profiles, busy: float, throttle_start: int | None) -> str:
    mem = sensors.meminfo_kb()
    gb = lambda kb: kb / 1048576  # noqa: E731
    swap_used = mem["SwapTotal"] - mem["SwapFree"]
    throttle = sensors.throttle_ms()
    slowed = (throttle - throttle_start) / 1000 if throttle is not None and throttle_start is not None else 0.0
    disk, memory = sensors.pressure("io"), sensors.pressure("memory")
    try:
        mode, holders = profiles.active_profile(), ", ".join(profiles.holders()) or "nobody"
    except Exception as error:
        mode, holders = f"unknown ({error})", "?"
    temp = sensors.package_temp_c()
    lines = [
        f"{time.strftime('%H:%M:%S')}  power mode {mode} (held by {holders})  "
        f"{'mains' if sensors.on_mains() else 'battery'}",
        f"CPU    {temp or 0:.0f} °C  {busy:.0%} busy  fan {'/'.join(map(str, sensors.fan_rpm())) or '?'} rpm  "
        f"slowed by heat {slowed:.1f} s since monitor start",
        f"RAM    {gb(mem['MemAvailable']):.1f} GB free  swap {gb(swap_used):.1f}/{gb(mem['SwapTotal']):.1f} GB  "
        f"zswap {gb(mem.get('Zswapped', 0)):.2f} GB held in {gb(mem.get('Zswap', 0)):.2f} GB of RAM",
        f"Stalls disk {disk.get('some', 0):.0f}% some, {disk.get('full', 0):.0f}% all programs  "
        f"memory {memory.get('some', 0):.0f}%",
    ]
    ok, log = command_ok(["journalctl", "--user", "-u", UNIT_NAME, "-n", "3", "-o", "cat", "--no-pager"])
    if ok and log and not log.startswith("-- No entries"):
        lines.append("Watcher " + "\n        ".join(log.splitlines()))
    return "\n".join(lines)


def cmd_monitor(paths: Paths, interval: float, once: bool, seconds: float) -> None:
    sensors = Sensors(paths)
    try:
        profiles = PowerProfiles()
    except Exception as error:
        raise SystemExit(f"power-profiles-daemon unavailable: {error}")
    throttle_start = sensors.throttle_ms()
    before = sensors.cpu_times()
    deadline = time.monotonic() + seconds if seconds > 0 else float("inf")
    while True:
        time.sleep(1.0 if once else interval)
        after = sensors.cpu_times()
        text = snapshot(paths, sensors, profiles, busy_fraction(before, after), throttle_start)
        before = after
        if sys.stdout.isatty() and not once:
            print("\033[2J\033[H" + text + "\n\n(Ctrl+C to stop)", flush=True)
        else:
            print(text + "\n", flush=True)
        if once or time.monotonic() >= deadline:
            return


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="linux_laptop_kit.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="what is on, and the live values behind it")
    check = sub.add_parser("check", help="change nothing: test prerequisites and print every step")
    check.add_argument("features", nargs="*", default=["all"])
    check.add_argument("--simulate", type=float, default=10, metavar="SECONDS",
                       help="run the watcher's decisions on live readings this long (0 to skip)")
    for name in ("enable", "disable"):
        p = sub.add_parser(name, help=f"{name} features")
        p.add_argument("features", nargs="*")
        p.add_argument("--dry-run", action="store_true", help="print every step, change nothing")
    revert = sub.add_parser("revert", help="turn everything off and remove every file this tool made")
    revert.add_argument("--dry-run", action="store_true")
    monitor = sub.add_parser("monitor", help="live view of heat, power mode, swap and disk stalls")
    monitor.add_argument("--interval", type=float, default=2)
    monitor.add_argument("--seconds", type=float, default=0, help="stop after this long (0: until Ctrl+C)")
    monitor.add_argument("--once", action="store_true")
    watch = sub.add_parser("watch", help="the watcher loop (the background service runs this)")
    watch.add_argument("--dry-run", action="store_true", help="log decisions, hold nothing")
    watch.add_argument("--interval", type=float, default=2)
    watch.add_argument("--duration", type=float, default=0, help="stop after this long (0: forever)")
    watch.add_argument("--verbose", action="store_true", help="log every reading, not only decisions")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = Paths(home=Path.home())
    features = all_features(paths)
    if args.command == "status":
        cmd_status(paths)
    elif args.command == "check":
        return cmd_check(paths, select_features(args.features, features), args.simulate)
    elif args.command in ("enable", "disable"):
        chosen = select_features(args.features, features) if args.features else ask_features(args.command, features)
        change(paths, chosen, enable=args.command == "enable", dry_run=args.dry_run)
    elif args.command == "revert":
        cmd_revert(paths, args.dry_run)
    elif args.command == "monitor":
        try:
            cmd_monitor(paths, args.interval, args.once, args.seconds)
        except KeyboardInterrupt:
            pass
    elif args.command == "watch":
        timestamped("watcher started" + (" (dry run: holds nothing)" if args.dry_run else ""))
        watcher = Watcher(Sensors(paths), PowerProfiles(), PerfPolicy(), args.dry_run, timestamped,
                          verbose=args.verbose)
        run_watcher(watcher, args.interval, args.duration)
    return 0


if __name__ == "__main__":
    sys.exit(main())
