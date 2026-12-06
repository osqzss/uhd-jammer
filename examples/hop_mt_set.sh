#!/bin/bash
# Example waveform set for testing the CW defences of a COTS GNSS receiver
# (interference detection, notch filters), about 1 min. Each file has a .json
# sidecar and a .png PSD (needs matplotlib; add --no-png to skip).
# All at 8 MSPS, over the GPS C/A main lobe (+/- 1 MHz around the centre).
#
# Hopping CW: 21 channels from -1 to +1 MHz in 100 kHz steps (a multiple of
# 1 / dwell for every dwell here, so the phase is continuous at every hop).
#   H-10us ... H-100ms   random order, each channel once per round, dwell
#                        10 us / 100 us / 1 ms / 10 ms / 100 ms; the files are
#                        whole rounds of at least 1 s (2.1 s for 100 ms), so the
#                        order does not repeat inside a file. H-10us is also
#                        low-passed to +/- 1.2 MHz (switching sidebands).
#   HS-1ms               the same channels swept in ascending order, 1 ms dwell
# Multi-tone CW (Schroeder phases, the same total power for every N):
#   MT2 ... MT16         N = 2, 4, 8, 16 tones spaced 2 MHz / N, centred
#   MT21                 all 21 hop channels at once (the limit of fast hopping)
#   MT8c                 8 tones 10 kHz apart around +200 kHz (inside one notch?)
# Levels are the jamwave.py defaults: hop -6.02 dBFS (constant envelope, like CW),
# multitone -15 dBFS rms. Calibrate J/N per waveform at the device under test.
# Transmit one with, for example:
#   uhd_jammer.py --freq 1575.42e6 --waveform OUTDIR/H-1ms.sc16 --lo-offset=-6e6 ...
# Usage: examples/hop_mt_set.sh [OUTDIR]   (default ./waves)
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-waves}
PY=${PYTHON:-python3}
G="$HERE/jamwave.py"
mkdir -p "$OUT"

gen() { echo "+ $*"; "$PY" "$G" "$@"; }

HOP=(--hop-span 2e6 --hop-step 100e3 --rate 8e6)
gen hop "${HOP[@]}" --dwell 10e-6 --lowpass 1.2e6 --out "$OUT/H-10us"
gen hop "${HOP[@]}" --dwell 100e-6 --out "$OUT/H-100us"
gen hop "${HOP[@]}" --dwell 1e-3 --out "$OUT/H-1ms"
gen hop "${HOP[@]}" --dwell 10e-3 --out "$OUT/H-10ms"
gen hop "${HOP[@]}" --dwell 100e-3 --out "$OUT/H-100ms"
gen hop "${HOP[@]}" --dwell 1e-3 --order sweep --out "$OUT/HS-1ms"
for n in 2 4 8 16; do
    gen multitone --n-tones $n --spacing $((2000 / n))e3 --rate 8e6 --out "$OUT/MT$n"
done
gen multitone --n-tones 21 --spacing 100e3 --rate 8e6 --out "$OUT/MT21"
gen multitone --n-tones 8 --spacing 10e3 --offset 200e3 --rate 8e6 --out "$OUT/MT8c"
