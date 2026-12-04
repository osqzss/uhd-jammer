#!/bin/bash
# Example waveform set for GNSS L1 jamming tests, about 1 min. Each file has a
# .json sidecar and a .png PSD (needs matplotlib; add --no-png to skip).
# Rates: 8 MSPS (4 x the widest 2 MHz), 8.184 MSPS for PN (8 samples per chip),
# 16 MSPS for 5 and 10 MHz noise. Pulsed CW is a tone at +200 kHz from the
# centre. The fast chirp and the 0.1 ms pulses are limited to +/- 1.2 MHz
# (--lowpass), so their line spectrum and gating sidebands stay near the centre.
# Transmit one with, for example:
#   uhd_jammer.py --freq 1575.42e6 --waveform OUTDIR/N1.sc16 --lo-offset=-6e6 ...
# Usage: examples/gnss_set.sh [OUTDIR]   (default ./waves)
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-waves}
PY=${PYTHON:-python3}
G="$HERE/jamwave.py"
mkdir -p "$OUT"

gen() { echo "+ $*"; "$PY" "$G" "$@"; }

for b in 0.1 0.5 1 2; do
    gen noise --bw ${b}e6 --rate 8e6 --out "$OUT/N$b"
done
gen pn --rate 8.184e6 --out "$OUT/PN"
gen chirp --span 2e6 --period 10e-6 --rate 8e6 --lowpass 1.2e6 --out "$OUT/CH-f"
gen chirp --span 2e6 --period 1e-3 --rate 8e6 --out "$OUT/CH-m"
gen chirp --span 2e6 --period 100e-3 --rate 8e6 --out "$OUT/CH-s"
for p in 0.1 1 10 100; do
    lp=()
    [ "$p" = 0.1 ] && lp=(--lowpass 1.2e6)
    gen cw --offset 200e3 --rate 8e6 --pulse-period ${p}e-3 --duty 0.1 "${lp[@]}" --out "$OUT/P-CW-${p}ms"
    gen noise --bw 1e6 --rate 8e6 --pulse-period ${p}e-3 --duty 0.1 "${lp[@]}" --out "$OUT/P-N1-${p}ms"
done
for b in 5 10; do
    gen noise --bw ${b}e6 --rate 16e6 --length 0.5 --out "$OUT/N$b"
done
