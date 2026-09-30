# HESS GUI

Operator interface for the hybrid energy storage system bench: a DE10-Lite FPGA
running the `boost-fw` converter firmware, and an ITECH IT8514B electronic load.

It connects to the board over a serial link, configures the control law, writes
references and gains, streams telemetry to live plots, and exports captures to
CSV with a metadata sidecar. The load is driven from the same window over its
own port.

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run

```powershell
.\.venv\Scripts\python.exe -m gui.main
```

With no hardware on the bench, pick **Virtual device** in the board's port list
and **Virtual load** in the load's. Both synthesise the real wire protocol, so
everything downstream of the serial port is exercised for real.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest
```

The suite runs entirely against the virtual devices. Tests that would drive real
power hardware must be marked `@pytest.mark.hardware`; the default run excludes
that marker, so connecting test equipment is never an unattended side effect.

## Layout

| path | what is in it |
| --- | --- |
| `gui/serial_protocol/` | the board's wire format: command frames, CRC, KLV telemetry, the signal table |
| `gui/acquisition/` | capture workers, row reassembly, CSV export |
| `gui/eload/` | the ITECH load: both command dialects, its controller and cards |
| `gui/plotting/` | live plot windows |
| `gui/` | the main window, theme, and hand-painted controls |
| `tools/` | bench scripts run outside the GUI |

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
