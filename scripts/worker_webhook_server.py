#!/usr/bin/env python3
"""Lightweight webhook server that wakes up telegram_queue_worker.py on demand.

Cloudflare Worker (the Telegram webhook) calls POST /wake whenever an admin
uploads or forwards a game. Runs cleanly on Railway, Render, Koyeb, Fly.io,
a VPS, or a local PC — zero dependency on GitHub Actions billing.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import telegram_queue_worker as tqw

PORT = int(os.environ.get("PORT", "8080"))
ADMIN_SECRET = os.environ.get("TG_CF_ADMIN_SECRET", "").strip()
POLL_INTERVAL_SEC = int(os.environ.get("TG_WAKE_POLL_SEC", "0"))  # 0 = pure webhook

_state_lock = threading.Lock()
_running = False
_rerun_requested = False
_last_started = ""
_last_finished = ""
_last_error = ""
_runs_completed = 0


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _run_queue_loop() -> None:
    global _running, _rerun_requested, _last_started, _last_finished, _last_error, _runs_completed
    try:
        while True:
            _last_started = _iso_now()
            _last_error = ""
            try:
                asyncio.run(tqw.process_all())
                _runs_completed += 1
            except Exception as exc:
                _last_error = str(exc)[:300]
                print(f"[wake-worker] ERROR: {exc}", flush=True)
            _last_finished = _iso_now()
            with _state_lock:
                if _rerun_requested:
                    _rerun_requested = False
                    continue
                _running = False
                break
    except Exception:
        with _state_lock:
            _running = False


def trigger_wake() -> bool:
    """Start processing the queue in the background, or flag a rerun if busy."""
    global _running, _rerun_requested
    with _state_lock:
        if _running:
            _rerun_requested = True
            return False
        _running = True
        _rerun_requested = False
    t = threading.Thread(target=_run_queue_loop, name="tg-queue-drain", daemon=True)
    t.start()
    return True


def _optional_poller() -> None:
    if POLL_INTERVAL_SEC <= 0:
        return
    while True:
        time.sleep(max(30, POLL_INTERVAL_SEC))
        try:
            q = tqw.cf_bot_state({"action": "queue_summary"})
            counts = q.get("counts") or {}
            if int(counts.get("queued") or 0) > 0:
                trigger_wake()
        except Exception as exc:
            print(f"[wake-poller] check error: {exc}", flush=True)


def _is_authorized(auth_header: str) -> bool:
    if not ADMIN_SECRET:
        return False
    expected = f"Bearer {ADMIN_SECRET}"
    return hmac.compare_digest(auth_header.strip(), expected)


class WakeHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path in ("/", "/health", "/status"):
            with _state_lock:
                snap = {
                    "ok": True,
                    "service": "tweve-telegram-runner",
                    "running": _running,
                    "rerunPending": _rerun_requested,
                    "runsCompleted": _runs_completed,
                    "lastStarted": _last_started,
                    "lastFinished": _last_finished,
                    "lastError": _last_error,
                }
            self._send_json(200, snap)
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/wake":
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        if not _is_authorized(self.headers.get("Authorization", "")):
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return
        started = trigger_wake()
        print(f"[wake-worker] /wake received (started={started})", flush=True)
        self._send_json(202, {"ok": True, "started": started, "running": True})

    def log_message(self, format: str, *args) -> None:
        # Suppress noisy access logs; print only important events above
        return


def main() -> None:
    if POLL_INTERVAL_SEC > 0:
        threading.Thread(target=_optional_poller, name="tg-wake-poller", daemon=True).start()
    # On cold start, drain any games already waiting in D1 queue
    trigger_wake()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), WakeHandler)
    print(f"[wake-worker] Listening on :{PORT} (poll={POLL_INTERVAL_SEC}s)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
