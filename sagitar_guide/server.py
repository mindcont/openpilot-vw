#!/usr/bin/env python3
"""静止操作引导服务(仅用标准库)。

作用:提供网页引导界面,并把每一步操作的开始/结束事件写入 logs/<session>.jsonl。
事件时间用服务端时钟记录:墙钟(wall)、开机时钟(boot,对应 openpilot 的 logMonoTime)、单调时钟(mono)。

用法:
  python3 server.py                       # 只监听 127.0.0.1:8765
  ssh -L 8765:127.0.0.1:8765 wio          # 在本机建立隧道,然后用浏览器打开 http://127.0.0.1:8765
  python3 server.py --host 0.0.0.0 --token 随机串   # 对外监听时必须设置 token

安全提示:本服务没有用户体系。--token 只是一个共享口令,走明文 HTTP;
默认只监听本机回环地址,建议始终通过 SSH 隧道访问。本服务不会向车辆发送任何报文。
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import socket
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(HERE, "logs")
BOOT = getattr(time, "CLOCK_BOOTTIME", None)
SESSION_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
EVENTS = {"preflight_ok", "step_start", "step_end", "step_skip", "step_cancel",
          "step_redo", "note", "session_end", "session_resume"}
MAX_BODY = 64 * 1024
LOCK = threading.Lock()
SEQ = {}


def clocks():
    d = {"wall_ns": time.time_ns(), "mono_ns": time.monotonic_ns()}
    if BOOT is not None:
        d["boot_ns"] = time.clock_gettime_ns(BOOT)
    return d


def iso(wall_ns):
    return datetime.fromtimestamp(wall_ns / 1e9).astimezone().isoformat(timespec="milliseconds")


def append(session, rec):
    os.makedirs(LOGDIR, exist_ok=True)
    path = os.path.join(LOGDIR, session + ".jsonl")
    with LOCK:
        SEQ[session] = SEQ.get(session, 0) + 1
        rec["seq"] = SEQ[session]
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return rec["seq"]


def file_sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def make_handler(token):
    class H(BaseHTTPRequestHandler):
        server_version = "SagitarGuide/1"

        def log_message(self, fmt, *args):  # 保持控制台安静
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _authed(self, qs):
            if not token:
                return True
            got = (qs.get("t") or [""])[0]
            return hmac.compare_digest(got.encode(), token.encode())

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return None
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return None

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if not self._authed(qs):
                return self._send(403, {"ok": False, "error": "bad token"})
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/steps.json":
                with open(os.path.join(HERE, "steps.json"), "rb") as f:
                    return self._send(200, f.read())
            if u.path == "/api/clock":
                return self._send(200, clocks())
            return self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if not self._authed(qs):
                return self._send(403, {"ok": False, "error": "bad token"})
            body = self._body()
            if not isinstance(body, dict):
                return self._send(400, {"ok": False, "error": "bad body"})
            recv = clocks()
            if u.path == "/api/session":
                sid = datetime.now().strftime("%Y%m%d-%H%M%S")
                rec = {"event": "session_start", "session": sid,
                       "recv_wall_ns": recv["wall_ns"], "recv_boot_ns": recv.get("boot_ns"),
                       "recv_mono_ns": recv["mono_ns"], "recv_iso": iso(recv["wall_ns"]),
                       "host": socket.gethostname(),
                       "steps_sha256": file_sha256(os.path.join(HERE, "steps.json")),
                       "client_ua": self.headers.get("User-Agent", "")[:200]}
                append(sid, rec)
                return self._send(200, {"ok": True, "session": sid, **recv})
            if u.path == "/api/event":
                sid = str(body.get("session", ""))
                ev = str(body.get("event", ""))
                if not SESSION_RE.match(sid) or ev not in EVENTS:
                    return self._send(400, {"ok": False, "error": "bad session/event"})
                rec = {"event": ev, "session": sid,
                       "step_id": str(body.get("step_id", ""))[:64],
                       "idx": body.get("idx"),
                       "note": str(body.get("note", ""))[:500],
                       "auto": bool(body.get("auto", False)),
                       "client_ms": body.get("client_ms"),
                       "offset_ms": body.get("offset_ms"),
                       "recv_wall_ns": recv["wall_ns"], "recv_boot_ns": recv.get("boot_ns"),
                       "recv_mono_ns": recv["mono_ns"]}
                # 事件发生时刻的估计值:客户端时间 + 与服务端的时钟偏移;没有偏移时退化为接收时刻
                est_wall_ns = recv["wall_ns"]
                try:
                    if rec["client_ms"] is not None and rec["offset_ms"] is not None:
                        est_wall_ns = int((float(rec["client_ms"]) + float(rec["offset_ms"])) * 1e6)
                except (TypeError, ValueError):
                    pass
                delta = recv["wall_ns"] - est_wall_ns
                if delta < 0 or delta > 600 * 10**9:   # 不合理的偏移(未来或超过 10 分钟)则放弃修正
                    delta = 0
                    est_wall_ns = recv["wall_ns"]
                rec["t_wall_ns"] = est_wall_ns
                rec["t_boot_ns"] = (recv["boot_ns"] - delta) if "boot_ns" in recv else None
                rec["t_mono_ns"] = recv["mono_ns"] - delta
                rec["t_iso"] = iso(est_wall_ns)
                seq = append(sid, rec)
                return self._send(200, {"ok": True, "seq": seq, **recv})
            return self._send(404, {"ok": False, "error": "not found"})

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="", help="对外监听时必须设置;访问时在网址后加 ?t=<token>")
    a = ap.parse_args()
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.token:
        raise SystemExit("拒绝在非本机地址上无口令监听:请加 --token,或改用 SSH 隧道。")
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(a.token))
    shown = a.host if a.host not in ("0.0.0.0", "::") else "<wio-tailscale-ip>"
    url = f"http://{shown}:{a.port}/" + (f"?t={a.token}" if a.token else "")
    print(f"listening on {a.host}:{a.port}  logs -> {LOGDIR}")
    print(f"访问地址示例: {url}  (用 tailscale ip 替换 <wio-tailscale-ip>)")
    print("boot clock:", "CLOCK_BOOTTIME" if BOOT is not None else "不可用(非 Linux)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
