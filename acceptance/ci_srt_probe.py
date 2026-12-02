#!/usr/bin/env python3
"""Headless SRT listener-resilience diagnostic. stdlib only."""
import sys, os, secrets, socket, subprocess, tempfile, time, collections, urllib.parse

FFMPEG = sys.argv[1] if len(sys.argv) > 1 else "ffmpeg"
CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROBE = ["-probesize", "5000000", "-analyzeduration", "5000000"]

def _spawn(cmd, stderr):
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=stderr, creationflags=CNW)

def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]; s.close(); return p

def srt_supported(ffmpeg):
    try:
        r = subprocess.run([str(ffmpeg), "-hide_banner", "-protocols"],
                           capture_output=True, text=True, timeout=10, creationflags=CNW)
    except Exception:
        return False
    return "srt" in (r.stdout + r.stderr).lower().split()

def receiver_cmd(ffmpeg, endpoint, passphrase, outfile):
    lurl = endpoint + "?" + urllib.parse.urlencode({
        "mode": "listener", "passphrase": passphrase, "enforced_encryption": 1,
        "listen_timeout": 300_000_000, "timeout": 15_000_000})
    return [str(ffmpeg), "-y", "-nostdin", "-loglevel", "error",
            "-fflags", "+genpts", *PROBE, "-protocol_whitelist", "srt,udp",
            "-f", "mpegts", "-i", lurl,
            "-c", "copy", "-flush_packets", "1", "-f", "mpegts", outfile]

def sender_cmd(ffmpeg, endpoint, key, colour="blue", dims="640x360", fps=30, tone=440):
    dest = endpoint + "?" + urllib.parse.urlencode({
        "mode": "caller", "pbkeylen": 16, "passphrase": key,
        "pkt_size": 1316, "conntimeo": 1600})
    return [str(ffmpeg), "-nostdin", "-loglevel", "error", "-re",
            "-f", "lavfi", "-i", f"color={colour}:size={dims}:rate={fps}",
            "-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000",
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
            "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-g", str(fps),
            "-sc_threshold", "0", "-c:a", "aac", "-f", "mpegts", dest]

def categorize(errfile):
    cat = collections.Counter()
    try:
        with open(errfile, "r", errors="replace") as f:
            for line in f:
                ll = line.lower()
                if "badsecret" in ll or "bad secret" in ll: cat["BadSecret"] += 1
                elif "connection rejected" in ll or "econnrej" in ll: cat["connection_rejected"] += 1
                elif "protocol not found" in ll: cat["protocol_not_found"] += 1
                elif "eof" in ll or "immediate exit" in ll: cat["EOF"] += 1
    except OSError: pass
    return dict(cat)

def _reap(p):
    if p is None or p.poll() is not None: return
    p.terminate()
    try: p.wait(timeout=2)
    except subprocess.TimeoutExpired:
        p.kill()
        try: p.wait(timeout=2)
        except subprocess.TimeoutExpired: pass

def run_trial(ffmpeg, mode):
    port = free_udp_port(); ep = f"srt://127.0.0.1:{port}"
    vk = secrets.token_hex(16); wk = secrets.token_hex(16)
    while wk == vk: wk = secrets.token_hex(16)
    out = tempfile.mktemp(suffix=".ts", prefix="srtdiag_out_")
    err = tempfile.mktemp(suffix=".err", prefix="srtdiag_err_")
    res = {"mode": mode, "port": port}; rp = sp = wp = ef = None
    try:
        ef = open(err, "wb")
        rp = _spawn(receiver_cmd(ffmpeg, ep, vk, out), ef)
        time.sleep(0.5)
        res["listener_started"] = rp.poll() is None
        if mode == "wrong_then_valid":
            wp = _spawn(sender_cmd(ffmpeg, ep, wk), subprocess.DEVNULL)
            try: res["wrong_key_sender_rc"] = wp.wait(timeout=8)
            except subprocess.TimeoutExpired: res["wrong_key_sender_rc"] = None
            _reap(wp); wp = None; time.sleep(0.3)
        sp = _spawn(sender_cmd(ffmpeg, ep, vk), subprocess.DEVNULL)
        try: res["valid_sender_rc"] = sp.wait(timeout=8)
        except subprocess.TimeoutExpired: res["valid_sender_rc"] = None
        _reap(sp); sp = None; time.sleep(0.5)
        if rp.poll() is None:
            try: rp.wait(timeout=10)
            except subprocess.TimeoutExpired: pass
    finally:
        _reap(rp); _reap(sp); _reap(wp)
        if ef: ef.close()
        res["receiver_rc"] = rp.poll() if rp else None
        res["out_bytes"] = os.path.getsize(out) if os.path.exists(out) else 0
        if mode == "wrong_then_valid":
            res["listener_survived_wrong"] = res["out_bytes"] > 0
        res["errors"] = categorize(err)
        for f in (out, err):
            try: os.unlink(f)
            except OSError: pass
    return res

def main():
    if not srt_supported(FFMPEG):
        print("protocol_check: srt NOT supported"); return 2
    print("protocol_check: srt OK")
    for mode in ("valid_only", "wrong_then_valid"):
        r = run_trial(FFMPEG, mode)
        print(f"\n=== trial: {mode} ===")
        for k in ("port", "listener_started", "listener_survived_wrong",
                  "wrong_key_sender_rc", "valid_sender_rc", "receiver_rc",
                  "out_bytes", "errors"):
            if k in r: print(f"{k}: {r[k]}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
