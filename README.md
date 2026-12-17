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
| `disk-priority` | Switches the disk that holds `/` to the BFQ scheduler, which serves interactive programs ahead of long background writes such as builds. The disk is matched by its serial number, because kernel names like `nvme0n1` can swap between boots. | root (sudo), the kernel's bfq module |

### How the watcher decides

- **Switches up** once the last 20 seconds averaged 85 °C or more on the CPU package, or more than
  half its threads busy. Brief dips do not restart the count. Only on mains power, and only from the
  balanced mode.
- **Switches back** once it has held the mode for 3 minutes and those 3 minutes averaged below 75 °C
  with fewer than 20% of threads busy, or as soon as the laptop is unplugged. Short bursts of
  activity do not restart the count.
- **Respects your choice.** If you pick a power mode yourself while the watcher holds performance,
  it leaves the mode alone for 30 minutes. It only switches up from balanced, so power-saver and
  performance set by you are left alone.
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

`FEATURE` is `watcher`, `zswap`, `swappiness`, `disk-priority` or `all`. `enable`, `disable`, `revert` and `watch`
take `--dry-run`, which prints each step and changes nothing.

## What it changes

| Feature | Files | Live values |
|---|---|---|
| `watcher` | `~/.config/systemd/user/linux-laptop-kit-watcher.service`, a copy of the script in `~/.local/share/linux-laptop-kit/` | the power mode, only while it holds it |
| `zswap` | `/etc/tmpfiles.d/linux-laptop-kit-zswap.conf`, `/etc/modules-load.d/linux-laptop-kit.conf` | `/sys/module/zswap/parameters/{enabled,compressor}` |
| `swappiness` | `/etc/sysctl.d/90-linux-laptop-kit.conf` | `vm.swappiness` |
| `disk-priority` | `/etc/udev/rules.d/65-linux-laptop-kit-disk-priority.rules`, `/etc/modules-load.d/linux-laptop-kit-bfq.conf` | `/sys/block/<system disk>/queue/scheduler` |

The values found before the first `enable` are saved in `~/.local/state/linux-laptop-kit/state.json`.
`disable` and `revert` put them back. All changes apply immediately, with no reboot, and the files keep
them after a reboot.

## Measured

Full check runs of a large Rust workspace (formatting, lints, tests and a release build, capped at
6 GB of memory, 4 build jobs) on a Lenovo Legion 5 16IRX9 (Core i9-14900HX, 32 GB, Kingston NV2 SSD):

| | Before (5 runs) | Run 1: watcher, zswap, swappiness | Run 2: all four features |
|---|---|---|---|
| Total time | 454–699 s | 432 s (lints and release build already built) | 665 s |
| Test step | 446–578 s | 423 s | 509 s |
| Performance mode | balanced (spot readings) | from about 1 min in; balanced again 6 min after the run | from 96 s in; balanced again 2 min 19 s after the run |
| Fan | 3,900 rpm (spot reading) | 4,800 rpm | 4,800 rpm |
| CPU slowed by heat | not measured | 34% of the run | 35% of the run, median 96 °C |
| All programs waiting on the disk (median) | 10–26% (spot readings) | 42% | 37% |
| A 4 KB save to disk (median / 90th percentile) | not measured | not measured | 22 / 25 ms |
| Swap | not measured | 3 MB read back, nothing swapped out | up to 1.2 GB held compressed in RAM, 51 MB written to disk swap |

Run 2 used the current watcher, which judges both switching up and handing back by averages.

What this shows on that laptop:

- **The watcher** switches up when a build heats the CPU, spins the fans harder, and hands the mode
  back within a few minutes. It does not make builds measurably faster: run 2 is inside the range of
  the earlier runs, and the CPU still slows itself from heat about a third of the time, because
  performance mode also raises the power it may draw.
- **zswap and swappiness** did their job in run 2, when the build used 5.5 GB of its 6 GB cap: most
  of what was swapped out stayed compressed in RAM instead of going to the disk.
- **disk-priority did not fix the disk stalls.** Programs still waited on the disk for over a third
  of the run, and a small save took about 22 ms. On this drive, the build's own writes are the cause;
  a scheduler cannot make a slow drive faster.

One run per setup is not a benchmark: runs differ in what was rebuilt and what else ran beside them.

## Requirements

- Linux with systemd, Python 3.10 or newer at `/usr/bin/python3`
- For `watcher`: power-profiles-daemon with a performance mode, and python3-gi (both standard on
  Ubuntu desktop)
- For `zswap`, `swappiness` and `disk-priority`: sudo rights

Made and checked on Ubuntu 26.04 (kernel 7.0) on a Lenovo Legion 5 16IRX9. `check` reports anything
missing on other machines before anything changes.

## Tests

```sh
python3 -m unittest -v
```

## Licence

MIT, see [LICENSE](LICENSE).
