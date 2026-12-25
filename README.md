# LSG: Linux System Guard

[![CI](https://github.com/nishant-dd-24/lsg/actions/workflows/ci.yml/badge.svg)](https://github.com/nishant-dd-24/lsg/actions/workflows/ci.yml)

A local-first monitor for Linux desktops and laptops. A small user daemon
collects system telemetry, stores it in SQLite and sends desktop alerts. You can
view the data in a GTK4 dashboard, a curses TUI, a tray icon or the CLI.

LSG has no telemetry and no cloud service, and its core needs only the Python
standard library.

## Features

- **Thermals, memory, disks and services**, with configurable thresholds,
  hysteresis and notification cooldowns.
- **NVIDIA GPU monitoring that lets the GPU sleep.** LSG reads the runtime power
  state from sysfs and skips `nvidia-smi` while the GPU is suspended. It also
  records what woke the GPU.
- **Process history.** An optional root helper follows process starts and exits
  through the kernel's netlink connector. History is kept for 90 days by default.
- **Boot and recovery tracking**, including detection of unclean shutdowns.
- **Protection audit** of SysRq, dirty writeback and NTFS mount state.
- **Swap view** of how much is used, how fast memory moves in and out, and which
  programs have memory there.
- **Workload view** of GPU processes, Ollama models, Docker containers and
  virtual machines. Running QEMU/KVM, VirtualBox, VMware, Firecracker, Cloud
  Hypervisor, crosvm and Android emulator machines are found by their process,
  however they were started. Machines that are off are listed when libvirt or
  VirtualBox knows about them.

## How it fits together

```mermaid
flowchart LR
    subgraph sources["Kernel and system"]
        files["/proc and sysfs<br/>including dell_smm fans"]
        smi["nvidia-smi<br/>only while the GPU is awake"]
        conn["Netlink process connector"]
    end
    subgraph root["Optional root service"]
        helper["lsg-procmon<br/>CAP_NET_ADMIN, CAP_DAC_READ_SEARCH"]
    end
    subgraph user["Your user account"]
        daemon["LSG daemon<br/>collectors, thresholds, alerts"]
        db[("SQLite<br/>lsg.db")]
        clients["CLI, curses TUI,<br/>GTK 4 dashboard, tray"]
    end
    files --> daemon
    smi --> daemon
    conn --> helper
    helper -->|"/run/lsg/procmon.sock"| daemon
    daemon --> db
    daemon <-->|"private Unix socket"| clients
    db -->|"history, offline view"| clients
```

## Engineering decisions

- **Reading the GPU must not wake it.** The collector reads the runtime
  power state from sysfs first and skips `nvidia-smi` while the GPU is
  suspended, suspending or resuming
  ([`gpu.py`](src/lsg/collectors/gpu.py)).
- **Only one small part runs as root, and it is optional.** Following
  process starts and exits needs the netlink connector, so that sits in a
  separate service limited to two capabilities
  ([`lsg-procmon.service`](packaging/systemd/lsg-procmon.service)). The
  daemon runs as your user and works without it.
- **Observe first.** `observe_only` is `true` by default. The setting is
  read again before every action, and an unreadable configuration refuses
  the action ([`manager.py`](src/lsg/workloads/manager.py)). `pkexec` is
  asked only when an allowed action needs it.

## Requirements

- Linux with systemd, and Python 3.12 or newer
- For the dashboard: GTK 4 with libadwaita 1.5 or newer, PyGObject and pycairo
- For the tray: GTK 3 and AyatanaAppIndicator3
- Optional: `nvidia-smi` for GPU readings, `notify-send` for alerts

On Ubuntu or Debian:

```bash
sudo apt install python3-venv python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-ayatanaappindicator3-0.1 libnotify-bin
```

The daemon, CLI and TUI work without the GTK packages.

## Install

```bash
git clone https://github.com/nishant-dd-24/lsg.git
cd lsg
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e .
.venv/bin/lsg config check
```

`--system-site-packages` lets the virtual environment use your distribution's
GTK bindings.

Install the user services, desktop entry and icons, then start them:

```bash
make install-user
systemctl --user daemon-reload
systemctl --user enable --now lsg.service lsg-tray.service
```

The installed units point at this checkout's `.venv`, so run `make install-user`
again if you move the directory.

### Process history helper (optional)

The helper runs as a root system service limited to `CAP_NET_ADMIN` and
`CAP_DAC_READ_SEARCH`. Read [Privacy and security](#privacy-and-security) before
enabling it.

```bash
make install-procmon
sudo systemctl enable --now lsg-procmon.service
```

## Usage

The commands below assume that `.venv/bin` is on your `PATH`.

| Command | Purpose |
| --- | --- |
| `lsg status [--deep]` | Daemon status and latest readings |
| `lsg dashboard` | GTK4 dashboard |
| `lsg tui [--offline]` | Terminal UI; `--offline` reads the database without the daemon |
| `lsg watch` | Stream live readings as JSON Lines |
| `lsg inspect <pid>` | Kernel and `/proc` details for a process |
| `lsg events` | Recent events |
| `lsg history boots\|procs\|trace` | Boot and process history |
| `lsg doctor` | Protection and workload audit |
| `lsg export --out report.json` | Diagnostic bundle |
| `lsg config check\|show` | Validate or print the configuration |

## Configuration

Defaults are in [`lsg.default.toml`](src/lsg/data/lsg.default.toml). Override only
what you need in `~/.config/lsg/config.toml`:

```toml
[thresholds.cpu]
warn_temp_c = 85
crit_temp_c = 95

[protection]
watch_mounts = ["/", "/home"]
```

Unknown keys are rejected. Restart the daemon after editing the file by hand.

### Allowing actions

By default LSG only observes. Two settings, also on the dashboard's Settings page,
control what the Workloads page may do:

| Setting | Default | Effect |
| --- | --- | --- |
| `protection.observe_only` | `true` | Refuses to stop processes or unload models |
| `workloads.allow_ollama_unload` | `false` | Must be `true`, with `observe_only` off, to unload Ollama models |

These two are checked before every action, so changes apply without a restart. If
the configuration is invalid, actions are refused.

`protection.target_sysrq` is the `kernel.sysrq` value the protection audit expects.
LSG reports whether the system meets it and never changes the kernel setting.

## Privacy and security

- **Data stays on your machine.** It is stored in `~/.local/state/lsg/lsg.db`. The
  only HTTP requests go to a local Ollama server at `127.0.0.1:11434`.
- **Command lines are recorded.** With the helper enabled, LSG stores the command
  line of every process it sees, including any secrets passed as arguments.
  Without it, command lines are still recorded for processes linked to a GPU
  wake. The database is created with your default file permissions.
- **The helper's socket is readable by every local user.** It broadcasts process
  details, including command lines, on `/run/lsg/procmon.sock`. Avoid enabling it
  on shared machines or where `/proc` is mounted with `hidepid`.
- **Check exports before sharing them.** `lsg export` output can include
  process command lines and container names.
- **Actions are off by default.** If you turn off `observe_only`, the Workloads page
  can signal GPU processes, asking for elevation through `pkexec` if needed. Known
  desktop session processes are always protected.

## Hardware support

LSG was built on a Dell laptop running Ubuntu with an NVIDIA GPU. Readings that
your hardware does not provide show as unavailable.

- GPU readings are NVIDIA only.
- Fan speeds need the `dell_smm` hwmon driver.
- The NTFS audit checks only `/mnt/shared`.
- The monitored services are a fixed list in
  [`services.py`](src/lsg/collectors/services.py).

## Development

```bash
.venv/bin/pip install -e ".[dev]"
make test
```

| Tests | What they cover |
| --- | --- |
| `tests/unit` | 23 modules: collectors, storage, policy, configuration, TUI |
| `tests/integration` | 3 modules: the daemon over its socket, recovery, polling |
| `tests/ui` | 12 modules: every dashboard page, in real GTK windows |

CI runs the unit and integration tests. The dashboard's design rules are in
[DESIGN.md](DESIGN.md).

The dashboard tests need the GTK packages listed above and are skipped without
them. Where GNOME Shell is installed they run on an invisible desktop of their
own, so no windows open on yours. To watch them, run them with
`LSG_TEST_DISPLAY=desktop`. Without GNOME Shell they use the current display.

## License

[MIT](LICENSE)
