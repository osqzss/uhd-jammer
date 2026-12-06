#!/usr/bin/python3
"""uhd-jammer: jamming signal source on a UHD device (USRP B205mini, B206mini, B200,
B210 and others), for conducted tests of GNSS receivers and CRPAs only.

Transmitting a jamming signal over the air is illegal in most countries. Connect the
USRP to the device under test by cable, through attenuators.

Signal:
  CW (default)          constant baseband, so the tone is on the LO at --freq;
                        --ampl sets the digital amplitude (default 0.5), --rate the
                        sample rate (default 1e6)
  --waveform FILE       loop this I/Q file, centred on --freq:
                          FILE.sc16  interleaved int16 I/Q, little endian
                          FILE.fc32  interleaved float32 I/Q (also .cfile)
                        A JSON sidecar next to it (FILE.json, as jamwave.py writes)
                        gives the rate and sha256; both are checked. Without a
                        sidecar, --rate is required.
  --lo-offset HZ        tune with TuneRequest(freq, lo_offset): the LO at
                        freq + lo_offset, the DUC shifts back, which keeps the LO
                        leakage away from the band of interest. RF and DSP
                        frequencies are read back and checked.

Frequency guard: the band freq +/- rate / 2 must lie inside one --band (default
L1, 1559 to 1610 MHz) or inside --freq-range LO:HI. Bands: %(bands)s.

Without --on this is a dry run: the device is opened, its TX gain range, antennas,
frequency and rate ranges and USB link are read and checked against the request,
and nothing is tuned or streamed.

USB link: a B200-series device can come up on USB 2 without any error, even on a
USB 3 cable and port. The link speed UHD found (/mboards/N/usb_version in the
device tree, what UHD prints as "Operating over USB N") is logged, and the run ends
before anything is tuned if it is below --min-usb (default 3; --min-usb 2 accepts
USB 2, which carries about 8 MSPS at most). Devices that are not on USB have no
such entry; the check is then skipped and that is logged. With --on it transmits and needs:
  --ext-att DB    attenuation between the USRP and the device under test, as cabled
                  (the operator's statement); refused below --min-ext-att
                  (default 40 dB)
  --max-gain DB   highest TX gain this run may use; any higher step is refused

States: a gain in dB (streaming) or "off" (end of burst sent, no streaming, gain
at the minimum of the device).
  --gain G|off          state at the start (default off)
  --schedule "T:S,..."  states S (gain, off or quit) at T seconds after t0
  --start-now           t0 is the start of the program; otherwise the stdin
                        command "t0" sets it
Stdin commands, one per line: t0, gain DB, off, note TEXT, status, quit.
Stdin may be a FIFO. End of input is a quit.

On quit, end of input, a "quit" step, any error and SIGINT/TERM/HUP the program
ends the burst, sets the gain to the minimum, closes the device and logs
"JAMMER OFF". After SIGKILL or a crash the state is unknown: unplug the USRP.

Every line on stdout (and in --log) is "ISO-time unix-time message". TX underflows
and sequence errors are counted and shown on every STATE and STATUS line.

Uses the UHD Python API (python3-uhd) and numpy.
Usage: uhd_jammer.py --freq 1575.62e6 --on --ext-att 60 --max-gain 60 --gain off \\
           --schedule "180:30,240:40,300:off" --log jammer.txt < fifo
"""
import argparse
import datetime
import hashlib
import json
import os
import select
import signal
import sys
import threading
import time

VERSION = "1.1"
BUF = 10000              # samples per send call
MAX_LO_OFFSET = 30e6
DEFAULT_MIN_EXT_ATT = 40.0

# GNSS (RNSS) allocations, Hz.
BANDS = {
    "L1": (1559e6, 1610e6),      # GPS L1, Galileo E1, BeiDou B1, QZSS, SBAS, GLONASS G1 (part)
    "G1": (1592e6, 1610e6),      # GLONASS G1 FDMA
    "L2": (1215e6, 1254e6),      # GPS L2, GLONASS G2
    "L5": (1164e6, 1215e6),      # GPS L5, Galileo E5a/E5b, BeiDou B2
    "E6": (1260e6, 1300e6),      # Galileo E6, BeiDou B3, QZSS L6
}
WAVE_FORMATS = {".sc16": "sc16", ".fc32": "fc32", ".cfile": "fc32"}

__doc__ = __doc__ % {"bands": ", ".join("%s %.0f to %.0f MHz" % (k, a / 1e6, b / 1e6)
                                        for k, (a, b) in BANDS.items())}


def parse_state(text):
    """'off', 'quit' or a gain in dB. Returns the string or a float."""
    t = text.strip().lower()
    if t in ("off", "quit"):
        return t
    try:
        g = float(t)
    except ValueError:
        raise ValueError("'%s' is not a gain in dB, 'off' or 'quit'" % text)
    if g != g or g in (float("inf"), float("-inf")):
        raise ValueError("'%s' is not a finite gain" % text)
    return g


def parse_schedule(text):
    """'T:S,T:S,...' -> list of (seconds, state), times strictly increasing."""
    steps = []
    if not text:
        return steps
    for item in text.split(","):
        if item.count(":") != 1:
            raise ValueError("schedule item '%s' is not T:STATE" % item)
        t, s = item.split(":")
        try:
            sec = float(t)
        except ValueError:
            raise ValueError("schedule time '%s' is not a number" % t)
        if sec < 0 or (steps and sec <= steps[-1][0]):
            raise ValueError("schedule times must be >= 0 and increasing (at '%s')" % item)
        steps.append((sec, parse_state(s)))
    return steps


def parse_range(text):
    """'LO:HI' in Hz -> (lo, hi), lo < hi."""
    try:
        lo, hi = (float(x) for x in text.split(":"))
    except ValueError:
        raise ValueError("--freq-range '%s' is not LO:HI in Hz" % text)
    if not 0 < lo < hi:
        raise ValueError("--freq-range needs 0 < LO < HI")
    return lo, hi


def check_band(freq, rate, ranges):
    """Return the (name, lo, hi) that holds freq +/- rate / 2; ValueError if none."""
    lo_s, hi_s = freq - rate / 2, freq + rate / 2
    for name, lo, hi in ranges:
        if lo <= lo_s and hi_s <= hi:
            return name, lo, hi
    raise ValueError("%.6f to %.6f MHz (freq +/- rate / 2) is not inside %s" % (
        lo_s / 1e6, hi_s / 1e6, " or ".join("%s (%.3f to %.3f MHz)" % (n, a / 1e6, b / 1e6)
                                         for n, a, b in ranges)))


def usb_links(usrp):
    """[(mboard, usb_version)] from the device tree, for every mboard that has a
    usb_version entry (UHD b200_impl.cpp creates /mboards/N/usb_version, 2 or 3).
    Empty for devices that are not on USB."""
    tree = usrp.get_tree()
    links = []
    for mb in tree.list("/mboards"):
        path = "/mboards/%s/usb_version" % mb
        if tree.exists(path):
            links.append((mb, int(tree.access_int(path).get())))
    return links


def load_waveform(path, rate=None):
    """Read an .sc16, .fc32 or .cfile I/Q file. With a sidecar (same name, .json) its
    n and sha256 are checked and its rate is used; without one, rate must be given.
    Returns (complex64 array of shape (1, n), info dict). ValueError on any mismatch."""
    import numpy as np
    stem, ext = os.path.splitext(path)
    fmt = WAVE_FORMATS.get(ext.lower())
    if fmt is None:
        raise ValueError("--waveform needs a %s file" % ", ".join(WAVE_FORMATS))
    side_path = stem + ".json"
    side = None
    try:
        if os.path.exists(side_path):
            with open(side_path) as f:
                side = json.load(f)
        with open(path, "rb") as f:
            data = f.read()
    except (OSError, ValueError) as e:
        raise ValueError("waveform: %s" % e)
    size = 4 if fmt == "sc16" else 8
    if len(data) == 0 or len(data) % size:
        raise ValueError("waveform has %d bytes, not a whole number of %s samples" % (len(data), fmt))
    n = len(data) // size
    sha = hashlib.sha256(data).hexdigest()
    if side is not None:
        if rate is not None:
            raise ValueError("--rate is not used when the waveform has a sidecar (%s)" % side_path)
        for key in ("rate", "n", "sha256"):
            if key not in side:
                raise ValueError("sidecar %s has no '%s'" % (side_path, key))
        if n != side["n"]:
            raise ValueError("waveform has %d samples, sidecar says %d" % (n, side["n"]))
        if sha != side["sha256"]:
            raise ValueError("waveform sha256 does not match the sidecar")
        rate = float(side["rate"])
    elif rate is None:
        raise ValueError("waveform %s has no sidecar %s; give --rate" % (path, side_path))
    buf = np.empty((1, n), dtype=np.complex64)
    if fmt == "sc16":
        q = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
    else:
        q = np.frombuffer(data, dtype="<f4")
        if not np.all(np.isfinite(q)):
            raise ValueError("waveform has samples that are not finite")
        if np.abs(q).max() > 1.0:
            raise ValueError("waveform has I or Q samples beyond +/- 1.0 (peak %.3f)" % np.abs(q).max())
    buf[0].real = q[0::2]
    buf[0].imag = q[1::2]
    pw = np.abs(buf[0]) ** 2
    info = {"format": fmt, "n": n, "rate": rate, "sha256": sha, "sidecar": side,
            "rms_dbfs": float(10 * np.log10(max(pw.mean(), 1e-30))),
            "peak_dbfs": float(10 * np.log10(max(pw.max(), 1e-30)))}
    return buf, info


def main(argv=None):
    ap = argparse.ArgumentParser(prog="uhd-jammer", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version="uhd-jammer " + VERSION)
    ap.add_argument("--args", default="", help="UHD device address, e.g. serial=3297659 (default: first found)")
    ap.add_argument("--freq", type=float, required=True, help="centre (CW: tone) frequency in Hz")
    ap.add_argument("--band", action="append", choices=sorted(BANDS),
                    help="allowed band, repeatable (default L1 unless --freq-range is given)")
    ap.add_argument("--freq-range", action="append", default=[], metavar="LO:HI",
                    help="allowed range in Hz, repeatable, e.g. 2.40e9:2.48e9")
    ap.add_argument("--rate", type=float, default=None, help="sample rate (CW default 1e6)")
    ap.add_argument("--ampl", type=float, default=None, help="CW digital amplitude, 0 < a <= 0.7 (default 0.5)")
    ap.add_argument("--waveform", default=None, help="loop this .sc16/.fc32/.cfile I/Q file")
    ap.add_argument("--lo-offset", type=float, default=0.0, help="LO offset in Hz (default 0)")
    ap.add_argument("--ant", default="TX/RX")
    ap.add_argument("--channel", type=int, default=0)
    ap.add_argument("--gain", default="off", help="state at the start: gain in dB or off")
    ap.add_argument("--schedule", default="")
    ap.add_argument("--start-now", action="store_true")
    ap.add_argument("--on", action="store_true", help="transmit")
    ap.add_argument("--ext-att", type=float)
    ap.add_argument("--min-ext-att", type=float, default=DEFAULT_MIN_EXT_ATT,
                    help="lowest --ext-att accepted (default %g dB)" % DEFAULT_MIN_EXT_ATT)
    ap.add_argument("--max-gain", type=float)
    ap.add_argument("--min-usb", type=int, choices=(2, 3), default=3,
                    help="lowest USB version accepted for a USB device (default 3)")
    ap.add_argument("--log", default=None)
    a = ap.parse_args(argv)
    argv_text = " ".join(sys.argv[1:] if argv is None else argv)
    ch = a.channel

    def refuse(msg):
        print("REFUSED: " + msg, file=sys.stderr)
        sys.exit(2)

    try:
        first = parse_state(a.gain)
        steps = parse_schedule(a.schedule)
        ranges = [(b, *BANDS[b]) for b in (a.band or [])]
        ranges += [("range %s" % r, *parse_range(r)) for r in a.freq_range]
        if not ranges:
            ranges = [("L1", *BANDS["L1"])]
    except ValueError as e:
        refuse(str(e))
    if first == "quit":
        refuse("--gain quit makes no sense")
    wave, info = None, None
    if a.waveform:
        if a.ampl is not None:
            refuse("--ampl is not used with --waveform (the file sets the level)")
        try:
            wave, info = load_waveform(a.waveform, a.rate)
        except ValueError as e:
            refuse(str(e))
        a.rate = info["rate"]
    else:
        a.ampl = 0.5 if a.ampl is None else a.ampl
        a.rate = 1e6 if a.rate is None else a.rate
        if not 0 < a.ampl <= 0.7:
            refuse("--ampl %g is outside 0 to 0.7" % a.ampl)
    if not a.rate > 0:
        refuse("--rate must be positive")
    if abs(a.lo_offset) > MAX_LO_OFFSET:
        refuse("--lo-offset %g Hz is beyond %g Hz" % (a.lo_offset, MAX_LO_OFFSET))
    try:
        band = check_band(a.freq, a.rate, ranges)
    except ValueError as e:
        refuse(str(e))
    if a.min_ext_att < 0:
        refuse("--min-ext-att must be >= 0")
    if a.on:
        if a.ext_att is None or a.max_gain is None:
            refuse("--on needs --ext-att and --max-gain")
        if a.ext_att < a.min_ext_att:
            refuse("--ext-att %g dB is below %g dB (--min-ext-att)" % (a.ext_att, a.min_ext_att))
    elif a.ext_att is not None or a.max_gain is not None:
        refuse("--ext-att and --max-gain are only used with --on")
    gains = [s for s in [first] + [s for _, s in steps] if isinstance(s, float)]
    if a.on:
        for g in gains:
            if g > a.max_gain:
                refuse("gain %g dB is above --max-gain %g dB" % (g, a.max_gain))

    log_fp = open(a.log, "w") if a.log else None

    def out(msg):
        now = datetime.datetime.now(datetime.timezone.utc)
        line = "%s %.3f %s" % (now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z", now.timestamp(), msg)
        print(line, flush=True)
        if log_fp:
            log_fp.write(line + "\n")
            log_fp.flush()

    stop = {"why": None}

    def on_signal(signum, _frame):
        if stop["why"] is None:
            stop["why"] = "signal %d" % signum

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    import numpy as np
    import uhd

    out("uhd-jammer %s: %s" % (VERSION, argv_text))
    out("mode %s, device '%s', channel %d" % ("ON (transmit)" if a.on else "dry run", a.args, ch))
    out("band: %.6f to %.6f MHz inside %s" % ((a.freq - a.rate / 2) / 1e6, (a.freq + a.rate / 2) / 1e6, band[0]))
    usrp = None
    rc = 0
    streaming = {"on": False}
    sender = {"thread": None, "run": False, "error": None, "sent": 0}
    events = {"underflow": 0, "seq_error": 0, "other": 0, "run": False, "thread": None}
    gmin = None
    tx = None
    try:
        usrp = uhd.usrp.MultiUSRP(a.args)
        grange = usrp.get_tx_gain_range(ch)
        gmin, gmax, gstep = grange.start(), grange.stop(), grange.step()
        ants = list(usrp.get_tx_antennas(ch))
        frange = usrp.get_tx_freq_range(ch)
        out("device: %s" % usrp.get_pp_string().strip().replace("\n", " | "))
        out("TX gain range %g to %g dB, step %g; antennas %s; freq %.0f to %.0f Hz" % (
            gmin, gmax, gstep, ",".join(ants), frange.start(), frange.stop()))
        links = usb_links(usrp)
        if not links:
            out("link: no usb_version in the device tree (not a USB device); USB check skipped")
        for mb, v in links:
            out("link: USB %d (mboard %s), --min-usb %d" % (v, mb, a.min_usb))
            if v < a.min_usb:
                raise RuntimeError("mboard %s is on USB %d, below --min-usb %d; reconnect the device "
                                   "(check with uhd_usrp_probe) or give --min-usb 2" % (mb, v, a.min_usb))
        if a.ant not in ants:
            raise RuntimeError("antenna '%s' is not one of %s" % (a.ant, ants))
        if not frange.start() <= a.freq <= frange.stop():
            raise RuntimeError("frequency %.0f Hz is outside the TX range" % a.freq)
        for g in gains:
            if not gmin <= g <= gmax:
                raise RuntimeError("gain %g dB is outside the device range" % g)
        usrp.set_tx_gain(gmin, ch)
        out("schedule: %s; start state %s; t0 %s" % (
            ", ".join("%g:%s" % (t, s) for t, s in steps) or "none", first,
            "at start" if a.start_now else "on the t0 command"))
        if wave is not None:
            side = info["sidecar"] or {}
            out("waveform %s: %s, %d samples at %.0f Hz (%.3f s), rms %.2f dBFS, peak %.2f dBFS, "
                "kind %s, sha256 %s" % (
                    a.waveform, info["format"], info["n"], a.rate, info["n"] / a.rate, info["rms_dbfs"],
                    info["peak_dbfs"], side.get("kind", "?"), info["sha256"]))
            out("sidecar: %s" % (json.dumps(side, sort_keys=True) if info["sidecar"] else "none"))
        if not a.on:
            rates = usrp.get_tx_rates(ch)
            out("TX rate range %g to %g Hz; LO offset %g Hz requested" % (
                rates.start(), rates.stop(), a.lo_offset))
            if not rates.start() <= a.rate <= rates.stop():
                raise RuntimeError("rate %g Hz is outside the device range" % a.rate)
            out("dry run: nothing tuned, nothing streamed")
            return 0

        usrp.set_tx_antenna(a.ant, ch)
        usrp.set_tx_rate(a.rate, ch)
        if a.lo_offset:
            res = usrp.set_tx_freq(uhd.types.TuneRequest(a.freq, a.lo_offset), ch)
        else:
            res = usrp.set_tx_freq(uhd.types.TuneRequest(a.freq), ch)
        rate = usrp.get_tx_rate(ch)
        freq = usrp.get_tx_freq(ch)
        out("tuned: target %.1f Hz, actual RF %.1f Hz, DSP %.3f Hz, reads %.1f Hz; rate %.1f; antenna %s" % (
            a.freq, res.actual_rf_freq, res.actual_dsp_freq, freq, rate, usrp.get_tx_antenna(ch)))
        if abs(freq - a.freq) > 100 or abs(rate - a.rate) > 1:
            raise RuntimeError("frequency or rate not as requested")
        if a.lo_offset and abs(res.actual_rf_freq - (a.freq + a.lo_offset)) > 1e3:
            raise RuntimeError("LO at %.1f Hz, wanted %.1f Hz (LO offset not taken)" % (
                res.actual_rf_freq, a.freq + a.lo_offset))
        if wave is not None:
            out("ext-att %g dB (as stated), max-gain %g dB, waveform %s, LO offset %g Hz" % (
                a.ext_att, a.max_gain, os.path.basename(a.waveform), a.lo_offset))
        else:
            out("ext-att %g dB (as stated), max-gain %g dB, ampl %g, LO offset %g Hz" % (
                a.ext_att, a.max_gain, a.ampl, a.lo_offset))
        sa = uhd.usrp.StreamArgs("fc32", "sc16")
        sa.channels = [ch]
        tx = usrp.get_tx_stream(sa)
        if wave is None:
            chunks = [np.full((1, BUF), a.ampl, dtype=np.complex64)]
        else:
            chunks = [np.ascontiguousarray(wave[:, i:i + BUF]) for i in range(0, wave.shape[1], BUF)]

        def send_loop():
            md = uhd.types.TXMetadata()
            md.start_of_burst = True
            k = 0
            try:
                while sender["run"]:
                    buf = chunks[k]
                    k = (k + 1) % len(chunks)
                    n = tx.send(buf, md, 1.0)
                    md.start_of_burst = False
                    if n != buf.shape[1]:
                        raise RuntimeError("send returned %d of %d samples" % (n, buf.shape[1]))
                    sender["sent"] += n
            except Exception as e:  # reported by the main loop
                sender["error"] = "%s: %s" % (type(e).__name__, e)

        def event_loop():
            md = uhd.types.TXAsyncMetadata()
            codes = uhd.types.TXMetadataEventCode
            while events["run"]:
                try:
                    if not tx.recv_async_msg(md, 0.1):
                        continue
                except Exception:
                    continue
                if md.event_code in (codes.underflow, codes.underflow_in_packet):
                    events["underflow"] += 1
                elif md.event_code in (codes.seq_error, codes.seq_error_in_packet):
                    events["seq_error"] += 1
                elif md.event_code != codes.burst_ack:
                    events["other"] += 1

        def ev():
            return "underflows %d, seq errors %d, other events %d" % (
                events["underflow"], events["seq_error"], events["other"])

        events["run"] = True
        events["thread"] = threading.Thread(target=event_loop, daemon=True)
        events["thread"].start()

        def burst_end():
            """Stop the sender and end the burst. Safe to call in any state."""
            if sender["thread"] is not None:
                sender["run"] = False
                sender["thread"].join(5.0)
                alive = sender["thread"].is_alive()
                sender["thread"] = None
                if alive:
                    raise RuntimeError("sender thread did not stop")
            if streaming["on"]:
                md = uhd.types.TXMetadata()
                md.end_of_burst = True
                tx.send(np.zeros((1, 1), dtype=np.complex64), md, 1.0)
                streaming["on"] = False

        def apply(state, why):
            if state == "off":
                burst_end()
                usrp.set_tx_gain(gmin, ch)
                out("STATE off (%s); gain reads %g dB; %s" % (why, usrp.get_tx_gain(ch), ev()))
                return
            if state > a.max_gain or not gmin <= state <= gmax:
                out("REFUSED gain %g dB (max-gain %g, device %g to %g)" % (state, a.max_gain, gmin, gmax))
                return
            usrp.set_tx_gain(state, ch)
            got = usrp.get_tx_gain(ch)
            if abs(got - state) > gstep / 2 + 1e-6:
                raise RuntimeError("gain reads %g dB, wanted %g" % (got, state))
            if not streaming["on"]:
                streaming["on"] = True
                sender["run"] = True
                sender["thread"] = threading.Thread(target=send_loop, daemon=True)
                sender["thread"].start()
            out("STATE gain %g dB (%s); %s" % (got, why, ev()))

        apply(first, "start")
        t0 = None
        if a.start_now:
            t0 = time.time()
            out("T0 (start)")
        pending = list(steps)
        line_buf = b""
        stdin_fd = sys.stdin.fileno()
        while stop["why"] is None:
            if sender["error"]:
                raise RuntimeError("sender: " + sender["error"])
            while t0 is not None and pending and time.time() - t0 >= pending[0][0]:
                t, s = pending.pop(0)
                if s == "quit":
                    stop["why"] = "schedule quit at %g s" % t
                    break
                apply(s, "schedule %g s" % t)
            if stop["why"]:
                break
            try:
                ready, _, _ = select.select([stdin_fd], [], [], 0.02)
            except InterruptedError:
                continue
            if not ready or stop["why"] is not None:
                continue
            chunk = os.read(stdin_fd, 4096)
            if not chunk:
                stop["why"] = stop["why"] or "end of input"
                break
            line_buf += chunk
            while b"\n" in line_buf and stop["why"] is None:
                raw, line_buf = line_buf.split(b"\n", 1)
                words = raw.decode("ascii", "replace").strip().split(None, 1)
                if not words:
                    continue
                cmd, rest = words[0].lower(), (words[1] if len(words) > 1 else "")
                if cmd in ("quit", "q"):
                    stop["why"] = "quit command"
                elif cmd == "t0":
                    if t0 is None:
                        t0 = time.time()
                        out("T0 (command)")
                    else:
                        out("t0 is already set; ignored")
                elif cmd == "off":
                    apply("off", "command")
                elif cmd == "gain":
                    try:
                        g = parse_state(rest)
                        if not isinstance(g, float):
                            raise ValueError("gain needs a number")
                    except ValueError as e:
                        out("REFUSED: %s" % e)
                    else:
                        apply(g, "command")
                elif cmd == "note":
                    out("NOTE " + rest)
                elif cmd == "status":
                    out("STATUS streaming %s, gain reads %g dB, samples sent %d, t %s; %s" % (
                        streaming["on"], usrp.get_tx_gain(ch), sender["sent"],
                        "%.1f s" % (time.time() - t0) if t0 is not None else "before t0", ev()))
                else:
                    out("unknown command '%s'" % cmd)
        out("stopping: %s; samples sent %d; %s" % (stop["why"], sender["sent"], ev()))
    except Exception as e:
        out("ERROR: %s: %s" % (type(e).__name__, e))
        rc = 1
    finally:
        failed = []
        if tx is not None:
            try:
                burst_end()
            except Exception as e:
                failed.append("end of burst: %s" % e)
        if gmin is not None:
            try:
                usrp.set_tx_gain(gmin, ch)
                got = usrp.get_tx_gain(ch)
                if abs(got - gmin) > 1e-6:
                    failed.append("gain reads %g dB" % got)
            except Exception as e:
                failed.append("gain: %s" % e)
        if events["thread"] is not None:
            events["run"] = False
            events["thread"].join(1.0)
        tx = None
        usrp = None
        if failed:
            out("JAMMER OFF NOT CONFIRMED: " + "; ".join(failed) + ". Unplug the USRP.")
            rc = rc or 1
        elif a.on:
            out("JAMMER OFF: burst ended, gain at minimum, device closed")
        elif gmin is not None:
            out("device closed")
        if log_fp:
            log_fp.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
