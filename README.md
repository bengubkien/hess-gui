# HESS GUI

Operator interface for the hybrid energy storage system bench: a DE10-Lite FPGA
running the `boost-fw` converter firmware, an ITECH IT8514B electronic load,
and a UNI-T UDP5080-60 power supply.

It connects to the board over a serial link, configures the control law, writes
references and gains, streams telemetry to live plots, and exports captures to
CSV with a metadata sidecar. The load and the supply are driven from the same
page, each over its own link.

It is a small web server that owns every instrument link, so every interlock
sits in one place, and you use it from a browser. Its only dependency beyond the
Python standard library is `pyserial`.

## Install

On Windows, in PowerShell from the repository folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On Linux, including the Raspberry Pi:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

The rest of this README shows the Windows paths. On Linux, use `.venv/bin/python`.

## Set the password

The server will not start without one. Set it once; you are asked twice:

```powershell
.\.venv\Scripts\python.exe -m gui --set-password
```

The password is stored in `~/hess/password` as a PBKDF2 hash, a salted,
slow-to-compute fingerprint, so the password itself is never saved. Running the
command again replaces it; restart the server afterwards, since it reads the
password once at startup. With `--data DIR`, pass the same option to the server.

## Run

```powershell
.\.venv\Scripts\python.exe -m gui
```

Open `http://localhost:8080` on the bench PC, or `http://<pi-address>:8080` from
elsewhere on the lab subnet. Ctrl+C stops the server. Options: `--port N`,
`--host H` (default `0.0.0.0`, all interfaces), `--data DIR` (default `~/hess`,
which holds the password and the `captures/` folder), and `--firmware POF` and
`--loader PROGRAM` for the Flash button (see below).

Several browsers can be open at once. They share one live state, and any of them
can operate the bench. The header shows how many are connected.

**Nobody watching.** If no browser has been connected for about 10 seconds, the
server opens the load's input (so it stops drawing current), stops any running
load preset, and turns the supply's output off. An instrument left delivering
power with nobody watching is the worst case, because nothing on any screen says
so. An export keeps running, since it ends by itself. The converters' PWM
enables are physical switches, so they stay as the operator left them.

Stopping the service (Ctrl+C, or SIGTERM from systemd) disconnects the load,
which opens its input, and the supply, which turns its output off.

## The power supply

The UDP5080-60 has no serial port. Its USB socket is a USBTMC device (the USB
class for test instruments), which Linux shows as `/dev/usbtmc0`, so the supply
is listed in its own **Power supply** card rather than in the serial port lists.
Windows has no driver for it, so on a Windows PC only **Virtual supply** is
listed.

The **Supply** card works like the load's:

- **SET** writes the boxes that changed: voltage, current limit, and the OVP
  and OCP thresholds with their tick boxes. It never turns the output on. A box
  outlined in dashed amber holds a value the supply does not have yet.
- **OUTPUT** is the only control that turns the output on.
- The supply refuses a setpoint above 95% of its protection value. SET orders
  its writes so this never gets in the way: a protection value that goes up is
  written before its setpoint, and one that comes down after it. The settings
  are read back after every SET, and a value the supply holds differently from
  what was sent is reported in the status bar.
- When a protection trips, the supply turns its output off and the card says
  which one. **CLEAR** resets it; the output stays off until OUTPUT is pressed.
- **Measured** shows the supply's own readings, and whether it is holding the
  voltage (CV) or limiting the current (CC).

Two settings live in the supply's own **Menu** and are worth setting once. The
GUI leaves them alone, because they persist in the instrument:

- **Power-on output: OFF**, not KEEP. With KEEP, a power cut brings the output
  back on while the Pi and the FPGA are still booting, with nothing controlling
  the converters and no page to say so.
- **Discharge load: ON or AUTO.** It drains the output capacitors when the
  output turns off. Off, the terminals stay charged for a while afterwards.

The commands come from UNI-T's UDP5000 SCPI manual (REV 0, August 2024), which
has errors in it, and the driver has not met a real unit yet. Before the first
session, with the supply plugged in and not connected in the GUI, run:

```bash
.venv/bin/python -m tools.probe_psu
```

It sends every question the GUI asks, in the GUI's spelling, and prints each
reply with the error queue checked after it. It only asks: nothing is written
and the output is not touched. Anything it flags is fixed in the command table
near the top of `gui/psu/protocol.py`. `python -m tools.probe_psu virtual` shows
what a clean run looks like.

## Flashing the board

**FLASH**, in the Connection card, writes the firmware image to the DE10-Lite's
configuration flash through its USB-Blaster, with
[openFPGALoader](https://github.com/trabucayre/openFPGALoader). The board boots
that image at every power-up. FLASH works on a board that is not connected,
which is the point: a board with no firmware never answers on the serial port.

The image defaults to `~/boost-fw/boost.pof`, a clone of the firmware repository
next to this one; `--firmware POF` names another. `--loader PROGRAM` names the
loader if it is not on the `PATH`. The line under the button shows the image's
date and the commit that last changed it.

If a board is connected, it is disconnected for the write and reconnected after
it, and the usual check of register 0x71 is what checks the new image. FLASH is
refused while an export runs, while the load's input is on, while the supply's
output is on (or has not reported its state), while a connected board reports a
PWM switch closed, and while the virtual device is connected.
While the FPGA reconfigures, its logic is not running: the PWM switches do
nothing and the gate-drive pins float. So the page also asks the operator to
confirm that the power stage is de-energized.

On the Pi, the service user needs openFPGALoader's udev rule
(`99-openfpgaloader.rules`, copied to `/etc/udev/rules.d/`) and the `plugdev`
group to open the blaster. The blaster must not be exported over USB/IP at the
same time.

## Raspberry Pi

As a systemd service, the server starts at boot and restarts after a crash. It
needs no desktop or VNC, so Raspberry Pi OS Lite is enough. These steps assume a
user called `pi` and the code in `/home/pi/hess-gui`. Adjust paths and the user
name if yours differ.

1. Install the tools and get the code:

   ```bash
   sudo apt install python3-venv git
   git clone https://gitlab.gecep.ing.unlp.edu.ar/hess/hess-gui /home/pi/hess-gui
   cd /home/pi/hess-gui && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```

2. Let `pi` open the serial ports (`/dev/ttyUSB*` belong to the `dialout` group),
   then log out and back in:

   ```bash
   sudo usermod -aG dialout pi
   ```

   For the power supply, install the udev rule that lets the `plugdev` group
   open `/dev/usbtmc*`, then unplug the supply's USB cable and plug it back in:

   ```bash
   sudo cp deploy/99-usbtmc.rules /etc/udev/rules.d/
   sudo udevadm control --reload
   ```

   `ls -l /dev/usbtmc*` should then show the device owned by group `plugdev`. If
   nothing is listed, the kernel's `usbtmc` module is missing:
   `sudo modprobe usbtmc` loads it.

3. Set the password. The service uses `/home/pi/hess`, the default folder for `pi`:

   ```bash
   .venv/bin/python -m gui --set-password
   ```

4. Install and start the service. `enable` starts it at every boot, and `--now`
   starts it straight away:

   ```bash
   sudo cp deploy/hess-gui.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now hess-gui
   ```

   Open `http://<pi-address>:8080`. Follow the log with `journalctl -u hess-gui -f`.

To update, run `git pull` and then `sudo systemctl restart hess-gui`. If
`requirements.txt` changed, run `.venv/bin/pip install -r requirements.txt` first.

To check that the Pi keeps up, stop the service, run
`.venv/bin/python -m tools.bench_pipeline`, and start the service again. The tool
reports headroom: how many times faster the Pi decodes telemetry than the board
sends it. Under 1x, the Pi would drop rows for that signal selection. A desktop
PC had about 30x in the worst case. A Pi 3 is expected to be around 3x, but that
has not been measured yet.

## Security

One shared password protects the page, and a login lasts 30 days. The connection
is plain HTTP, so the password crosses the network in clear text. That was a
deliberate choice: the bench is only reachable from a lab subnet, and the
password is there to keep a stray browser off a power converter, not to stand up
to someone sniffing that subnet. Do not expose the server beyond that subnet.

## No hardware

Pick **Virtual device** for the board, **Virtual load** for the load and
**Virtual supply** for the supply. Each synthesises the real wire protocol, so
everything after the link runs for real.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
```

The suite runs against the virtual devices only. Tests that would drive real
power hardware are marked `@pytest.mark.hardware` and skipped by default, so
connecting test equipment is never an unattended side effect.

## Layout

| path | what is in it |
| --- | --- |
| `gui/bench.py` | the bench: the instruments, captures, and every interlock; what the page shows and every command it can send |
| `gui/server.py`, `gui/__main__.py` | the web server: password, live feed (Server-Sent Events), commands, downloads |
| `gui/flasher.py` | runs openFPGALoader for FLASH and reads its progress |
| `gui/web/` | the page: HTML, CSS and JavaScript, no build step |
| `gui/serial_protocol/` | the board's wire format: command frames, CRC, KLV telemetry, the signal table |
| `gui/acquisition/` | row reassembly and the capture worker (streaming and CSV export) |
| `gui/eload/` | the ITECH load: both command dialects, its controller and presets |
| `gui/psu/` | the UNI-T supply: the USBTMC link, its SCPI commands, its controller and a virtual supply |
| `deploy/` | the systemd unit and the USBTMC udev rule for the Raspberry Pi |
| `tools/` | bench scripts run outside the server |

The host-side protocol definitions in `gui/serial_protocol/framing.py` and
`telemetry.py` are pinned against the firmware by shared test vectors; see the
testbenches named in those modules.

Converter numbers follow the hardware tags: **1 = battery, 2 = supercapacitor**.
SW[0] enables converter 1; SW[1] enables converter 2. Numbered duties, surfaces
and telemetry gains use that same mapping. The cross-coupled bus loop is closed
on the supercapacitor (converter 2) before the battery loop (converter 1).

This GUI requires firmware protocol **3**, reported by read-only register 0x71.
It refuses older or unknown mappings before enabling controls or starting a
capture. Rebuild and load the matching `boost-fw` firmware. ADC channel order,
calibrations, physical PWM pins, semantic references, configuration bits and
gain register addresses retain their existing meanings. Protocol 2 captures
used SC = 1 / battery = 2; the CSV metadata records the protocol version.
