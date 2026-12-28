# hess-gui

Web operator interface for a dual-boost hybrid energy storage system (HESS)
test bench: a Terasic DE10-Lite FPGA running the companion `hess-regulation` converter
firmware, an ITECH IT8514B electronic load (RS-232, SCPI or 26-byte binary),
and a UNI-T UDP5080-60 programmable power supply (Linux USBTMC / SCPI).

One small Python web server owns every instrument link and safety interlock, so
multiple browsers share a single authoritative live state over Server-Sent
Events. Its only runtime dependency beyond the Python standard library is
`pyserial`, and the browser UI is vanilla HTML, CSS, and JavaScript with no
build step.

![HESS GUI operating against virtual bench instruments in dark mode](assets/ui-dark.png)

## Quick demo (no hardware)

All three instruments have protocol-accurate virtual simulators (`Virtual
device`, `Virtual load`, `Virtual supply`) that speak the real wire protocols
end to end:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m gui --set-password
.venv/bin/python -m gui
```

On Windows PowerShell, substitute `python` and `.\.venv\Scripts\python.exe`.
Open `http://localhost:8080`, log in, and select the virtual devices from the
three connection cards.

Options: `--host H` (default `0.0.0.0`), `--port N` (default `8080`),
`--data DIR` (default `~/hess`, storing the PBKDF2 password hash and
`captures/`), `--firmware POF` (default `~/hess-regulation/boost.pof`), and
`--loader PROGRAM` (`openFPGALoader` on `PATH`).

## Architecture

```text
Browser(s)  <-- POST /api/<cmd> (JSON) ---+---> server.py (Auth + SSE Hub)
            --- GET  /events    (SSE)  <--+                |
                                                           v  EventLoop.call / post
                                              +-------------------------+
                                              |   Bench (single thread) |
                                              |   state & interlocks    |
                                              +-------------------------+
                                                |          |          |
                             Capture thread ----+          |          +---- Flasher thread
                             (port RX owner)               |                (openFPGALoader)
                                    |                      |                       |
                  DE10-Lite <-------+         IT8514B <----+----> UDP5080-60       v
                  UART KLV/CRC                RS-232              USBTMC       USB-Blaster
                  + CSV/.meta.json            SCPI / Binary       SCPI         (.pof flash)
```

- **Single authority:** Every command goes through `Bench.command()` on one
  ordered `EventLoop` thread; browsers are pure views rendering `state` and
  `sample` events.
- **Deterministic timestamps:** Capture time is reconstructed as
  `t[n] = n * divider / 250000` from the FPGA's hardware sampling divider
  (register `0x03`), never from jittery USB arrival times.
- **Pinned wire contract:** Host framing and telemetry tables share CRC-16/MODBUS
  and chunk-planner test vectors verbatim with `hess-regulation`.

## Layout

| Path | What is in it |
|---|---|
| `gui/bench.py` | Single-threaded bench coordinator, instruments, captures, and every safety interlock |
| `gui/server.py`, `gui/__main__.py` | Password-protected stdlib HTTP server, SSE fan-out (`Hub`), downloads, and CLI |
| `gui/flasher.py` | `openFPGALoader` subprocess wrapper and multi-pass progress parser for `FLASH` |
| `gui/serial_protocol/` | FPGA 9-byte CRC-16 commands, KLV packet framing, 13-signal table, and virtual board |
| `gui/calibration.py` | Affine 12-bit ADC calibrations matched to the FPGA `sfix32_En20` scalers |
| `gui/acquisition/` | Gap-preserving KLV row reassembler, live streaming worker, and CSV + `.meta.json` export |
| `gui/eload/` | ITECH IT8514B SCPI/binary dialects, auto-negotiation, presets, controller, and virtual load |
| `gui/psu/` | UNI-T UDP5080-60 Linux USBTMC transport, safe-ordered SCPI driver, controller, and virtual supply |
| `gui/web/` | Browser client (`index.html`, `login.html`, `app.css`, `app.js`), dark/light theme, pop-up plots |
| `tools/` | Standalone CLI diagnostics (`bench_pipeline`, `probe_link`, `probe_psu`, `raw_counts`) |
| `deploy/` | Raspberry Pi `systemd` unit and USBTMC `udev` rule |
| `tests/` | 364 virtual-hardware unit and integration tests (`pytest`) |
| `Doxyfile` | Doxygen configuration generating browsable HTML API docs |

## Documentation

Python modules use compact Doxygen/Markdown docstrings organized by subsystem
(`@defgroup` / `@ingroup`), documenting only non-obvious invariants, wire
formats, and interlocks. Generate HTML docs from the repository root with:

```bash
doxygen Doxyfile
```

Output lands in `docs/html/index.html` (git-ignored).

## Tests

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The default suite runs exclusively against the virtual devices. Tests that drive
physical power hardware are marked `@pytest.mark.hardware` and skipped by
default so connecting equipment is never an unattended side effect.

## Converter mapping and safety interlocks

Converter numbers follow the hardware tags: **1 = battery**, **2 =
supercapacitor**. `SW[0]` enables converter 1; `SW[1]` enables converter 2.
Numbered duties (`d_1`/`d_2`), surfaces (`s_1`/`s_2`), and telemetry gains follow
the same mapping. When closing STC cross-coupled loops, close converter 2 (bus
loop) before converter 1 (battery loop).

This GUI requires firmware **protocol 3** (read-only register `0x71`) and
refuses older or unknown bitstreams before enabling controls or starting a
capture. Export sidecars (`.meta.json`) record the protocol version, sampling
divider, channel scaling, and firmware drop count.

Key bench safety behaviors:

- **Live PWM interlocks:** Controls that step the duty cycle (PI/STC switch,
  diffeomorphic decoupling, adaptive laws, disabling cross-coupled surfaces) are
  locked whenever `SW[1:0]` is closed or unknown.
- **Nobody watching:** If no browser has been connected for 10 s, the server
  opens the load's input, stops any running load preset, and turns the supply's
  output off. Running CSV exports finish on their own; physical PWM switches
  remain under hardware control.
- **Clean shutdown:** `Ctrl+C` or `SIGTERM` (from `systemd`) opens the load
  input and disables the supply output before closing ports.

## Power supply (UDP5080-60)

The UDP5080-60 connects over USBTMC rather than a serial port, exposed on Linux
as `/dev/usbtmc0` (Windows has no native kernel USBTMC driver, so only **Virtual
supply** is listed there).

- **SET** writes only changed values (voltage, current limit, OVP/OCP
  thresholds and enables) and never turns the output on. Amber dashed outlines
  mark unapplied edits.
- **OUTPUT** is the only control that energizes the output.
- Because the supply rejects setpoints above 95% of its protection threshold,
  **SET** writes rising protection limits *before* setpoints and falling limits
  *after* setpoints, then reads back every setting to catch silent clamps.
- Tripped protections turn the output off and display the fault; **CLEAR**
  resets latches without re-enabling output.

Two persistent settings in the instrument's front-panel **Menu** should be set
once:

- **Power-on output: OFF** (not `KEEP`), so power loss never energizes the stage
  while the Raspberry Pi and FPGA are still booting.
- **Discharge load: ON or AUTO**, so output capacitors bleed down when disabled.

Before first use with a physical unit (disconnected from the GUI), validate SCPI
spellings against the unit's firmware with the read-only probe:

```bash
.venv/bin/python -m tools.probe_psu          # real /dev/usbtmc*
.venv/bin/python -m tools.probe_psu virtual  # expected clean output
```

Any firmware-specific mnemonic discrepancy is fixed in the command table at the
top of `gui/psu/protocol.py`.

## Flashing the board

**FLASH** in the Connection card writes a `.pof` image to the DE10-Lite MAX 10
internal configuration flash via USB-Blaster using
[openFPGALoader](https://github.com/trabucayre/openFPGALoader), even when the
board has no running firmware to answer over UART.

- If connected, the board is disconnected for the write and reconnected
  afterward so register `0x71` verifies the new image.
- `FLASH` is refused during an export, with the virtual board connected, while
  the load input or a preset is active, while the supply output is live or
  unknown, or while a connected board reports a closed/unknown PWM switch. The
  UI also requires operator confirmation that the power stage is de-energized,
  since FPGA gate-drive pins float during reconfiguration.
- On Linux/Raspberry Pi, install `openFPGALoader`'s udev rule
  (`99-openfpgaloader.rules`) in `/etc/udev/rules.d/` and ensure the service
  user is in `plugdev`.

## Raspberry Pi deployment

Runs headless as a `systemd` service on Raspberry Pi OS Lite (example assumes
user `pi` and checkout in `/home/pi/hess-gui`):

1. Install prerequisites and clone the repository:

   ```bash
   sudo apt install python3-venv git
   git clone <repo-url> /home/pi/hess-gui
   cd /home/pi/hess-gui
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. Grant serial and USBTMC device permissions, then log out/in (and replug the
   supply):

   ```bash
   sudo usermod -aG dialout,plugdev pi
   sudo cp deploy/99-usbtmc.rules /etc/udev/rules.d/
   sudo udevadm control --reload
   ```

   Verify `/dev/usbtmc*` belongs to group `plugdev` (load `sudo modprobe usbtmc`
   if absent).

3. Set the login password (stored as a salted PBKDF2-SHA256 hash in
   `/home/pi/hess/password`):

   ```bash
   .venv/bin/python -m gui --set-password
   ```

4. Install and start the service:

   ```bash
   sudo cp deploy/hess-gui.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now hess-gui
   ```

   Open `http://<pi-address>:8080` and follow logs with
   `journalctl -u hess-gui -f`.

To verify host decoding headroom against the FPGA's hardware sampling rates
(must stay above `1x` to avoid serial overflows), stop the service and run:

```bash
.venv/bin/python -m tools.bench_pipeline
```

## Security

One shared password protects the interface (30-day `HttpOnly; SameSite=Strict`
session cookie; `Content-Type: application/json` required on API POSTs). Traffic
is plain HTTP by design: the bench sits on an isolated lab subnet and the login
keeps stray browsers off live power electronics rather than defending against
network sniffing. Do not expose the server beyond that subnet.

## Credits and License

Developed for the hybrid energy storage system test bench at GECEP, UNLP.
Released under the MIT License (see `LICENSE`).
