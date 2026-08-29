# Testing the HESS GUI

The default suite runs entirely without converter hardware. It uses the virtual
board built into the GUI, so commands and samples still pass through the real
CRC, acknowledgement, stream parser, calibration, worker-thread, and GUI code.

## Set up once

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

## Run the suite

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest
```

The tests cover the normal operator workflow first:

- connect and synchronize board identity, references, and control configuration;
- write acknowledged PI control flags and signed references;
- select the super-twisting architecture, and keep the adaptive-gain boxes
  greyed out while the firmware does not instantiate `adaptive_law`;
- refuse the address the board no longer answers (0x72);
- read the board's PWM switches from register 0x70, and lock the controls that
  step the duty cycle while a converter is switching -- including when the
  board stops answering, which counts as switching rather than as safe;
- read and write the super-twisting gains (0x20-0x23), refuse a negative one,
  and leave a gain alone when its box is merely tabbed through -- the register
  steps in 1/4096 and the box shows three decimals, so the two do not
  round-trip;
- offer the decoupling only with both cross-coupled surfaces selected, and drop
  it if one is taken away;
- offer the adaptive gain law only with the decoupling selected, and unwind the
  whole chain in one pass when a cross surface is taken away;
- hand a gain box over to the adaptive law when it is enabled -- read-only, but
  still following the board so the gain can be watched evolve -- and give it
  back when it is disabled;
- receive every supported telemetry mode and calibrate normal HESS values;
- start, display, export, and stop acquisition cleanly;
- handle fragmented serial reads without losing valid packets.

They also check CRC corruption, timeouts, invalid framing, and explicit register
rejections. Tests that eventually operate real power hardware should be marked
`@pytest.mark.hardware`; the default command excludes that marker so connecting
test equipment never becomes an unattended side effect. No hardware test is
included yet.
