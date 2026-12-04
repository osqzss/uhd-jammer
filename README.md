# uhd-jammer

A jamming signal source on a USRP (UHD), for conducted tests of GNSS receivers and
CRPAs. Two programs:

- `uhd_jammer.py` transmits a CW tone or loops an I/Q waveform file, with a gain
  schedule, stdin/FIFO control, timestamped logs and fail-safe shutdown.
- `jamwave.py` makes waveform files: CW, band-limited noise, PN (BPSK), and linear
  chirp, each optionally pulsed, frequency-shifted and low-pass filtered. Every
  file loops without a seam.

Tested with the USRP B205mini and B206mini. Any single-channel UHD device should
work; use `--channel` on multi-channel devices.

> **Conducted use only.** Transmitting a jamming signal over the air is illegal in
> most countries. Connect the USRP to the device under test by cable, through
> enough attenuation, and check the level with a spectrum analyser before the
> first run.

## Requirements

- UHD with the Python API (module `uhd`, e.g. Ubuntu `python3-uhd`). The B206mini
  needs UHD 4.9 or later. The API is not on PyPI, so a venv needs
  `--system-site-packages`.
- numpy; matplotlib only for the PSD plots of `jamwave.py` (`--no-png` skips them).

Run the programs in place, or install the `uhd-jammer` and `jamwave` commands:

```
pip install --user ./tools/uhd-jammer          # or: pip install -e
```

## Quick start

```
# 1. Dry run: opens the device, checks the request, tunes and streams nothing
./uhd_jammer.py --freq 1575.62e6 --gain 30

# 2. CW at L1 + 200 kHz, steps of 10 dB every minute, then off
./uhd_jammer.py --freq 1575.62e6 --on --ext-att 60 --max-gain 60 \
    --start-now --schedule "60:30,120:40,180:50,240:off,300:quit" --log cw.txt

# 3. 1 MHz noise on L1, LO 6 MHz below to keep the LO leakage out of band
./jamwave.py noise --bw 1e6 --rate 8e6 --out waves/N1
./uhd_jammer.py --freq 1575.42e6 --waveform waves/N1.sc16 --lo-offset=-6e6 \
    --on --ext-att 60 --max-gain 60 --gain 30
```

## uhd_jammer.py

### Signal

| Option | Meaning |
|---|---|
| `--freq HZ` | Required. Centre frequency; for CW, the tone (the baseband is constant, so the tone is on the LO). |
| `--ampl A` | CW digital amplitude, 0 < A <= 0.7 (default 0.5 = -6.02 dBFS). |
| `--rate HZ` | CW sample rate (default 1e6), or the rate of a waveform file without a sidecar. |
| `--waveform FILE` | Loop this file instead of CW: `.sc16` (int16 I/Q, little endian) or `.fc32`/`.cfile` (float32 I/Q, peak within +/-1.0). If `FILE.json` exists (as `jamwave.py` writes it), its `rate`, `n` and `sha256` are used and checked. |
| `--lo-offset HZ` | Tune with `TuneRequest(freq, lo_offset)`: LO at freq + offset, the DUC shifts back. Up to +/-30 MHz. RF and DSP frequencies are read back and checked. Write a negative value with `=`, e.g. `--lo-offset=-6e6`: argparse reads `-6e6` after a space as an option. |
| `--args`, `--ant`, `--channel` | UHD device address (default: first device found), TX antenna (default `TX/RX`), channel (default 0). |

The level at the device under test is set with the analog TX gain; the digital level
stays fixed. Calibrate gain against output power for your unit and frequency.

### Frequency guard

The band `freq +/- rate/2` must lie inside an allowed range, or the run is refused:

| `--band` | Range (MHz) | Systems |
|---|---|---|
| `L1` (default) | 1559 to 1610 | GPS L1, Galileo E1, BeiDou B1, QZSS, SBAS |
| `G1` | 1592 to 1610 | GLONASS G1 |
| `L2` | 1215 to 1254 | GPS L2, GLONASS G2 |
| `L5` | 1164 to 1215 | GPS L5, Galileo E5a/E5b, BeiDou B2 |
| `E6` | 1260 to 1300 | Galileo E6, BeiDou B3, QZSS L6 |

`--band` and `--freq-range LO:HI` (Hz) can be repeated; any `--freq-range` replaces
the L1 default.

### Transmit interlocks

Without `--on` the program only does a dry run. With `--on` it requires:

- `--ext-att DB`: the attenuation cabled between the USRP and the device under test,
  as stated by the operator. Refused below `--min-ext-att` (default 40 dB).
- `--max-gain DB`: the highest TX gain allowed in this run. Higher steps in
  `--gain` or `--schedule` are refused before the device is opened; a higher
  `gain` command at run time is refused and logged.

### Control

States are a gain in dB (streaming) or `off` (burst ended, gain at the device
minimum).

- `--gain G|off`: state at the start (default `off`).
- `--schedule "T:S,..."`: state S (gain, `off` or `quit`) at T seconds after t0.
- `--start-now`: t0 is the start of the program; otherwise the stdin command `t0`
  sets it, so a schedule can be lined up with another recording.
- Stdin commands, one per line: `t0`, `gain DB`, `off`, `note TEXT`, `status`,
  `quit`. Stdin can be a FIFO (`mkfifo ctl; ./uhd_jammer.py ... < ctl`, then
  `exec 3> ctl; echo t0 >&3`). End of input counts as `quit`.

### Shutdown

On `quit`, end of input, a `quit` step, any error, and SIGINT/SIGTERM/SIGHUP, the
program ends the burst, sets the gain to the minimum, closes the device and logs
`JAMMER OFF`. If that cannot be confirmed it logs `JAMMER OFF NOT CONFIRMED ...
Unplug the USRP.` and exits 1. After SIGKILL or a crash the state is unknown:
unplug the USRP. Stop the program with SIGTERM (`kill PID`), never `kill -9`.

### Log

Each line on stdout (and in `--log FILE`) is `ISO-time unix-time message`. Lines you
can parse:

```
... T0 (start|command)
... STATE gain 30 dB (schedule 60 s); underflows 0, seq errors 0, other events 0
... STATE off (command); gain reads 0 dB; underflows 0, ...
... NOTE text
... stopping: <reason>; samples sent N; ...
... JAMMER OFF: burst ended, gain at minimum, device closed
```

Exit codes: 0 normal, 1 device or runtime error, 2 refused before the device was
opened.

## jamwave.py

```
jamwave.py KIND --rate HZ --out PATH [options]
```

| Kind | Options |
|---|---|
| `cw` | `--offset HZ` puts the tone off centre |
| `noise` | `--bw HZ` 99 % power bandwidth (brick-wall) |
| `pn` | `--chip-rate HZ` (default 1.023e6), rate must be a whole multiple; `--no-filter` keeps rectangular chips |
| `chirp` | `--span HZ`, `--period S` (sawtooth, phase continuous) |

For every kind: `--pulse-period S --duty D` (gated, level is the level during the
pulse), `--offset HZ`, `--lowpass HZ`, `--length S` (default 1, rounded up to whole
periods so the file loops without a seam), `--rms-dbfs` (default -15 for noise,
-6.02 otherwise), `--seed`, `--no-png`.

The output is `PATH.sc16`, `PATH.json` (parameters, measured rms, peak, crest
factor, 99 % bandwidth, centroid, sha256) and `PATH.png` (PSD). A file that would
clip is refused. See [Examples](#examples) for a ready-made set.

## Examples

`examples/gnss_set.sh` runs `jamwave.py` 18 times to build a standard set of L1
jamming waveforms (about 1 minute). It is the set used in the pluto-crpa T5b tests:
noise of several widths, a GPS-like PN code, chirps, and pulsed signals.

```
examples/gnss_set.sh [OUTDIR]                          # default ./waves
PYTHON=/path/to/venv/bin/python examples/gnss_set.sh waves   # a Python with matplotlib
```

| Files | Waveform | Rate |
|---|---|---|
| `N0.1`, `N0.5`, `N1`, `N2` | Noise, 0.1 / 0.5 / 1 / 2 MHz wide (99 % bandwidth) | 8 MSPS |
| `PN` | Random BPSK at 1.023 Mchip/s (like a GPS C/A code), filtered to its main lobe | 8.184 MSPS |
| `CH-f`, `CH-m`, `CH-s` | Chirp over 2 MHz, sweeping every 10 us / 1 ms / 100 ms; `CH-f` low-passed to +/-1.2 MHz | 8 MSPS |
| `P-CW-0.1ms` ... `P-CW-100ms` | Tone at +200 kHz, pulsed with period 0.1 / 1 / 10 / 100 ms, 10 % duty | 8 MSPS |
| `P-N1-0.1ms` ... `P-N1-100ms` | 1 MHz noise, pulsed with period 0.1 / 1 / 10 / 100 ms, 10 % duty | 8 MSPS |
| `N5`, `N10` | Noise, 5 / 10 MHz wide (0.5 s files) | 16 MSPS |

The 0.1 ms pulses are also low-passed to +/-1.2 MHz, so their gating sidebands stay
near the centre. Levels are the `jamwave.py` defaults: -15 dBFS rms for noise,
-6.02 dBFS otherwise. Each file has its `.json` sidecar and a `.png` PSD.

Transmit one of them centred on L1, with the LO 6 MHz below to keep the LO
leakage out of the signal band:

```
./uhd_jammer.py --freq 1575.42e6 --waveform waves/N1.sc16 --lo-offset=-6e6 \
    --on --ext-att 60 --max-gain 60 --gain 30
```

The same gain gives different jamming power for different waveforms (noise sits
about 9 dB below the CW level). Calibrate J/N per waveform at the device under
test.

## Tests

No USRP and no RF are needed; a stand-in `uhd` module records the calls.

```
python3 tests/test_uhd_jammer.py
python3 tests/test_jamwave.py
```

The stand-in only has the calls the program uses, so the tests do not check the
real device. Do a dry run on the device before the first transmission.

## License

MIT, see [LICENSE](LICENSE). 
