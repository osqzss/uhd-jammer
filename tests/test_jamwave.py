#!/usr/bin/env python3
"""Tests of jamwave.py. No hardware.

Run: python3 tests/test_jamwave.py
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import jamwave as tw  # noqa: E402

RATE = 4e6


def load(base):
    q = np.fromfile(base + ".sc16", dtype="<i2")
    with open(base + ".json") as f:
        side = json.load(f)
    return q[0::2].astype(float) + 1j * q[1::2].astype(float), side, q


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, *argv):
        base = os.path.join(self.tmp.name, "w")
        rc = tw.main(list(argv) + ["--out", base, "--no-png"])
        return rc, base

    def test_noise_bandwidth_and_sidecar(self):
        for bw in (0.1e6, 0.5e6, 1e6, 2e6):
            with self.subTest(bw=bw):
                rc, base = self.make("noise", "--bw", str(bw), "--rate", str(RATE), "--length", "0.25")
                self.assertEqual(rc, 0)
                z, side, q = load(base)
                bw99, cen = tw.occupied(z, RATE)
                self.assertLess(abs(bw99 / bw - 1), 0.02, bw99)
                self.assertLess(abs(cen), bw * 0.02)
                self.assertAlmostEqual(side["rms_dbfs"], -15.0, delta=0.01)
                self.assertEqual(side["n"], len(z))
                self.assertEqual(side["bytes"], 4 * len(z))
                with open(base + ".sc16", "rb") as f:
                    self.assertEqual(side["sha256"], hashlib.sha256(f.read()).hexdigest())
                self.assertGreater(side["crest_db"], 8.0)      # Gaussian
                self.assertLess(side["peak_abs_iq"], 32767)

    def test_cw_constant_and_offset(self):
        rc, base = self.make("cw", "--offset", "200e3", "--rate", str(RATE), "--length", "0.01")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        self.assertAlmostEqual(side["rms_dbfs"], -6.02, delta=0.01)
        self.assertLess(side["crest_db"], 0.05)
        f = np.fft.fftfreq(len(z), 1 / RATE)
        self.assertAlmostEqual(f[np.argmax(abs(np.fft.fft(z)))], 200e3, delta=1.0)
        # loops without a seam: the phase step across the wrap equals the step inside
        d_in = np.angle(z[1] / z[0])
        d_wrap = np.angle(z[0] / z[-1])
        self.assertAlmostEqual(d_in, d_wrap, delta=1e-3)

    def test_chirp_instantaneous_frequency(self):
        span, period = 2e6, 1e-3
        rc, base = self.make("chirp", "--span", str(span), "--period", str(period), "--rate", str(RATE),
                             "--length", "0.0105")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        m = int(RATE * period)
        self.assertEqual(len(z) % m, 0)
        self.assertEqual(len(z), 11 * m)                       # rounded up to whole periods
        fi = np.angle(z[1:] * np.conj(z[:-1])) * RATE / (2 * np.pi)
        tp = (np.arange(len(fi)) % m) / RATE
        want = -span / 2 + span * tp / period
        inside = (np.arange(len(fi)) % m) != m - 1           # skip the wrap sample
        self.assertLess(abs(fi[inside] - want[inside]).max(), span / m + 2e3)
        self.assertLess(side["crest_db"], 0.1)
        bw99, _ = tw.occupied(z, RATE)
        self.assertLess(abs(bw99 / span - 1), 0.05)

    def test_fast_chirp(self):
        rc, base = self.make("chirp", "--span", "2e6", "--period", "10e-6", "--rate", str(RATE),
                             "--length", "0.01")
        self.assertEqual(rc, 0)
        z, _, _ = load(base)
        self.assertEqual(len(z) % 40, 0)

    def test_pn_chip_rate(self):
        rc, base = self.make("pn", "--no-filter", "--rate", "4.092e6", "--length", "0.01")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        self.assertEqual(side["samples_per_chip"], 4)
        s = np.sign(z.real)
        edges = np.flatnonzero(s[1:] != s[:-1]) + 1
        self.assertTrue(np.all(edges % 4 == 0))              # transitions only at chip boundaries
        self.assertAlmostEqual(len(edges) / (len(z) / 4), 0.5, delta=0.03)
        self.assertTrue(np.all(abs(z.imag) == 0))
        # filtered: main lobe, nulls at +/- chip rate
        rc, base = self.make("pn", "--rate", "4.092e6", "--length", "0.05")
        z, side, _ = load(base)
        f = np.fft.fftfreq(len(z), 1 / 4.092e6)
        pw = abs(np.fft.fft(z)) ** 2
        self.assertLess(pw[abs(f) > 1.03e6].sum() / pw.sum(), 1e-6)
        self.assertAlmostEqual(side["rms_dbfs"], -6.02, delta=0.01)

    def test_pn_needs_integer_samples_per_chip(self):
        rc, _ = self.make("pn", "--rate", "4e6")
        self.assertEqual(rc, 2)

    def test_pulsed(self):
        rc, base = self.make("noise", "--bw", "1e6", "--rate", str(RATE), "--pulse-period", "1e-3",
                             "--duty", "0.1", "--length", "0.02")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        pp = int(RATE * 1e-3)
        on = (np.arange(len(z)) % pp) < pp // 10
        self.assertEqual(len(z) % pp, 0)
        self.assertTrue(np.all(z[~on] == 0))
        self.assertAlmostEqual(side["duty_measured"], 0.1, places=6)
        self.assertAlmostEqual(side["rms_dbfs_on"], -15.0, delta=0.01)
        self.assertAlmostEqual(side["rms_dbfs"], -25.0, delta=0.05)

    def test_pulsed_cw(self):
        rc, base = self.make("cw", "--offset", "200e3", "--rate", str(RATE), "--pulse-period", "10e-3",
                             "--duty", "0.1", "--length", "0.05")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        self.assertEqual(len(z), 5 * 40000)

    def test_lowpass(self):
        rc, base = self.make("chirp", "--span", "2e6", "--period", "10e-6", "--rate", str(RATE),
                             "--length", "0.01", "--lowpass", "1.2e6")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        f = np.fft.fftfreq(len(z), 1 / RATE)
        pw = abs(np.fft.fft(z)) ** 2
        self.assertLess(pw[abs(f) > 1.21e6].sum() / pw.sum(), 1e-6)   # only rounding is left
        self.assertEqual(side["lowpass"], 1.2e6)
        self.assertAlmostEqual(side["rms_dbfs"], -6.02, delta=0.01)
        self.assertEqual(self.make("cw", "--rate", str(RATE), "--lowpass", "3e6")[0], 2)

    def test_clipping_refused(self):
        rc, base = self.make("noise", "--bw", "1e6", "--rate", str(RATE), "--rms-dbfs", "-3",
                             "--length", "0.1")
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(base + ".sc16"))

    def test_offset_must_loop(self):
        rc, _ = self.make("cw", "--offset", "123.456", "--rate", str(RATE), "--length", "0.001")
        self.assertEqual(rc, 2)
        rc, _ = self.make("cw", "--offset", "1000", "--rate", str(RATE), "--length", "0.0015")
        self.assertEqual(rc, 0)

    def tone_powers(self, z, freqs):
        """Share of the total power in the FFT bin of each frequency."""
        X = abs(np.fft.fft(z)) ** 2
        f = np.fft.fftfreq(len(z), 1 / RATE)
        return [X[np.argmin(abs(f - fk))] / X.sum() for fk in freqs], X, f

    def test_multitone_comb(self):
        rc, base = self.make("multitone", "--n-tones", "8", "--spacing", "250e3", "--rate", str(RATE),
                             "--length", "0.01")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        want = [(i - 3.5) * 250e3 for i in range(8)]
        self.assertEqual(side["tones_hz"], want)
        share, X, _ = self.tone_powers(z, want)
        self.assertAlmostEqual(sum(share), 1.0, delta=1e-4)      # nothing outside the tones
        for s in share:
            self.assertAlmostEqual(s, 1 / 8, delta=1e-3)
        for d in side["tone_power_db"]:
            self.assertAlmostEqual(d, -10 * np.log10(8), places=6)
        self.assertAlmostEqual(side["rms_dbfs"], -15.0, delta=0.01)
        self.assertLess(side["crest_db"], 4.0)                    # Schroeder phases
        # seam: the file played twice is the same tones (no spread from a jump at the wrap)
        share2, _, _ = self.tone_powers(np.concatenate([z, z]), want)
        self.assertAlmostEqual(sum(share2), 1.0, delta=1e-4)

    def test_multitone_phases_and_levels(self):
        rc, base = self.make("multitone", "--n-tones", "16", "--spacing", "125e3", "--phases", "zero",
                             "--rate", str(RATE), "--length", "0.002")
        self.assertEqual(rc, 0)
        _, side, _ = load(base)
        self.assertAlmostEqual(side["crest_db"], 10 * np.log10(16), delta=0.1)
        rc, base = self.make("multitone", "--tones=-300e3,100e3", "--tone-db", "0,-6", "--rate", str(RATE),
                             "--length", "0.002")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        share, _, _ = self.tone_powers(z, [-300e3, 100e3])
        self.assertAlmostEqual(10 * np.log10(share[1] / share[0]), -6.0, delta=0.01)
        self.assertAlmostEqual(side["tone_power_db"][0], 10 * np.log10(share[0]), delta=0.01)
        # random phases follow the seed
        a = self.make("multitone", "--n-tones", "4", "--spacing", "100e3", "--phases", "random",
                      "--rate", str(RATE), "--length", "0.001")[1]
        pa = load(a)[1]["tone_phases_rad"]
        b = self.make("multitone", "--n-tones", "4", "--spacing", "100e3", "--phases", "random",
                      "--seed", "2", "--rate", str(RATE), "--length", "0.001")[1]
        self.assertNotEqual(pa, load(b)[1]["tone_phases_rad"])

    def test_multitone_refused(self):
        r = str(RATE)
        self.assertEqual(self.make("multitone", "--rate", r)[0], 2)                                # no tones
        self.assertEqual(self.make("multitone", "--tones", "1e3,1e3", "--rate", r)[0], 2)          # repeated
        self.assertEqual(self.make("multitone", "--tones", "2.5e6", "--rate", r)[0], 2)            # outside
        self.assertEqual(self.make("multitone", "--tones", "1.5e6", "--offset", "1e6", "--rate", r)[0], 2)
        self.assertEqual(self.make("multitone", "--tones", "1e3,2e3", "--tone-db", "0", "--rate", r)[0], 2)
        self.assertEqual(self.make("multitone", "--tones", "1e3", "--n-tones", "2", "--spacing", "1e3",
                                   "--rate", r)[0], 2)
        self.assertEqual(self.make("multitone", "--tones", "123.456", "--rate", r, "--length", "0.001")[0], 2)
        self.assertEqual(self.make("multitone", "--n-tones", "21", "--spacing", "100e3", "--phases", "zero",
                                   "--rms-dbfs", "-6", "--rate", r, "--length", "0.001")[0], 2)   # clips

    def test_hop(self):
        dwell = 1e-3
        rc, base = self.make("hop", "--hop-span", "2e6", "--hop-step", "100e3", "--dwell", str(dwell),
                             "--rate", str(RATE), "--length", "0.05")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        m = int(RATE * dwell)
        chans = [(i - 10) * 100e3 for i in range(21)]
        self.assertEqual(side["hop_freqs_hz"], chans)
        self.assertEqual(side["hops"], 63)                       # whole rounds that fill 0.05 s
        self.assertEqual(len(z), 63 * m)
        seq = side["hop_sequence"]
        for r in range(3):                                       # each channel once per round
            self.assertEqual(sorted(seq[21 * r:21 * r + 21]), list(range(21)))
        for i in range(len(seq)):                                # no repeat, also across the wrap
            self.assertNotEqual(seq[i], seq[i - 1])
        self.assertLess(side["crest_db"], 0.05)
        # each dwell is one tone at its channel
        fi = np.angle(z[1:] * np.conj(z[:-1])) * RATE / (2 * np.pi)
        for h, c in enumerate(seq):
            self.assertLess(abs(fi[h * m:(h + 1) * m - 1] - chans[c]).max(), 50.0)   # int16 rounding
        # phase continuous at every hop and at the wrap: the step at a boundary is the
        # step of the channel that ends there
        zz = np.concatenate([z, z[:1]])
        for h, c in enumerate(seq):
            e = (h + 1) * m
            step = np.angle(zz[e] / zz[e - 1]) * RATE / (2 * np.pi)
            self.assertAlmostEqual(step, chans[c], delta=50.0)

    def test_hop_sweep_and_hops(self):
        rc, base = self.make("hop", "--hop-freqs=-200e3,0,300e3", "--dwell", "1e-4", "--order", "sweep",
                             "--hops", "6", "--rate", str(RATE), "--length", "0.0001")
        self.assertEqual(rc, 0)
        z, side, _ = load(base)
        self.assertEqual(side["hop_sequence"], [0, 1, 2, 0, 1, 2])
        self.assertEqual(len(z), 6 * 400)
        self.assertAlmostEqual(side["hop_rate_hz"], 1e4)
        # the same seed gives the same file, another seed another order
        a = load(self.make("hop", "--hop-span", "1e6", "--hop-step", "100e3", "--dwell", "1e-4",
                           "--rate", str(RATE), "--length", "0.001")[1])[1]
        b = load(self.make("hop", "--hop-span", "1e6", "--hop-step", "100e3", "--dwell", "1e-4",
                           "--rate", str(RATE), "--length", "0.001")[1])[1]
        c = load(self.make("hop", "--hop-span", "1e6", "--hop-step", "100e3", "--dwell", "1e-4",
                           "--seed", "7", "--rate", str(RATE), "--length", "0.001")[1])[1]
        self.assertEqual(a["sha256"], b["sha256"])
        self.assertNotEqual(a["hop_sequence"], c["hop_sequence"])

    def test_hop_long_sequence_left_out(self):
        rc, base = self.make("hop", "--hop-span", "200e3", "--hop-step", "100e3", "--dwell", "1e-5",
                             "--rate", str(RATE), "--length", "0.02")
        self.assertEqual(rc, 0)
        _, side, _ = load(base)
        self.assertEqual(side["hops"], 2001)
        self.assertIsInstance(side["hop_sequence"], str)

    def test_hop_refused(self):
        r = str(RATE)
        self.assertEqual(self.make("hop", "--hop-span", "2e6", "--hop-step", "100e3", "--rate", r)[0], 2)  # dwell
        self.assertEqual(self.make("hop", "--dwell", "1e-3", "--rate", r)[0], 2)                         # channels
        self.assertEqual(self.make("hop", "--hop-freqs", "1e3", "--dwell", "1e-3", "--rate", r)[0], 2)   # one
        self.assertEqual(self.make("hop", "--hop-freqs=-1500,1500", "--dwell", "1e-3", "--rate", r)[0], 2)
        self.assertEqual(self.make("hop", "--hop-span", "2e6", "--hop-step", "300e3", "--dwell", "1e-3",
                                   "--rate", r)[0], 2)                                                   # grid
        self.assertEqual(self.make("hop", "--hop-span", "5e6", "--hop-step", "100e3", "--dwell", "1e-3",
                                   "--rate", r)[0], 2)                                                   # outside
        self.assertEqual(self.make("hop", "--hop-freqs", "0,1e3", "--dwell", "1e-3", "--hops", "3",
                                   "--rate", r)[0], 2)                                                   # 2 ch, odd
        self.assertEqual(self.make("hop", "--hop-freqs", "0,1e3", "--dwell", "1.00001e-3", "--rate", r)[0], 2)

    def test_hop_order_no_repeats(self):
        rng = np.random.default_rng(3)
        for nch in (2, 3, 5, 21):
            for hops in (2, 3, 4, 7, 22, 43, 100):
                if nch == 2 and hops % 2:
                    continue
                with self.subTest(nch=nch, hops=hops):
                    s = tw.hop_order(nch, hops, "random", rng)
                    self.assertEqual(len(s), hops)
                    self.assertTrue(all(s[i] != s[i - 1] for i in range(hops)))

    def test_bad_args(self):
        self.assertEqual(self.make("noise", "--rate", str(RATE))[0], 2)                  # no bw
        self.assertEqual(self.make("noise", "--bw", "5e6", "--rate", str(RATE))[0], 2)   # bw >= rate
        self.assertEqual(self.make("chirp", "--span", "2e6", "--period", "1.1e-7", "--rate", str(RATE))[0], 2)
        self.assertEqual(self.make("cw", "--rate", str(RATE), "--pulse-period", "1e-3", "--duty", "1.5")[0], 2)


class Quantize(unittest.TestCase):
    def test_level_exact(self):
        x = np.exp(2j * np.pi * 0.01 * np.arange(1000))
        q = tw.quantize(x, -6.0206)
        z = q[0::2] + 1j * q[1::2].astype(float)
        self.assertAlmostEqual(abs(z).max(), 16384, delta=1)


if __name__ == "__main__":
    unittest.main()
