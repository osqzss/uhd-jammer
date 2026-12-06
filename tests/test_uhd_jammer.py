#!/usr/bin/python3
"""Tests of uhd_jammer.py without a USRP and without RF.

The uhd module is replaced by a stand-in that records every call. The stand-in
only has the calls the script uses; it says nothing about the real device.

Run: python3 tests/test_uhd_jammer.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(HERE, "uhd_jammer.py")
sys.path.insert(0, HERE)
import uhd_jammer as tj  # noqa: E402

FAKE = r'''
import json, os, time
D = os.environ["FAKE_DIR"]

def rec(op, **kw):
    kw["op"] = op
    with open(os.path.join(D, "calls"), "a") as f:
        f.write(json.dumps(kw) + "\n")

def flag(name):
    return os.path.exists(os.path.join(D, name))

class _Range:
    def __init__(self, a, b, c=0.0): self.a, self.b, self.c = a, b, c
    def start(self): return self.a
    def stop(self): return self.b
    def step(self): return self.c

class _Res:
    def __init__(self, f, lo=0.0):
        if lo is None or flag("ignore_lo_off"):
            lo = 0.0
        self.actual_rf_freq, self.actual_dsp_freq = f + lo, -lo

class _Stream:
    def __init__(self): self.n = 0; self.ev = 0
    def recv_async_msg(self, md, timeout):
        if flag("underflows") and self.ev < 3:
            self.ev += 1
            md.event_code = types.TXMetadataEventCode.underflow
            return True
        time.sleep(0.01)
        return False
    def send(self, buf, md, timeout=0.1):
        if md.end_of_burst:
            rec("eob")
            return buf.shape[1]
        if md.start_of_burst:
            rec("sob", ampl=float(abs(buf[0, 0])))
        if flag("record_data"):
            with open(os.path.join(D, "data"), "ab") as f:
                f.write(buf.astype("complex64").tobytes())
        self.n += 1
        if flag("fail_send") and self.n > 3:
            raise RuntimeError("fake send failure")
        time.sleep(0.01)
        return buf.shape[1]

class _Prop:
    def __init__(self, v): self.v = v
    def get(self): return self.v

class _Tree:
    # /mboards/0/usb_version as UHD b200_impl.cpp creates it: 3, 2 with flag usb2,
    # absent with flag no_usb (a device that is not on USB)
    def list(self, path): return ["0"]
    def exists(self, path):
        return path == "/mboards/0/usb_version" and not flag("no_usb")
    def access_int(self, path):
        if not self.exists(path):
            raise RuntimeError("LookupError: Path not found: " + path)
        return _Prop(2 if flag("usb2") else 3)

class _Usrp:
    def get_tree(self): return _Tree()
    def __init__(self, args):
        if flag("no_device"):
            raise RuntimeError("LookupError: KeyError: No devices found for ----->")
        rec("open", args=args)
        self.gain, self.freq, self.rate, self.ant = 40.0, 0.0, 0.0, "TX/RX"
    def get_pp_string(self): return "Fake B206mini"
    def get_tx_gain_range(self, ch): return _Range(0.0, 89.75, 0.25)
    def get_tx_antennas(self, ch): return ["TX/RX"]
    def get_tx_freq_range(self, ch): return _Range(22e6, 6e9)
    def get_tx_rates(self, ch): return _Range(1e5, 61.44e6)
    def set_tx_gain(self, g, ch):
        rec("gain", gain=g)
        if not flag("stuck_gain"):
            self.gain = g
    def get_tx_gain(self, ch): return self.gain
    def set_tx_antenna(self, a, ch): self.ant = a; rec("ant", ant=a)
    def get_tx_antenna(self, ch): return self.ant
    def set_tx_rate(self, r, ch): self.rate = r; rec("rate", rate=r)
    def get_tx_rate(self, ch): return self.rate
    def set_tx_freq(self, req, ch):
        self.freq = req.f
        rec("freq", freq=req.f, lo_off=req.lo)
        return _Res(req.f, req.lo)
    def get_tx_freq(self, ch): return self.freq
    def get_tx_stream(self, sa): rec("stream", channels=list(sa.channels)); return _Stream()

class _MD:
    def __init__(self): self.start_of_burst = False; self.end_of_burst = False

class _TR:
    def __init__(self, f, lo=None): self.f, self.lo = f, lo

class _AMD:
    def __init__(self): self.event_code = None

class _Codes:
    burst_ack, underflow, seq_error, time_error, underflow_in_packet, seq_error_in_packet = 1, 2, 4, 8, 16, 32

class _SA:
    def __init__(self, a, b): self.cpu, self.otw, self.channels = a, b, []

class usrp:
    MultiUSRP = _Usrp
    StreamArgs = _SA

class types:
    TXMetadata = _MD
    TuneRequest = _TR
    TXAsyncMetadata = _AMD
    TXMetadataEventCode = _Codes
'''

FREQ = ["--freq", "1575.62e6"]
ON = FREQ + ["--on", "--ext-att", "60", "--max-gain", "50"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        os.mkdir(os.path.join(self.d, "uhd"))
        with open(os.path.join(self.d, "uhd", "__init__.py"), "w") as f:
            f.write(FAKE)
        self.env = dict(os.environ, FAKE_DIR=self.d, PYTHONPATH=self.d)

    def tearDown(self):
        self.tmp.cleanup()

    def flag(self, name):
        open(os.path.join(self.d, name), "w").close()

    def calls(self):
        try:
            with open(os.path.join(self.d, "calls")) as f:
                return [json.loads(x) for x in f]
        except FileNotFoundError:
            return []

    def run_j(self, args, stdin=b"", timeout=30):
        if "--freq" not in args:
            args = FREQ + list(args)
        p = subprocess.run([sys.executable, SCRIPT, *args], input=stdin, capture_output=True,
                           env=self.env, timeout=timeout)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def popen(self, args):
        if "--freq" not in args:
            args = FREQ + list(args)
        return subprocess.Popen([sys.executable, SCRIPT, *args], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)

    @staticmethod
    def close(p):
        for f in (p.stdin, p.stdout, p.stderr):
            f.close()

    def assert_off(self, out):
        """The last gain write is the minimum, after the last end of burst or with no burst."""
        self.assertIn("JAMMER OFF: burst ended", out)
        c = self.calls()
        self.assertEqual(c[-1], {"op": "gain", "gain": 0.0})
        ops = [x["op"] for x in c]
        self.assertEqual(ops.count("sob"), ops.count("eob"))
        if "sob" in ops:
            last_sob = len(ops) - 1 - ops[::-1].index("sob")
            self.assertIn("eob", ops[last_sob:])


class Parsing(unittest.TestCase):
    def test_schedule(self):
        self.assertEqual(tj.parse_schedule("0:off,10:30,20.5:42.25,30:quit"),
                         [(0.0, "off"), (10.0, 30.0), (20.5, 42.25), (30.0, "quit")])
        self.assertEqual(tj.parse_schedule(""), [])

    def test_bad_schedules(self):
        for s in ("10", "10:30:1", "a:30", "10:x", "10:30,10:40", "10:30,5:40", "-1:30", "1:nan", "1:inf"):
            with self.assertRaises(ValueError, msg=s):
                tj.parse_schedule(s)


class Refusals(Base):
    def refused(self, args, text):
        rc, out, err = self.run_j(args)
        self.assertEqual(rc, 2, out + err)
        self.assertIn("REFUSED", err)
        self.assertIn(text, err)
        self.assertEqual(self.calls(), [])     # the device was never opened

    def test_on_needs_statements(self):
        self.refused(["--on"], "--ext-att and --max-gain")
        self.refused(["--on", "--ext-att", "60"], "--ext-att and --max-gain")
        self.refused(["--on", "--max-gain", "50"], "--ext-att and --max-gain")

    def test_ext_att_floor(self):
        self.refused(["--on", "--ext-att", "39.9", "--max-gain", "50"], "below 40")
        self.refused(["--on", "--ext-att", "19", "--max-gain", "50", "--min-ext-att", "20"], "below 20")
        self.refused(["--min-ext-att", "-1"], "--min-ext-att")

    def test_gain_above_max(self):
        self.refused(ON + ["--gain", "50.25"], "above --max-gain")
        self.refused(ON + ["--schedule", "1:20,2:51"], "above --max-gain")

    def test_other(self):
        self.refused(["--ext-att", "60"], "only used with --on")
        self.refused(["--gain", "quit"], "makes no sense")
        self.refused(["--schedule", "5:30,1:20"], "increasing")
        self.refused(["--freq", "1.2e9"], "is not inside L1")
        self.refused(["--ampl", "0.9"], "--ampl")


class DryRun(Base):
    def test_dry_run_does_not_tune_or_stream(self):
        rc, out, err = self.run_j(["--gain", "30", "--schedule", "1:40,2:off"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("dry run: nothing tuned", out)
        self.assertNotIn("JAMMER OFF", out)
        ops = [x["op"] for x in self.calls()]
        self.assertEqual(ops, ["open", "gain", "gain"])
        self.assertIn("TX rate range", out)
        self.assertTrue(all(x["gain"] == 0.0 for x in self.calls() if x["op"] == "gain"))

    def test_gain_outside_device_range(self):
        rc, out, err = self.run_j(["--gain", "95"])
        self.assertEqual(rc, 1)
        self.assertIn("outside the device range", out)

    def test_usb_link(self):
        rc, out, err = self.run_j([])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("link: USB 3 (mboard 0), --min-usb 3", out)
        self.flag("usb2")
        rc, out, err = self.run_j([])
        self.assertEqual(rc, 1, out + err)
        self.assertIn("ERROR: RuntimeError: mboard 0 is on USB 2, below --min-usb 3", out)
        self.assertNotIn("dry run: nothing tuned", out)
        rc, out, err = self.run_j(["--min-usb", "2"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("link: USB 2 (mboard 0), --min-usb 2", out)
        self.flag("no_usb")
        rc, out, err = self.run_j([])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("USB check skipped", out)

    def test_usb2_refused_before_tuning(self):
        self.flag("usb2")
        rc, out, err = self.run_j(ON[2:] + ["--gain", "30"])
        self.assertEqual(rc, 1, out + err)
        ops = [c["op"] for c in self.calls()]
        for op in ("ant", "rate", "freq", "stream", "sob"):
            self.assertNotIn(op, ops)
        self.assertEqual(self.calls()[-1], {"op": "gain", "gain": 0.0})
        self.assertIn("JAMMER OFF", out)

    def test_no_device(self):
        self.flag("no_device")
        rc, out, err = self.run_j(ON + ["--gain", "30"])
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", out)
        self.assertEqual(self.calls(), [])


class Transmit(Base):
    def test_schedule_runs_and_ends_off(self):
        p = self.popen(ON + ["--start-now", "--schedule", "0.3:20,0.6:30,0.9:off,1.2:40,1.5:quit"])
        rc = p.wait(timeout=10)                  # ends by the quit step, stdin still open
        out, err = p.stdout.read().decode(), p.stderr.read().decode()
        self.close(p)
        self.assertEqual(rc, 0, out + err)
        ops = [(x["op"], x.get("gain")) for x in self.calls()]
        self.assertEqual(ops, [
            ("open", None), ("gain", 0.0), ("ant", None), ("rate", None), ("freq", None), ("stream", None),
            ("gain", 0.0),                       # start state off
            ("gain", 20.0), ("sob", None), ("gain", 30.0),
            ("eob", None), ("gain", 0.0),        # off step
            ("gain", 40.0), ("sob", None),
            ("eob", None), ("gain", 0.0)])       # quit
        self.assertIn("schedule quit", out)
        self.assert_off(out)
        freq = [x for x in self.calls() if x["op"] == "freq"][0]["freq"]
        self.assertEqual(freq, 1575620000.0)
        self.assertEqual([x for x in self.calls() if x["op"] == "sob"][0]["ampl"], 0.5)

    def test_schedule_waits_for_t0(self):
        p = self.popen(ON + ["--gain", "10", "--schedule", "0.2:20,60:quit"])
        time.sleep(1.0)
        gains = [x["gain"] for x in self.calls() if x["op"] == "gain"]
        self.assertEqual(gains, [0.0, 10.0])      # no schedule step before t0
        p.stdin.write(b"t0\n")
        p.stdin.flush()
        time.sleep(0.8)
        gains = [x["gain"] for x in self.calls() if x["op"] == "gain"]
        self.assertEqual(gains, [0.0, 10.0, 20.0])
        out, err = p.communicate(b"quit\n", timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assert_off(out.decode())

    def test_commands(self):
        rc, out, err = self.run_j(ON, stdin=b"gain 30\nnote hello\nstatus\ngain 50.5\ngain x\nbogus\noff\ngain 45\nquit\n")
        self.assertEqual(rc, 0, out + err)
        gains = [x["gain"] for x in self.calls() if x["op"] == "gain"]
        self.assertEqual(gains, [0.0, 0.0, 30.0, 0.0, 45.0, 0.0])    # 50.5 was never written
        self.assertIn("REFUSED gain 50.5", out)
        self.assertIn("NOTE hello", out)
        self.assertIn("STATUS streaming True", out)
        self.assertIn("unknown command 'bogus'", out)
        self.assert_off(out)

    def test_end_of_input_is_quit(self):
        rc, out, err = self.run_j(ON + ["--gain", "30"], stdin=b"")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("end of input", out)
        self.assert_off(out)

    def test_signals_end_off(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                try:
                    os.remove(os.path.join(self.d, "calls"))
                except FileNotFoundError:
                    pass
                p = self.popen(ON + ["--gain", "30"])
                time.sleep(1.0)
                p.send_signal(sig)
                out, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, 0, err)
                self.assertIn("signal %d" % sig, out.decode())
                self.assert_off(out.decode())

    def test_send_error_ends_off(self):
        self.flag("fail_send")
        p = self.popen(ON + ["--gain", "30"])
        rc = p.wait(timeout=10)                  # ends by itself, stdin still open
        out = p.stdout.read().decode()
        self.close(p)
        self.assertEqual(rc, 1)
        self.assertIn("ERROR: RuntimeError: sender", out)
        self.assert_off(out)

    def test_gain_not_taken_is_an_error(self):
        self.flag("stuck_gain")
        rc, out, err = self.run_j(ON + ["--gain", "30"], stdin=b"")
        self.assertEqual(rc, 1)
        self.assertIn("JAMMER OFF NOT CONFIRMED", out)
        self.assertIn("Unplug", out)

    def test_underflows_counted(self):
        self.flag("underflows")
        rc, out, err = self.run_j(ON + ["--gain", "30", "--start-now", "--schedule", "0.5:quit"], stdin=None)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("underflows 3", out)
        self.assert_off(out)

    def test_log_file(self):
        log = os.path.join(self.d, "j.txt")
        rc, out, err = self.run_j(ON + ["--gain", "30", "--log", log], stdin=b"quit\n")
        self.assertEqual(rc, 0, out + err)
        with open(log) as f:
            text = f.read()
        self.assertEqual(text, out)
        self.assertIn("ext-att 60 dB (as stated), max-gain 50 dB", text)


class Waveform(Base):
    def make_wave(self, n=25000, rate=4e6, bad_sha=False, kind="noise"):
        import hashlib
        import numpy as np
        rng = np.random.default_rng(3)
        q = rng.integers(-8000, 8000, 2 * n).astype("<i2")
        data = q.tobytes()
        base = os.path.join(self.d, "w")
        with open(base + ".sc16", "wb") as f:
            f.write(data)
        side = {"rate": rate, "n": n, "kind": kind, "rms_dbfs": -15.0, "crest_db": 10.0, "bw99_hz": 1e6,
                "sha256": "0" * 64 if bad_sha else hashlib.sha256(data).hexdigest()}
        with open(base + ".json", "w") as f:
            json.dump(side, f)
        return base + ".sc16", q

    def test_refusals(self):
        path, _ = self.make_wave()
        for extra, text in ((["--ampl", "0.5"], "not used with --waveform"),
                            (["--rate", "4e6"], "not used when the waveform has a sidecar"),
                            (["--lo-offset", "31e6"], "--lo-offset")):
            rc, out, err = self.run_j(["--waveform", path] + extra)  # noqa
            self.assertEqual(rc, 2, out + err)
            self.assertIn(text, err)
        path, _ = self.make_wave(bad_sha=True)
        rc, out, err = self.run_j(["--waveform", path])
        self.assertEqual(rc, 2)
        self.assertIn("sha256", err)
        rc, out, err = self.run_j(["--waveform", os.path.join(self.d, "missing.sc16")])
        self.assertEqual(rc, 2)
        with open(path, "ab") as f:
            f.write(b"\0\0\0\0")
        rc, out, err = self.run_j(["--waveform", path])
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls(), [])

    def test_dry_run(self):
        path, _ = self.make_wave()
        rc, out, err = self.run_j(["--waveform", path, "--lo-offset=-6e6", "--gain", "30"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("waveform %s: sc16, 25000 samples at 4000000 Hz" % path, out)
        self.assertIn("sidecar: ", out)
        self.assertIn("LO offset -6e+06 Hz requested", out)
        self.assertEqual([x["op"] for x in self.calls()], ["open", "gain", "gain"])

    def test_loops_the_file_in_order(self):
        self.flag("record_data")
        path, q = self.make_wave()
        p = self.popen(ON + ["--waveform", path, "--gain", "30", "--lo-offset=-6e6"])
        dpath = os.path.join(self.d, "data")
        deadline = time.time() + 20
        while time.time() < deadline:                   # until the file has gone out more than twice
            if os.path.exists(dpath) and os.path.getsize(dpath) > 8 * 2.5 * len(q) / 2:
                break
            time.sleep(0.05)
        out, err = p.communicate(b"quit\n", timeout=10)
        out, err, rc = out.decode(), err.decode(), p.returncode
        self.assertEqual(rc, 0, out + err)
        self.assert_off(out)
        import numpy as np
        data = np.fromfile(os.path.join(self.d, "data"), dtype=np.complex64)
                                                          # (the end-of-burst sample is not recorded)
        want = (q[0::2] + 1j * q[1::2]).astype(np.complex64) / 32768
        self.assertGreater(len(data), 2 * len(want))      # wrapped at least twice
        reps = int(np.ceil(len(data) / len(want))) + 1
        self.assertTrue(np.array_equal(data, np.tile(want, reps)[:len(data)]))
        f = [x for x in self.calls() if x["op"] == "freq"][0]
        self.assertEqual((f["freq"], f["lo_off"]), (1575620000.0, -6e6))
        self.assertEqual([x["rate"] for x in self.calls() if x["op"] == "rate"], [4e6])
        self.assertIn("waveform w.sc16, LO offset -6e+06 Hz", out)

    def test_lo_offset_not_taken_is_an_error(self):
        self.flag("ignore_lo_off")
        path, _ = self.make_wave()
        rc, out, err = self.run_j(ON + ["--waveform", path, "--gain", "30", "--lo-offset=-6e6"], stdin=b"")
        self.assertEqual(rc, 1)
        self.assertIn("LO offset not taken", out)
        self.assertIn("JAMMER OFF", out)
        self.assertEqual(self.calls()[-1], {"op": "gain", "gain": 0.0})

    def test_cw_path_unchanged(self):
        rc, out, err = self.run_j(ON + ["--gain", "30"], stdin=b"quit\n")
        self.assertEqual(rc, 0, out + err)
        f = [x for x in self.calls() if x["op"] == "freq"][0]
        self.assertIsNone(f["lo_off"])                     # plain TuneRequest(freq)
        self.assertEqual([x["rate"] for x in self.calls() if x["op"] == "rate"], [1e6])
        self.assertIn("ampl 0.5, LO offset 0 Hz", out)


class Bands(Base):
    def refused(self, args, text):
        try:
            os.remove(os.path.join(self.d, "calls"))     # calls of earlier runs in the same test
        except FileNotFoundError:
            pass
        rc, out, err = self.run_j(args)
        self.assertEqual(rc, 2, out + err)
        self.assertIn(text, err)
        self.assertEqual(self.calls(), [])

    def test_check_band(self):
        r = [("L1", 1559e6, 1610e6)]
        self.assertEqual(tj.check_band(1575.42e6, 16e6, r)[0], "L1")
        with self.assertRaises(ValueError):
            tj.check_band(1562e6, 8e6, r)               # lower edge at 1558 MHz

    def test_freq_required(self):
        p = subprocess.run([sys.executable, SCRIPT], capture_output=True, env=self.env, timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--freq", p.stderr.decode())

    def test_bands(self):
        self.refused(["--freq", "1227.6e6"], "is not inside L1")
        rc, out, err = self.run_j(["--freq", "1227.6e6", "--band", "L2"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("inside L2", out)
        rc, out, err = self.run_j(["--freq", "1176.45e6", "--band", "L2", "--band", "L5"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("inside L5", out)
        self.refused(["--freq", "1575.42e6", "--band", "L2"], "is not inside L2")

    def test_freq_range(self):
        rc, out, err = self.run_j(["--freq", "2.44e9", "--freq-range", "2.40e9:2.48e9"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("inside range 2.40e9:2.48e9", out)
        self.refused(["--freq", "1575.42e6", "--freq-range", "2.40e9:2.48e9"], "is not inside")
        self.refused(["--freq", "2.44e9", "--freq-range", "2.48e9:2.40e9"], "LO < HI")
        self.refused(["--freq", "2.44e9", "--freq-range", "x"], "LO:HI")

    def test_rate_must_fit(self):
        self.refused(["--freq", "1561e6", "--rate", "8e6"], "is not inside L1")


class RawWaveform(Base):
    def write(self, name, arr):
        path = os.path.join(self.d, name)
        arr.tofile(path)
        return path

    def test_fc32_needs_rate_and_loops(self):
        import numpy as np
        n = 30000
        z = (0.3 * np.exp(2j * np.pi * 0.01 * np.arange(n))).astype(np.complex64)
        path = self.write("tone.fc32", z)
        rc, out, err = self.run_j(["--waveform", path])
        self.assertEqual(rc, 2)
        self.assertIn("give --rate", err)
        self.flag("record_data")
        p = self.popen(ON + ["--waveform", path, "--rate", "2e6", "--gain", "30"])
        dpath = os.path.join(self.d, "data")
        deadline = time.time() + 20
        while time.time() < deadline:
            if os.path.exists(dpath) and os.path.getsize(dpath) > 8 * 2.5 * n:
                break
            time.sleep(0.05)
        out, err = p.communicate(b"quit\n", timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assert_off(out.decode())
        self.assertIn("sidecar: none", out.decode())
        data = np.fromfile(dpath, dtype=np.complex64)
        reps = int(np.ceil(len(data) / n)) + 1
        self.assertTrue(np.array_equal(data, np.tile(z, reps)[:len(data)]))
        self.assertEqual([x["rate"] for x in self.calls() if x["op"] == "rate"], [2e6])
        self.assertEqual([x["channels"] for x in self.calls() if x["op"] == "stream"], [[0]])

    def test_fc32_refusals(self):
        import numpy as np
        path = self.write("big.fc32", np.full(100, 1.5, dtype=np.complex64))
        rc, out, err = self.run_j(["--waveform", path, "--rate", "1e6"])
        self.assertEqual(rc, 2)
        self.assertIn("beyond +/- 1.0", err)
        path = self.write("nan.cfile", np.full(100, np.nan, dtype=np.complex64))
        rc, out, err = self.run_j(["--waveform", path, "--rate", "1e6"])
        self.assertEqual(rc, 2)
        self.assertIn("not finite", err)
        path = self.write("odd.fc32", np.zeros(3, dtype=np.float32))
        rc, out, err = self.run_j(["--waveform", path, "--rate", "1e6"])
        self.assertEqual(rc, 2)
        self.assertIn("whole number", err)
        path = self.write("w.bin", np.zeros(4, dtype=np.complex64))
        rc, out, err = self.run_j(["--waveform", path, "--rate", "1e6"])
        self.assertEqual(rc, 2)
        self.assertIn("needs a", err)
        self.assertEqual(self.calls(), [])

    def test_jamwave_file_end_to_end(self):
        import jamwave
        base = os.path.join(self.d, "N1")
        self.assertEqual(jamwave.main(["noise", "--bw", "1e6", "--rate", "4e6", "--length", "0.01",
                                       "--out", base, "--no-png"]), 0)
        rc, out, err = self.run_j(["--waveform", base + ".sc16", "--freq", "1575.42e6"])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("kind noise", out)
        self.assertIn('"generator": "jamwave v', out)


if __name__ == "__main__":
    unittest.main()
