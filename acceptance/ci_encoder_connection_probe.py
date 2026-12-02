import json, os, shutil, socket, subprocess, sys
from pathlib import Path
cand = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/opt/cueporch/service/_internal/media-tools/ffmpeg")
if not cand.is_file(): raise FileNotFoundError(str(cand))
libs = str(cand.parent.parent)
roles = [("packaged", str(cand))]
sff = shutil.which("ffmpeg")
if sff and Path(sff).resolve() != cand.resolve(): roles.append(("system", sff))
for role, binary in roles:
    for host in ("localhost", "127.0.0.1"):
        for use_env in (True, False):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind((host, 0))
            listener.listen(1)
            listener.settimeout(3)
            port = listener.getsockname()[1]
            env = os.environ.copy()
            if use_env: env["LD_LIBRARY_PATH"] = libs
            else: env.pop("LD_LIBRARY_PATH", None)
            cmd = [binary, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=16x16:rate=1", "-c:v", "flv1", "-f", "flv", f"rtmp://{host}:{port}/live/synthetic"]
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=env)
            accepted = False
            try:
                conn, _ = listener.accept()
                accepted = True
                conn.close()
            except socket.timeout: pass
            timeout = False
            exit_code = None
            try:
                exit_code = proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                timeout = True
                proc.kill()
                proc.wait()
            listener.close()
            print(json.dumps({"role": role, "host": host, "env": use_env, "tcp_accepted": accepted, "exit_code": exit_code, "timeout": timeout}))
