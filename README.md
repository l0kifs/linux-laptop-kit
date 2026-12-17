# linux-laptop-kit

Set up a Linux laptop to stay cool and responsive under heavy load, such as long builds. It is one
Python file with no dependencies beyond what Ubuntu ships. Each change can be turned on, checked
and undone on its own.

## What it can turn on

| Feature | What it does | Needs |
|---|---|---|
| `watcher` | Switches the laptop to its performance power mode while the CPU is hot or busy, and back to balanced once it calms down. Performance mode runs the fans harder and lets the CPU draw more power. | power-profiles-daemon, python3-gi |
| `zswap` | Keeps memory that is swapped out compressed in RAM (zstd) first, so less of it goes to the disk. | root (sudo) |
| `swappiness` | Sets `vm.swappiness` to 10, so the kernel pushes app memory out to swap less eagerly. | root (sudo) |

### How the watcher decides

- **Switches up** once the last 20 seconds averaged 85 °C or more on the CPU package, or more than
  half its threads busy. Brief dips do not restart the count. Only on mains power, and only from the
  balanced mode.
- **Switches back** once it has held the mode for 3 minutes and those 3 minutes averaged below 75 °C
  with fewer than 20% of threads busy, or as soon as the laptop is unplugged. Short bursts of
  activity do not restart the count.
- **Respects your choice.** If you pick a power mode yourself while the watcher holds performance,
  it leaves the mode alone for 30 minutes. It only switches up from balanced, so power-saver and
  performance set by you are left alone. It also reads the firmware's own mode, so a mode the power
  service has no name for, such as a laptop's max-power set directly in the firmware, is left alone too.
- **Hands the mode back if it stops.** It holds the mode through power-profiles-daemon, so the
  daemon returns the mode even if the watcher crashes.

It runs as a systemd user service and needs no root.

## Use

```sh
git clone https://github.com/l0kifs/linux-laptop-kit
cd linux-laptop-kit
./linux_laptop_kit.py check          # changes nothing: tests every prerequisite, prints every step
./linux_laptop_kit.py enable all     # or name features: enable watcher zswap
./linux_laptop_kit.py status
./linux_laptop_kit.py monitor        # live heat, power mode, swap and disk stalls
```

| Command | What it does |
|---|---|
| `check [FEATURE...]` | Changes nothing. Tests each prerequisite, prints the exact enable and undo steps, and runs the watcher's decisions on live readings for 10 s. |
| `enable [FEATURE...]` | Turns features on. With no feature named, it asks about each one. |
| `disable [FEATURE...]` | Turns features off and restores the values found before `enable`. |
| `revert` | Turns everything off and removes every file the tool made. |
| `status` | What is on, and the live values behind it. |
| `monitor` | Live view of temperature, fan, power mode, swap, zswap and disk stalls. `--once` prints one snapshot. |
| `watch` | The watcher loop the service runs. `--dry-run --verbose` shows what it would do without holding anything. |

`FEATURE` is `watcher`, `zswap`, `swappiness` or `all`. `enable`, `disable`, `revert` and `watch`
take `--dry-run`, which prints each step and changes nothing.

## What it changes

| Feature | Files | Live values |
|---|---|---|
| `watcher` | `~/.config/systemd/user/linux-laptop-kit-watcher.service`, a copy of the script in `~/.local/share/linux-laptop-kit/` | the power mode, only while it holds it |
| `zswap` | `/etc/tmpfiles.d/linux-laptop-kit-zswap.conf`, `/etc/modules-load.d/linux-laptop-kit.conf` | `/sys/module/zswap/parameters/{enabled,compressor}` |
| `swappiness` | `/etc/sysctl.d/90-linux-laptop-kit.conf` | `vm.swappiness` |

The values found before the first `enable` are saved in `~/.local/state/linux-laptop-kit/state.json`.
`disable` and `revert` put them back. All changes apply immediately, with no reboot, and the files keep
them after a reboot.

## Measured

Full check runs of a large Rust workspace (formatting, lints, tests and a release build, capped at
6 GB of memory, 4 build jobs) on a Lenovo Legion 5 16IRX9 (Core i9-14900HX, 32 GB, Kingston NV2 SSD):

| | Before (5 runs) | Run 1: first watcher version | Run 2: current version |
|---|---|---|---|
| Total time | 454–699 s | 432 s (lints and release build already built) | 638 s |
| Test step | 446–578 s | 423 s | 493 s |
| Performance mode | balanced (spot readings) | from about 1 min in; balanced again 6 min after the run | from 76 s in; balanced again 2 min 10 s after the run |
| Fan | 3,900 rpm (spot reading) | 4,800 rpm | 4,800 rpm |
| CPU slowed by heat | not measured | 34% of the run | 34% of the run, median 96 °C |
| All programs waiting on the disk (median) | 10–26% (spot readings) | 42% | 36% |
| A 4 KB save to disk (median / 90th percentile) | not measured | not measured | 1.4 / 3.0 ms |

All three features were on in both runs.

What this shows on that laptop:

- **The watcher** switches up when a build heats the CPU, spins the fans harder, and hands the mode
  back within a few minutes. It does not make builds measurably faster: run 2 is inside the range of
  the earlier runs, and the CPU still slows itself from heat about a third of the time, because
  performance mode also raises the power it may draw.
- **zswap and swappiness** do their job when memory runs short: in a run where the build used 5.5 GB
  of its 6 GB cap, up to 1.2 GB stayed compressed in RAM and 51 MB went to the disk swap.
- **The disk stalls come from the build's own writes** to this budget drive. None of the features
  changes that.

### Why there is no disk scheduler feature

An earlier version offered BFQ, a disk scheduler meant to serve interactive programs ahead of
background writes. Two runs on the same code, rebuilding the same 22 crates, differing only in the
scheduler:

| | BFQ | The kernel's default (none) |
|---|---|---|
| A 4 KB save to disk during the build (median / 90th percentile) | 21.6 / 24.7 ms | 1.4 / 3.0 ms |
| Total time | 665 s | 638 s |
| All programs waiting on the disk (median) | 36.6% | 36.3% |

BFQ made the small saves that editors and browsers make 15 times slower and did not reduce the
stalls, so it was removed.

### Why there is no max-power feature

Some laptops' firmware offers a max-power mode beyond performance, which the power service does not
expose. One run with it set directly in the firmware, against run 2:

| | Performance (run 2) | Max-power |
|---|---|---|
| Total time | 638 s | 685 s |
| CPU temperature (median) | 96 °C | 78 °C |
| CPU slowed by heat | 34% of the run | 4% of the run |
| Fan (most) | 4,800 rpm | 5,600 rpm |

It ran far cooler and louder but 7% slower, so it does not make builds faster. In that run the CPU's
own energy setting stayed at its balanced value, which the power service raises only in its own
performance mode, so part of the difference comes from that setting rather than the firmware mode.

One run per setup is not a benchmark: runs differ in what was rebuilt and what else ran beside them.

## Requirements

- Linux with systemd, Python 3.10 or newer at `/usr/bin/python3`
- For `watcher`: power-profiles-daemon with a performance mode, and python3-gi (both standard on
  Ubuntu desktop)
- For `zswap` and `swappiness`: sudo rights

Made and checked on Ubuntu 26.04 (kernel 7.0) on a Lenovo Legion 5 16IRX9. `check` reports anything
missing on other machines before anything changes.

## Tests

```sh
python3 -m unittest -v
```

## Licence

MIT, see [LICENSE](LICENSE).
