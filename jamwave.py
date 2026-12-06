#!/usr/bin/env python3
"""jamwave: jammer waveform files for uhd_jammer.py --waveform.

Writes OUT.sc16 (interleaved int16 I/Q, little endian), OUT.json (sidecar with
all parameters, measured values and sha256) and OUT.png (PSD, needs matplotlib;
skip with --no-png).

Kinds:
  cw      a tone at --offset from the centre (0 = on the centre)
  noise   band-limited complex Gaussian noise; --bw is the 99 % power bandwidth
          (brick-wall of width bw / 0.99, applied over the whole file)
  pn      random BPSK at --chip-rate (default 1.023e6); integer samples per chip;
          filtered to the main lobe +/- chip rate unless --no-filter
  chirp   linear sawtooth from -span/2 to +span/2 in --period, integer samples
          per period; the phase is continuous at the wrap
  multitone
          tones at --tones F1,F2,... (Hz from the centre), or a comb of --n-tones N
          spaced --spacing HZ and centred on 0; --tone-db L1,L2,... sets the
          relative level of each tone (default equal); --phases schroeder (default,
          low crest factor), zero or random (from --seed). Each tone makes whole
          cycles in the file. The sidecar gives each tone's share of the power.
  hop     a CW tone hopping over channels --hop-freqs F1,F2,... or a grid of
          --hop-step HZ over --hop-span HZ centred on 0, staying --dwell S on each
          (integer samples). Every channel must be a multiple of 1 / dwell, so each
          dwell holds whole cycles and the phase is continuous at every hop and at
          the wrap. --order random (default: each channel once per round, in a
          seeded order, never the same channel twice in a row) or sweep (ascending).
          --hops sets the hops of one cycle; by default whole rounds that fill
          --length, so the sequence does not repeat inside the file.
Options for every kind:
  --pulse-period S --duty D  gate the waveform: on for the first D x period of
                             every period; the level is the level during the pulse
  --offset HZ                shift the whole waveform (for cw: the tone)
  --lowpass HZ               brick-wall to +/- HZ around the centre after gating
                             and offset (over the whole file, so it still loops);
                             for the line spectrum of a fast chirp and the gating
                             sidebands of short pulses

Every filter acts on the whole file in the frequency domain, and the file length
is a whole number of all periods (chirp, pulse, chip, and the offset tone), so
the file loops without a seam. --length is rounded up to that.

Level: --rms-dbfs, dBFS against 32768 (a constant baseband of 0.5 in fc32 is
-6.02 dBFS, the uhd_jammer.py CW default). Defaults -15 for noise (about 12 dB
of headroom for the Gaussian peaks) and multitone, -6.02 otherwise.
The file is refused if any I or Q sample would exceed 32767 in magnitude.

Write a list that starts with a minus sign with "=", e.g. --tones=-500e3,500e3.

Usage: jamwave.py noise --bw 1e6 --rate 4e6 --out waves/N1
       jamwave.py multitone --n-tones 8 --spacing 250e3 --rate 8e6 --out waves/MT8
       jamwave.py hop --hop-span 2e6 --hop-step 100e3 --dwell 1e-3 --rate 8e6 --out waves/H1ms
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import sys
from fractions import Fraction

import numpy as np

FULL = 32768.0
LIMIT = 32767
KINDS = ("cw", "noise", "pn", "chirp", "multitone", "hop")
PHASES = ("schroeder", "zero", "random")
ORDERS = ("random", "sweep")
VERSION = 2
MAX_SEQ_IN_SIDECAR = 1000   # longer hop sequences are left out (uhd_jammer.py logs the sidecar)
CW_DBFS = 20 * math.log10(0.5)     # the uhd_jammer.py CW: constant 0.5 in fc32


def as_int(x, what):
    """x as an int if it is within 1e-6 of one, else ValueError."""
    r = round(x)
    if r < 1 or abs(x - r) > 1e-6 * max(1.0, abs(x)):
        raise ValueError("%s is %.9g, not a whole number of samples" % (what, x))
    return int(r)


def lcm(a, b):
    return a * b // math.gcd(a, b)


def tone_fraction(freq, rate, max_samples, what="offset"):
    """freq / rate as a Fraction whose denominator (the samples after which
    exp(j 2 pi freq n / rate) repeats) is at most max_samples. ValueError if there is
    none with a phase error at the wrap over max_samples of at most 1e-6 cycles."""
    if freq == 0:
        return Fraction(0)
    fr = Fraction(freq / rate).limit_denominator(int(max_samples))
    if fr == 0 or abs(float(fr) - freq / rate) * max_samples > 1e-6:
        raise ValueError("%s %.6g Hz does not make whole cycles within --length; choose a frequency "
                         "with a period that divides the file" % (what, freq))
    return fr


def offset_period(offset, rate, max_samples):
    """Samples after which exp(j 2 pi offset n / rate) repeats (see tone_fraction)."""
    return tone_fraction(offset, rate, max_samples).denominator


def tone(fr, n):
    """exp(j 2 pi fr k) for k = 0 .. n-1, with the phase taken modulo one cycle in
    integers, so it is exact however long the file is."""
    k = (np.arange(n, dtype=np.int64) * fr.numerator) % fr.denominator
    return np.exp(2j * np.pi * k / fr.denominator)


def parse_list(text, what):
    """'a,b,c' -> list of floats. ValueError if empty or not numbers."""
    try:
        v = [float(x) for x in text.split(",")]
    except ValueError:
        raise ValueError("%s '%s' is not a comma-separated list of numbers" % (what, text))
    if not v or not all(math.isfinite(x) for x in v):
        raise ValueError("%s '%s' has values that are not finite" % (what, text))
    return v


def schroeder_phases(powers):
    """Schroeder (1970) phases for tones of relative powers p_k (summed to 1):
    phi_k = -2 pi sum_{l<k} (k - l) p_l. For equal powers -pi k (k - 1) / N."""
    p = np.asarray(powers, float) / np.sum(powers)
    return np.array([-2 * np.pi * sum((k - l) * p[l] for l in range(k)) for k in range(len(p))])


def hop_order(nch, hops, order, rng):
    """Channel indices for one cycle of hops. random: whole seeded permutations
    (the last one cut short if hops is not a multiple of nch), never the same
    channel twice in a row, also across the wrap; sweep: 0, 1, .. nch-1, 0, ..."""
    if order == "sweep":
        return [i % nch for i in range(hops)]
    if nch == 2 and hops % 2:
        raise ValueError("random order over 2 channels needs an even --hops")
    seq = []
    while len(seq) < hops:
        take = min(nch, hops - len(seq))
        last_round = len(seq) + take == hops
        for _ in range(1000):
            perm = [int(i) for i in rng.permutation(nch)[:take]]
            if seq and perm[0] == seq[-1]:
                continue
            if last_round and len(seq) + len(perm) > 1 and perm[-1] == (seq or perm)[0]:
                continue
            break
        else:
            raise ValueError("no random hop order without repeats; use more channels or --order sweep")
        seq += perm
    return seq


def brickwall(x, rate, lo, hi):
    """Keep the bins with lo <= f <= hi (Hz) of the whole-file FFT."""
    f = np.fft.fftfreq(len(x), 1.0 / rate)
    X = np.fft.fft(x)
    X[(f < lo) | (f > hi)] = 0
    return np.fft.ifft(X)


def generate(kind, rate, length, seed=1, bw=None, chip_rate=1.023e6, pn_filter=True, span=None,
             period=None, offset=0.0, pulse_period=None, duty=None, lowpass=None,
             tones=None, tone_db=None, phases="schroeder", dwell=None, hop_freqs=None,
             order="random", hops=None):
    """Return (complex baseband at unit rms during the pulse, params dict, on mask).
    tones and hop_freqs are lists of Hz from the centre (before offset)."""
    if kind not in KINDS:
        raise ValueError("unknown kind '%s'" % kind)
    p = {"kind": kind, "rate": rate, "offset": offset, "seed": seed}
    want = max(1, int(round(length * rate)))
    per = offset_period(offset, rate, want)
    rng = np.random.default_rng(seed)

    def in_band(freqs, what):
        for f in freqs:
            if not abs(f + offset) < rate / 2:
                raise ValueError("%s %.6g Hz (with the offset %.6g Hz) is not inside +/- rate / 2"
                                 % (what, f, offset))

    if kind == "multitone":
        if not tones:
            raise ValueError("multitone needs --tones or --n-tones and --spacing")
        if len(set(tones)) != len(tones):
            raise ValueError("multitone: the tones are not all different")
        in_band(tones, "tone")
        if tone_db is None:
            tone_db = [0.0] * len(tones)
        if len(tone_db) != len(tones):
            raise ValueError("--tone-db has %d values for %d tones" % (len(tone_db), len(tones)))
        if phases not in PHASES:
            raise ValueError("unknown --phases '%s'" % phases)
        fracs = [tone_fraction(f, rate, want, "tone") for f in tones]
        for fr in fracs:
            per = lcm(per, fr.denominator)
        amp = 10 ** (np.asarray(tone_db, float) / 20)
        pw = amp ** 2 / (amp ** 2).sum()
        if phases == "schroeder":
            ph = schroeder_phases(pw)
        elif phases == "zero":
            ph = np.zeros(len(tones))
        else:
            ph = rng.uniform(0, 2 * np.pi, len(tones))
        ph = np.mod(ph, 2 * np.pi)
        p.update(tones_hz=list(tones), tone_db=list(tone_db), phases=phases,
                 tone_phases_rad=[float(x) for x in ph],
                 tone_power_db=[float(10 * np.log10(x)) for x in pw])
    elif kind == "hop":
        if not hop_freqs or dwell is None:
            raise ValueError("hop needs --dwell and --hop-freqs or --hop-span and --hop-step")
        if len(hop_freqs) < 2 or len(set(hop_freqs)) != len(hop_freqs):
            raise ValueError("hop needs at least 2 different channels")
        if order not in ORDERS:
            raise ValueError("unknown --order '%s'" % order)
        in_band(hop_freqs, "hop channel")
        m = as_int(rate * dwell, "dwell x rate")
        cyc = []
        for f in hop_freqs:
            c = f * m / rate
            if abs(c - round(c)) > 1e-6 * max(1.0, abs(c)):
                raise ValueError("hop channel %.6g Hz is not a multiple of 1 / dwell = %.6g Hz"
                                 % (f, rate / m))
            cyc.append(int(round(c)))
        nch = len(hop_freqs)
        if hops is None:
            hops = nch * max(1, int(math.ceil(want / (nch * m))))
        if hops < 2:
            raise ValueError("--hops must be at least 2")
        seq = hop_order(nch, hops, order, rng)
        per = lcm(per, hops * m)
        p.update(hop_freqs_hz=list(hop_freqs), dwell=dwell, dwell_samples=m, order=order, hops=hops,
                 hop_rate_hz=rate / m, cycle_s=hops * m / rate)
        if hops <= MAX_SEQ_IN_SIDECAR:
            p["hop_sequence"] = seq
        else:
            p["hop_sequence"] = "left out (%d hops); generate() with the same arguments gives it" % hops
    if kind == "noise":
        if not bw or bw <= 0 or bw / 0.99 >= rate:
            raise ValueError("noise needs 0 < bw / 0.99 < rate")
        p["bw"] = bw
    elif kind == "pn":
        spc = as_int(rate / chip_rate, "rate / chip rate")
        per = lcm(per, spc)
        if pn_filter and 2 * chip_rate >= rate:
            raise ValueError("the main-lobe filter needs rate > 2 x chip rate")
        p.update(chip_rate=chip_rate, samples_per_chip=spc, pn_filter=pn_filter)
    elif kind == "chirp":
        if not span or not period:
            raise ValueError("chirp needs --span and --period")
        if span >= rate:
            raise ValueError("chirp span must be below the rate")
        per = lcm(per, as_int(rate * period, "chirp period x rate"))
        p.update(span=span, period=period)
    if pulse_period is not None:
        if duty is None or not 0 < duty < 1:
            raise ValueError("pulsed needs 0 < duty < 1")
        pp = as_int(rate * pulse_period, "pulse period x rate")
        as_int(rate * pulse_period * duty, "pulse on time x rate")
        per = lcm(per, pp)
        p.update(pulse_period=pulse_period, duty=duty)
    n = int(math.ceil(round(length * rate, 6) / per)) * per
    if offset:
        offset_period(offset, rate, n)      # phase error over the final length
    p.update(n=n, length=n / rate, loop_period_samples=per)
    t = np.arange(n) / rate
    if kind == "cw":
        x = np.ones(n, complex)
    elif kind == "noise":
        x = rng.standard_normal(n) + 1j * rng.standard_normal(n)
        x = brickwall(x, rate, -bw / 0.99 / 2, bw / 0.99 / 2)
    elif kind == "pn":
        chips = rng.integers(0, 2, n // spc) * 2 - 1
        x = np.repeat(chips, spc).astype(complex)
        if pn_filter:
            x = brickwall(x, rate, -chip_rate, chip_rate)
    elif kind == "chirp":
        m = as_int(rate * period, "chirp period x rate")
        tp = np.arange(m) / rate
        ph = 2 * np.pi * (-span / 2 * tp + span / (2 * period) * tp ** 2)
        x = np.tile(np.exp(1j * ph), n // m)
    elif kind == "multitone":
        x = np.zeros(n, complex)
        for fr, a, phi in zip(fracs, amp, ph):
            x += a * np.exp(1j * phi) * tone(fr, n)
    elif kind == "hop":
        seg = {}
        k = np.arange(m, dtype=np.int64)
        for i in set(seq):
            seg[i] = np.exp(2j * np.pi * ((k * cyc[i]) % m) / m)
        x = np.tile(np.concatenate([seg[i] for i in seq]), n // (hops * m))
    if offset:
        x = x * np.exp(2j * np.pi * offset * t)
    on = np.ones(n, bool)
    if pulse_period is not None:
        pp = as_int(rate * pulse_period, "pulse period x rate")
        k = as_int(rate * pulse_period * duty, "pulse on time x rate")
        on = (np.arange(n) % pp) < k
        x = x * on
    if lowpass is not None:
        if not 0 < lowpass < rate / 2:
            raise ValueError("--lowpass must be between 0 and rate / 2")
        x = brickwall(x, rate, -lowpass, lowpass)
        p["lowpass"] = lowpass
    x = x / np.sqrt((abs(x[on]) ** 2).mean())
    return x, p, on


def occupied(x, rate, frac=0.99):
    """(99 % bandwidth, power centroid) from the whole-file periodogram, in Hz."""
    f = np.fft.fftshift(np.fft.fftfreq(len(x), 1.0 / rate))
    pw = np.fft.fftshift(abs(np.fft.fft(x)) ** 2)
    c = np.cumsum(pw) / pw.sum()
    lo = f[np.searchsorted(c, (1 - frac) / 2)]
    hi = f[np.searchsorted(c, 1 - (1 - frac) / 2)]
    return float(hi - lo), float((f * pw).sum() / pw.sum())


def quantize(x, rms_dbfs):
    """Scale to rms_dbfs (during the pulse) and round to int16. ValueError on clipping."""
    a = FULL * 10 ** (rms_dbfs / 20)
    y = x * a
    peak = max(abs(y.real).max(), abs(y.imag).max())
    if np.round(peak) > LIMIT:
        raise ValueError("clipping: the largest I/Q sample would be %.0f (limit %d) at %.2f dBFS rms; "
                         "lower --rms-dbfs" % (peak, LIMIT, rms_dbfs))
    q = np.empty(2 * len(y), "<i2")
    q[0::2] = np.round(y.real)
    q[1::2] = np.round(y.imag)
    return q


def stats(q, on, rate):
    z = q[0::2].astype(float) + 1j * q[1::2].astype(float)
    pw = abs(z) ** 2
    bw99, cen = occupied(z, rate)
    return {
        "rms_dbfs": 10 * np.log10(pw.mean() / FULL ** 2),
        "rms_dbfs_on": 10 * np.log10(pw[on].mean() / FULL ** 2),
        "peak_abs_iq": int(abs(q.astype(int)).max()),
        "peak_dbfs": 10 * np.log10(pw.max() / FULL ** 2),
        "crest_db": 10 * np.log10(pw.max() / pw[on].mean()),
        "bw99_hz": bw99,
        "centroid_hz": cen,
        "duty_measured": float(on.mean()),
    }


def psd(z, rate, seg=4096):
    """Averaged Hann periodogram, dB relative to full scale per bin; (f, dB)."""
    nseg = max(1, len(z) // seg)
    seg = min(seg, len(z))
    w = np.hanning(seg)
    X = np.fft.fft(z[:nseg * seg].reshape(nseg, seg) * w, axis=1)
    p = (abs(X) ** 2).mean(axis=0) / (FULL ** 2 * (w ** 2).sum())
    f = np.fft.fftshift(np.fft.fftfreq(seg, 1.0 / rate))
    return f, 10 * np.log10(np.fft.fftshift(p) + 1e-30)


def write_png(path, q, rate, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    z = q[0::2].astype(float) + 1j * q[1::2].astype(float)
    f, db = psd(z, rate)
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.plot(f / 1e6, db, lw=0.8)
    ax.set_xlabel("Frequency from the centre (MHz)")
    ax.set_ylabel("dB full scale per bin (Hann, 4096)")
    ax.set_title(title)
    ax.grid(True, alpha=0.4)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def grid(n, step):
    """n frequencies step apart, centred on 0."""
    return [(i - (n - 1) / 2) * step for i in range(n)]


def lists(a):
    """(tones, tone_db, hop_freqs) from the multitone and hop options."""
    tones = tone_db = hop_freqs = None
    if a.tones is not None and (a.n_tones is not None or a.spacing is not None):
        raise ValueError("give --tones or --n-tones and --spacing, not both")
    if a.tones is not None:
        tones = parse_list(a.tones, "--tones")
    elif a.n_tones is not None or a.spacing is not None:
        if a.n_tones is None or a.n_tones < 1 or (a.n_tones > 1 and not (a.spacing or 0) > 0):
            raise ValueError("--n-tones needs N >= 1 and --spacing > 0")
        tones = grid(a.n_tones, a.spacing or 0.0)
    if a.tone_db is not None:
        tone_db = parse_list(a.tone_db, "--tone-db")
    if a.hop_freqs is not None and (a.hop_span is not None or a.hop_step is not None):
        raise ValueError("give --hop-freqs or --hop-span and --hop-step, not both")
    if a.hop_freqs is not None:
        hop_freqs = parse_list(a.hop_freqs, "--hop-freqs")
    elif a.hop_span is not None or a.hop_step is not None:
        if not (a.hop_span or 0) > 0 or not (a.hop_step or 0) > 0:
            raise ValueError("--hop-span and --hop-step must both be > 0")
        k = a.hop_span / a.hop_step
        if abs(k - round(k)) > 1e-9 * k:
            raise ValueError("--hop-span is not a whole number of --hop-step")
        hop_freqs = grid(int(round(k)) + 1, a.hop_step)
    return tones, tone_db, hop_freqs


def main(argv=None):
    ap = argparse.ArgumentParser(prog="jamwave", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=KINDS)
    ap.add_argument("--rate", type=float, required=True, help="sample rate in Hz")
    ap.add_argument("--length", type=float, default=1.0, help="seconds, rounded up to whole periods")
    ap.add_argument("--out", required=True, help="path without extension")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--bw", type=float, help="noise: 99 %% bandwidth in Hz")
    ap.add_argument("--chip-rate", type=float, default=1.023e6)
    ap.add_argument("--no-filter", action="store_true", help="pn: rectangular chips")
    ap.add_argument("--span", type=float, help="chirp: span in Hz")
    ap.add_argument("--period", type=float, help="chirp: sweep period in s")
    ap.add_argument("--tones", help="multitone: F1,F2,... in Hz from the centre")
    ap.add_argument("--n-tones", type=int, help="multitone: N tones centred on 0 ...")
    ap.add_argument("--spacing", type=float, help="multitone: ... spaced this many Hz")
    ap.add_argument("--tone-db", help="multitone: L1,L2,... relative levels in dB")
    ap.add_argument("--phases", choices=PHASES, default="schroeder", help="multitone tone phases")
    ap.add_argument("--hop-freqs", help="hop: channels F1,F2,... in Hz from the centre")
    ap.add_argument("--hop-span", type=float, help="hop: grid from -span/2 to +span/2 ...")
    ap.add_argument("--hop-step", type=float, help="hop: ... in steps of this many Hz")
    ap.add_argument("--dwell", type=float, help="hop: seconds on each channel")
    ap.add_argument("--order", choices=ORDERS, default="random")
    ap.add_argument("--hops", type=int, help="hop: hops in one cycle (default: fill --length)")
    ap.add_argument("--offset", type=float, default=0.0, help="Hz from the centre")
    ap.add_argument("--pulse-period", type=float)
    ap.add_argument("--duty", type=float)
    ap.add_argument("--lowpass", type=float, help="brick-wall to +/- HZ around the centre")
    ap.add_argument("--rms-dbfs", type=float, help="rms level during the pulse")
    ap.add_argument("--no-png", action="store_true")
    a = ap.parse_args(argv)
    rms = a.rms_dbfs if a.rms_dbfs is not None else (-15.0 if a.kind in ("noise", "multitone") else CW_DBFS)
    try:
        tones, tone_db, hop_freqs = lists(a)
        x, p, on = generate(a.kind, a.rate, a.length, a.seed, a.bw, a.chip_rate, not a.no_filter,
                            a.span, a.period, a.offset, a.pulse_period, a.duty, a.lowpass,
                            tones=tones, tone_db=tone_db, phases=a.phases, dwell=a.dwell,
                            hop_freqs=hop_freqs, order=a.order, hops=a.hops)
        q = quantize(x, rms)
    except ValueError as e:
        print("REFUSED: %s" % e, file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    data = q.tobytes()
    with open(a.out + ".sc16", "wb") as f:
        f.write(data)
    p.update(stats(q, on, a.rate))
    p.update(format="sc16 interleaved int16 I/Q, little endian", full_scale=FULL, rms_dbfs_target=rms,
             file=os.path.basename(a.out + ".sc16"), bytes=len(data),
             sha256=hashlib.sha256(data).hexdigest(), generator="jamwave v%d" % VERSION,
             command=" ".join(sys.argv if argv is None else ["jamwave.py"] + list(argv)),
             created=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    with open(a.out + ".json", "w") as f:
        json.dump(p, f, indent=1, sort_keys=True)
        f.write("\n")
    msg = ("%s: %d samples (%.3f s) at %.0f Hz, rms %.2f dBFS (%.2f in the pulse), crest %.1f dB, "
           "peak %d, bw99 %.0f Hz" % (a.out, p["n"], p["length"], a.rate, p["rms_dbfs"], p["rms_dbfs_on"],
                                      p["crest_db"], p["peak_abs_iq"], p["bw99_hz"]))
    if not a.no_png:
        write_png(a.out + ".png", q, a.rate, "%s: %s" % (os.path.basename(a.out), a.kind))
        msg += ", PSD in %s.png" % a.out
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
