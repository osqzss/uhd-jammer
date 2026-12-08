# uhd-jammer

A jamming signal source on a USRP (UHD), for conducted tests of GNSS receivers and
CRPAs. Two programs:

- `uhd_jammer.py` transmits a CW tone or loops an I/Q waveform file, with a gain
  schedule, stdin/FIFO control, timestamped logs and fail-safe shutdown.
- `jamwave.py` makes waveform files: CW, band-limited noise, PN (BPSK), linear
  chirp, multi-tone CW and frequency-hopping CW, each optionally pulsed,
  frequency-shifted and low-pass filtered. Every file loops without a seam.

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

### USB link

A B200-series device (B205mini, B206mini, B200, B210) can come up on USB 2 without
any error, even on a USB 3 cable and port; USB 2 carries about 8 MSPS at most. The
program reads the link speed UHD found (`/mboards/N/usb_version` in the device
tree, what UHD prints as `Operating over USB N`), logs it as
`link: USB 3 (mboard 0), --min-usb 3`, and ends the run (exit 1, before anything is
tuned or streamed, in a dry run too) if it is below `--min-usb` (default 3).
`--min-usb 2` accepts USB 2. Devices that are not on USB have no such entry; the
check is then skipped and logged.

If a device is refused: unplug and reconnect it, run `uhd_usrp_probe` (which loads
the firmware; before that the device always shows as USB 2 in `lsusb -t`), and
check for `Operating over USB 3`.

### Device arguments

`--args` is passed to UHD unchanged, as the device address of `MultiUSRP`. Use it
to pick one device when several are connected, and to give device options such
as the FPGA image.

A B210 clone that needs its own FPGA image, selected by serial number:

```
uhd_find_devices                      # find the serial
uhd_usrp_probe --args "serial=XXXXXXXX,fpga=/opt/b210clone/usrp_b210_fpga.bin"
./uhd_jammer.py --args "serial=XXXXXXXX,fpga=/opt/b210clone/usrp_b210_fpga.bin" \
    --freq 1575.62e6 --gain 30        # dry run
```

- Give the image as an absolute path with no commas (UHD splits the device
  address at commas).
- `--channel 0` is the TX/RX port of RF A, `--channel 1` that of RF B.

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
... link: USB 3 (mboard 0), --min-usb 3
... T0 (start|command)
... STATE gain 30 dB (schedule 60 s); underflows 0, seq errors 0, other events 0
... STATE off (command); gain reads 0 dB; underflows 0, ...
... NOTE text
... stopping: <reason>; samples sent N; ...
... JAMMER OFF: burst ended, gain at minimum, device closed
```

Exit codes: 0 normal, 1 device or runtime error (including a USB link below
`--min-usb`), 2 refused before the device was opened.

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
| `multitone` | `--tones F1,F2,...` or `--n-tones N --spacing HZ` (comb centred on 0); `--tone-db L1,L2,...` relative levels (default equal); `--phases schroeder` (default, crest factor about 2 to 3 dB), `zero` (crest 10 log10 N) or `random` (from `--seed`) |
| `hop` | CW tone hopping over `--hop-freqs F1,F2,...` or a grid of `--hop-step HZ` over `--hop-span HZ` centred on 0; `--dwell S` on each channel; `--order random` (default) or `sweep`; `--hops N` hops per cycle (default: whole rounds that fill `--length`) |

For every kind: `--pulse-period S --duty D` (gated, level is the level during the
pulse), `--offset HZ`, `--lowpass HZ`, `--length S` (default 1, rounded up to whole
periods so the file loops without a seam), `--rms-dbfs` (default -15 for noise and
multitone, -6.02 otherwise), `--seed`, `--no-png`. Write a list that starts with a
minus sign with `=`, e.g. `--tones=-500e3,500e3`.

Multi-tone: every tone must make whole cycles in the file (tones on a common grid,
e.g. multiples of 1 kHz). The sidecar gives the tones, their phases and each
tone's share of the total power (`tone_power_db`, -10 log10 N for equal tones), so
J/N can be given per tone or in total.

Hopping: every channel must be a multiple of 1 / dwell (e.g. 1 kHz for a 1 ms
dwell), so each dwell holds whole cycles and the phase is continuous at every hop
and at the file wrap. In random order each channel comes once per round, never
twice in a row (also across the wrap). The sidecar gives the hop rate, the cycle
length and the channel sequence (`hop_sequence`, channel indices; left out above
1000 hops, as `uhd_jammer.py` logs the sidecar). Hops stay inside +/- rate / 2:
`uhd_jammer.py` does not retune while streaming. A 2.1 s file at 8 MSPS needs
about 1.8 GB of memory to generate and 134 MB in `uhd_jammer.py`.

The output is `PATH.sc16`, `PATH.json` (parameters, measured rms, peak, crest
factor, 99 % bandwidth, centroid, sha256) and `PATH.png` (PSD). A file that would
clip is refused. See [Examples](#examples) for a ready-made set.

## Examples

`examples/gnss_set.sh` runs `jamwave.py` 18 times to build a standard set of L1
jamming waveforms (about 1 minute): 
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

`examples/hop_mt_set.sh [OUTDIR]` builds 12 files (about 1 minute) for testing
the CW defences of a COTS receiver (interference detection, notch filters), all
at 8 MSPS over +/- 1 MHz (the GPS C/A main lobe):

| Files | Waveform |
|---|---|
| `H-10us`, `H-100us`, `H-1ms`, `H-10ms`, `H-100ms` | CW hopping over 21 channels (-1 to +1 MHz, 100 kHz steps), random order, dwell 10 us to 100 ms. 10 us is much shorter than the 1 ms C/A code; 10 to 100 ms is long enough for loops and notch filters to follow. `H-10us` is low-passed to +/-1.2 MHz. |
| `HS-1ms` | The same channels swept in ascending order, 1 ms dwell |
| `MT2`, `MT4`, `MT8`, `MT16` | 2 / 4 / 8 / 16 tones spaced 2 MHz / N, Schroeder phases, the same total power. Past the receiver's number of notch filters the jamming should get worse sharply. |
| `MT21` | All 21 hop channels at once: the limit of fast hopping |
| `MT8c` | 8 tones 10 kHz apart around +200 kHz: one notch may cover all of them |

Hop files are at -6.02 dBFS (constant envelope, like CW), multi-tone files at
-15 dBFS rms. For a u-blox receiver, log UBX-MON-RF (`jamInd`, `jammingState`;
UBX-MON-HW on M8) with interference monitoring enabled, next to C/N0 and the
position.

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

