#!/usr/bin/env python3
"""Cloud MTProto worker that drains queued Telegram game uploads (up to 10,000 files,
up to 2 GB - 4 GB each) at datacenter speed into GitHub Release v1.0 or Cloudflare R2."""
from __future__ import annotations

import asyncio
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession

from game_playability import Rejected, is_archive_name, prepare_upload

BOT_TOKEN = os.environ["TG_BOT_TOKEN"]
WORKER_URL = os.environ.get("TG_CF_WORKER_URL", "https://tweve-games-store-api.tweveproject.workers.dev").rstrip("/")
ADMIN_SECRET = os.environ["TG_CF_ADMIN_SECRET"]
GH_REPO = os.environ.get("TG_GITHUB_REPO", "tweveproject-del/Tweve-Games-Store")
GH_TAG = os.environ.get("TG_GITHUB_STORE_TAG", "v1.0")

# Official open-source Telegram Desktop API ID/Hash for MTProto bot transport
API_ID = 2040
API_HASH = "b18441a1ff607e10a989891a5462e627"
PART_SIZE = 16 * 1024 * 1024  # 16 MB R2 multipart chunks
COOLDOWN_BETWEEN_GAMES_SEC = int(os.environ.get("TG_COOLDOWN_SEC", "20"))
MAX_JOBS_PER_RUN = int(os.environ.get("TG_MAX_JOBS", "0"))  # 0 = unlimited with cooldown


def cf_bot_state(payload: dict) -> dict:
    req = urllib.request.Request(
        f"{WORKER_URL}/api/admin/bot/state",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {ADMIN_SECRET}",
            "Content-Type": "application/json",
            "User-Agent": "TweveCloudWorker/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def tg_http(method: str, payload: dict) -> dict:
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}


_TITLE_ACRONYMS = {
    "GTA", "WWE", "UFC", "NBA", "NFL", "FIFA", "PES", "SOCOM", "MTX", "TNA",
    "SSX", "TOCA", "PGA", "NY", "USA", "US", "EA", "FC", "NASCAR", "II", "III",
    "IV", "VI", "VII", "VIII", "IX", "HD", "3D", "2D", "VR", "FPS", "RPG",
    "DBZ", "COD", "GOW", "NFS", "MK", "KOF", "D-DAY", "U.S.",
}
_TITLE_LOWER = {
    "a", "an", "and", "as", "at", "but", "by", "for", "from", "in", "into",
    "nor", "of", "on", "or", "over", "the", "to", "with", "de", "el", "la", "no",
}
_TITLE_BRANDS = {
    "efootball": "eFootball",
    "motogp": "MotoGP",
    "prostreet": "ProStreet",
    "spiderman": "Spider-Man",
    "spider-man": "Spider-Man",
    "xmen": "X-Men",
    "x-men": "X-Men",
    "gunshowdown": "Gun Showdown",
    "carrriben": "Caribbean",
    "carribean": "Caribbean",
    "pac-man": "Pac-Man",
    "d-day": "D-Day",
    "u.s.": "U.S.",
    "u.s": "U.S.",
}


def _smart_title_case(text: str) -> str:
    words = [w for w in text.split() if w]
    out = []
    for idx, word in enumerate(words):
        prev_sub = idx > 0 and bool(re.search(r"[:\-–—]$", words[idx - 1]))
        trimmed = re.sub(r"^['\"(]+|['\"),!:]+$", "", word)
        bare = re.sub(r"\.+$", "", trimmed)
        low_full, low_bare = trimmed.lower(), bare.lower()
        if low_full in _TITLE_BRANDS:
            out.append(word.replace(trimmed, _TITLE_BRANDS[low_full], 1))
        elif low_bare in _TITLE_BRANDS:
            out.append(word.replace(bare, _TITLE_BRANDS[low_bare], 1))
        elif trimmed.upper() in _TITLE_ACRONYMS:
            out.append(word.replace(trimmed, trimmed.upper(), 1))
        elif bare.upper() in _TITLE_ACRONYMS:
            out.append(word.replace(bare, bare.upper(), 1))
        elif re.match(r"^2k\d{2}$", bare, flags=re.IGNORECASE):
            out.append(word.replace(bare, bare.upper(), 1))
        elif re.match(r"^fc\d{2}$", bare, flags=re.IGNORECASE):
            out.append(word.replace(bare, f"FC {bare[2:]}", 1))
        elif 0 < idx < len(words) - 1 and not prev_sub and low_bare in _TITLE_LOWER:
            out.append(word.replace(bare, low_bare, 1))
        elif re.search(r"[a-z]", bare) and re.search(r"[A-Z]", bare[1:]):
            out.append(word)
        elif "-" in bare and len(bare) > 2:
            cap = "-".join(p[0].upper() + p[1:].lower() if p else "" for p in bare.split("-"))
            out.append(word.replace(bare, cap, 1))
        elif bare:
            cap = bare[0].upper() + bare[1:].lower()
            out.append(word.replace(bare, cap, 1))
        else:
            out.append(word)
    return " ".join(out)


def clean_title(file_name: str) -> str:
    s = str(file_name or "").strip()
    if not s:
        return "TweveGames Title"
    s = re.sub(
        r"(?:\.(?:apk|xapk|apks|obb|iso|cso|chd|pbp|bin|cue|img|mdf|nrg|zip|7z|rar|ray|gz|tar|rom|nds|gba|gbc|gb|nes|sfc|smc|n64|z64|v64|3ds|cia))+$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    if re.search(r"@sfg2uzbot|\bsfg2\b", s, flags=re.IGNORECASE):
        return "Special Forces Group 2"
    s = re.sub(r"[™®©]", " ", s)
    s = re.sub(r"[+_•·|]+", " ", s)
    s = re.sub(r"https?://\S+", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:t\.me|www\.)\S+", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[-–—]?\s*@[a-z0-9_]+", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"@+", " ", s)
    s = re.sub(
        r"\b(?:easyapk|apkpure|apkcombo|apkmody|moddroid|happymod|rexdl|revdl|pdalife|oceanofapk|an1|5play|liteapks|androeed|googlecus|readnfo)\b",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\bby\s*[\(\[\{]?\s*mark[\s._-]*henry[\s._-]*(?:gam\w*)?[\s0-9.\)\]\}]*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bmark[\s._-]*henry[\s._-]*(?:gam\w*)?[\s0-9.]*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bby\s*[\(\[\{]?\s*cmck[\s._-]*(?:gam\w*)?[\s0-9.\)\]\}]*", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bcmck[\s._-]*gam\w*\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bby\s*[\(\[\{][^)\]}]*[\)\]\}]?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*\d{3,5}\s*[-–—]\s*", "", s)
    s = re.sub(r"^\s*RLGM\s*\d+(?:\.\d+)*\s*[.\-–—]?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*(?:PSP|PS2|PS1|PSX|PPSSPP|APK|NDS|GBA)\s*[-–—:]\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(
        r"[\(\[\{]\s*(?:ps[2345]\s*(?:graphics|camera)[^)\]}]*|camera\s*ps\d+[^)\]}]*|usa|europe|eur|japan|jpn|world|spain|multi\d*|v\d+[\d.]*|beta[^)\]}]*|pre-?alpha[^)\]}]*|part\s*\d+|normal[^)\]}]*|remastered[^)\]}]*|hack\s*edition|highly\s*compressed|unlocked|mod(?:ded)?[^)\]}]*)\s*[\)\]\}]?",
        " ",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"[\(\[\{]\s*[\)\]\}]", " ", s)
    s = re.sub(r"[\[\{][^\]\}]*$", " ", s)
    s = re.sub(r"\([^)]*$", " ", s)
    s = re.sub(r"\bv\s*\d+(?:\.\d+)*\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b\d+\.\d+(?:\.\d+)*(?:v|b)?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bps5\s+graphics\s*(?:enhanced)?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bgraphics\s+enhanced\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bhighly\s+compressed\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bonly\s+iso\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bno\s+savedata\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\btexture\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bfor\s+ppsspp\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bppsspp\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bpre-?alpha\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bmoddedunchained\b", "Unchained", s, flags=re.IGNORECASE)
    s = re.sub(r"\bmodded\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:unlocked|full\s+apk|apk|obb|usa|europe|eur|japan|jpn|spain|remastered)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:cmra\s+lejana|pc-normal\s+c|chelito\s+english\s+version)\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bE\s+FOOTBALL\b", "eFootball", s, flags=re.IGNORECASE)
    s = re.sub(r"\bWWE\s*2K\s+(\d{2})\b", r"WWE 2K\1", s, flags=re.IGNORECASE)
    s = re.sub(r"\bX\s+Men\b", "X-Men", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSpider\s+Man\b", "Spider-Man", s, flags=re.IGNORECASE)
    s = re.sub(r"\bEA[-\s]+Sports\s+FC\s*(\d{2})(?:\s+NC)?\b", r"EA Sports FC \1", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*FC\s*(\d{2})\s*$", r"EA Sports FC \1", s, flags=re.IGNORECASE)
    s = re.sub(r"\bMoto\s+GP\b", "MotoGP", s, flags=re.IGNORECASE)
    s = re.sub(r"\bMotoGP\s*23\s+F40\b", "MotoGP 23", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCrash\s+OF\s+TITAN\b", "Crash of the Titans", s, flags=re.IGNORECASE)
    s = re.sub(r"\bNaruto\s+Impact\s+mode\b", "Naruto Shippuden: Ultimate Ninja Impact", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSimpsons\s+El\s+Videojuego\b", "The Simpsons Game", s, flags=re.IGNORECASE)
    s = re.sub(r"\bMortal\s+Kombat\s+1\s+Unchained\b", "Mortal Kombat: Unchained", s, flags=re.IGNORECASE)
    s = re.sub(r"\b(?:mod|psp|ps2|by|nc)\s*$", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b2\s+0\s*$", " ", s)
    s = re.sub(r"[\[\]{}()]+", " ", s)
    s = re.sub(r"\s*,\s*", " ", s)
    s = re.sub(r"\s*[-–—:]+\s*$", "", s)
    s = re.sub(r"^\s*[-–—:]+\s*", "", s)
    s = re.sub(r"\s+-\s+", ": ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return "TweveGames Title"
    return (_smart_title_case(s)[:110] or "TweveGames Title")


def slugify_id(title: str, system: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:42] or "game"
    sys_slug = re.sub(r"[^a-z0-9]+", "", system.lower())
    suffix = secrets.token_hex(2)
    return f"{slug}-{suffix}" if slug.endswith(f"-{sys_slug}") else f"{slug}-{sys_slug}-{suffix}"


def fmt_size(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / (1024 ** 3):.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / (1024 ** 2):.1f} MB"
    return f"{max(1, n // 1024)} KB"


def try_auto_cover(title: str, game_id: str) -> None:
    """Attempt a quick Wikipedia thumbnail fetch as an initial auto-cover before user sends custom photo."""
    try:
        from PIL import Image
        search_url = "https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=1&srsearch=" + urllib.parse.quote(f"{title} video game")
        req = urllib.request.Request(search_url, headers={"User-Agent": "TweveGamesBot/1.0"})
        sdata = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        hits = sdata.get("query", {}).get("search", [])
        if not hits:
            return
        page_title = hits[0]["title"].replace(" ", "_")
        sum_url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(page_title)
        pdata = json.loads(urllib.request.urlopen(urllib.request.Request(sum_url, headers={"User-Agent": "TweveGamesBot/1.0"}), timeout=10).read().decode("utf-8"))
        img_url = (pdata.get("originalimage") or pdata.get("thumbnail") or {}).get("source")
        if not img_url:
            return
        raw = urllib.request.urlopen(urllib.request.Request(img_url, headers={"User-Agent": "TweveGamesBot/1.0"}), timeout=15).read()
        im = Image.open(io.BytesIO(raw)).convert("RGBA")
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        put_req = urllib.request.Request(
            f"{WORKER_URL}/api/admin/r2/covers/{urllib.parse.quote(game_id)}.png",
            data=buf.getvalue(),
            method="PUT",
            headers={"Authorization": f"Bearer {ADMIN_SECRET}", "Content-Type": "application/octet-stream"},
        )
        urllib.request.urlopen(put_req, timeout=20).read()
    except Exception:
        pass


def upload_to_r2(file_path: Path, r2_key: str, job_id: int = 0, on_progress=None) -> None:
    req = urllib.request.Request(
        f"{WORKER_URL}/api/admin/r2-mp/{urllib.parse.quote(r2_key)}?action=create",
        data=b"{}",
        method="POST",
        headers={"Authorization": f"Bearer {ADMIN_SECRET}", "Content-Type": "application/json", "User-Agent": "TweveCloudWorker/2.0"},
    )
    upload_id = json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))["uploadId"]
    total = file_path.stat().st_size
    uploaded = 0
    last_hb = 0.0
    parts = []
    part_num = 1
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(PART_SIZE)
            if not chunk:
                break
            part_url = f"{WORKER_URL}/api/admin/r2-mp/{urllib.parse.quote(r2_key)}?action=part&uploadId={urllib.parse.quote(upload_id)}&partNumber={part_num}"
            for attempt in range(1, 5):
                try:
                    preq = urllib.request.Request(
                        part_url,
                        data=chunk,
                        method="PUT",
                        headers={"Authorization": f"Bearer {ADMIN_SECRET}", "Content-Type": "application/octet-stream", "User-Agent": "TweveCloudWorker/2.0"},
                    )
                    pinfo = json.loads(urllib.request.urlopen(preq, timeout=180).read().decode("utf-8"))
                    parts.append(pinfo)
                    break
                except Exception:
                    if attempt == 4:
                        raise
                    time.sleep(3 * attempt)
            uploaded += len(chunk)
            if on_progress:
                on_progress(uploaded, total)
            now = time.time()
            if job_id and now - last_hb >= 10.0:
                last_hb = now
                if send_heartbeat(job_id, uploaded):
                    raise JobCancelled("Cancelled by admin during R2 upload")
            part_num += 1
    creq = urllib.request.Request(
        f"{WORKER_URL}/api/admin/r2-mp/{urllib.parse.quote(r2_key)}?action=complete&uploadId={urllib.parse.quote(upload_id)}",
        data=json.dumps({"parts": parts}).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {ADMIN_SECRET}", "Content-Type": "application/json", "User-Agent": "TweveCloudWorker/2.0"},
    )
    urllib.request.urlopen(creq, timeout=60).read()


def ensure_gh_release() -> None:
    res = subprocess.run(["gh", "release", "view", GH_TAG, "-R", GH_REPO], capture_output=True)
    if res.returncode != 0:
        subprocess.run(["gh", "release", "create", GH_TAG, "-R", GH_REPO, "--title", "TweveGames Store v1.0", "--notes", "TweveGames Store Assets"], check=True)


class JobCancelled(Exception):
    """Raised immediately when admin cancels a job or stops all jobs."""


def send_heartbeat(job_id: int, bytes_done: int = 0) -> bool:
    """Returns True if admin cancelled this job."""
    try:
        res = cf_bot_state({"action": "heartbeat_job", "jobId": job_id, "bytesDone": int(bytes_done)})
        return bool(res.get("cancelled") or res.get("status") == "cancelled")
    except Exception:
        return False


def download_r2_resumable(r2_key: str, dest_path: Path, expected_size: int, job_id: int, on_progress=None) -> int:
    """Download from R2 using 16 MB Range requests with automatic resume & retries (handles 5 GB+ safely)."""
    url = f"{WORKER_URL}/api/admin/r2/{urllib.parse.quote(r2_key)}"
    chunk_size = 16 * 1024 * 1024
    offset = 0
    total = int(expected_size or 0)
    last_hb = 0.0
    with dest_path.open("wb") as out_f:
        while True:
            end = (offset + chunk_size - 1) if total <= 0 else min(offset + chunk_size - 1, total - 1)
            if total > 0 and offset >= total:
                break
            got_chunk = False
            last_err = None
            for attempt in range(1, 7):
                try:
                    req = urllib.request.Request(
                        url,
                        headers={
                            "Authorization": f"Bearer {ADMIN_SECRET}",
                            "User-Agent": "TweveCloudWorker/1.0",
                            "Range": f"bytes={offset}-{end}",
                        },
                    )
                    with urllib.request.urlopen(req, timeout=180) as resp:
                        cr = resp.headers.get("Content-Range", "")
                        if total <= 0 and "/" in cr:
                            try:
                                total = int(cr.split("/")[-1])
                            except Exception:
                                pass
                        elif total <= 0 and resp.headers.get("Content-Length"):
                            if resp.status == 200:
                                total = int(resp.headers.get("Content-Length"))
                        while True:
                            blk = resp.read(1024 * 1024)
                            if not blk:
                                break
                            out_f.write(blk)
                            offset += len(blk)
                            now = time.time()
                            if on_progress:
                                on_progress(offset, total or offset)
                            if now - last_hb >= 15.0:
                                last_hb = now
                                if send_heartbeat(job_id, offset):
                                    raise JobCancelled("Cancelled by admin during R2 download")
                        got_chunk = True
                        if resp.status == 200 or (total > 0 and offset >= total):
                            return offset
                        break
                except urllib.error.HTTPError as he:
                    if he.code == 416:
                        return offset
                    last_err = he
                except Exception as exc:
                    last_err = exc
                time.sleep(min(15, 2 * attempt))
            if not got_chunk:
                raise RuntimeError(f"R2 download failed at {offset}: {last_err}")
    return offset


def compress_file_to_zip(src_path: Path, dst_zip: Path, inner_name: str | None = None, level: int = 4, on_progress=None) -> Path:
    """Stream-compress large files (up to 5 GB+) to ZIP64 with live progress."""
    entry_name = inner_name or src_path.name
    total = src_path.stat().st_size
    done = 0
    zinfo = zipfile.ZipInfo(filename=entry_name, date_time=time.localtime(src_path.stat().st_mtime)[:6])
    zinfo.compress_type = zipfile.ZIP_DEFLATED
    zinfo.file_size = total
    with zipfile.ZipFile(dst_zip, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=level, allowZip64=True) as zf:
        with zf.open(zinfo, mode="w", force_zip64=True) as zout, src_path.open("rb") as fin:
            while True:
                buf = fin.read(1024 * 1024)
                if not buf:
                    break
                zout.write(buf)
                done += len(buf)
                if on_progress:
                    on_progress(done, total)
    return dst_zip


def upload_to_github(file_path: Path, asset_name: str, job_id: int = 0, on_progress=None) -> int:
    """Stream-upload directly to GitHub Release with strict socket timeouts, background heartbeat & auto-retry."""
    ensure_gh_release()
    info = cf_bot_state({"action": "get_gh_upload_info", "assetName": asset_name})
    if not info.get("ok") or not info.get("uploadUrlBase") or not info.get("ghToken"):
        raise RuntimeError(info.get("error") or "GitHub upload session unavailable")

    upload_url = f"{info['uploadUrlBase']}?name={urllib.parse.quote(asset_name)}"
    parsed = urllib.parse.urlparse(upload_url)
    total = file_path.stat().st_size
    gh_token = info["ghToken"]

    last_err = None
    for attempt in range(1, 5):
        conn = None
        stop_hb = False
        sent_ref = [0]

        def hb_loop():
            import threading
            while not stop_hb:
                time.sleep(15.0)
                if not stop_hb and job_id:
                    if send_heartbeat(job_id, sent_ref[0]):
                        cancelled_ref[0] = True
                        if conn:
                            try:
                                conn.close()
                            except Exception:
                                pass
                        break

        import threading
        cancelled_ref = [False]
        hb_thread = threading.Thread(target=hb_loop, daemon=True)
        hb_thread.start()
        try:
            # 120s socket timeout prevents false restarts on slower mobile/WiFi uplinks
            conn = http.client.HTTPSConnection(parsed.netloc, timeout=120)
            path_q = f"{parsed.path}?{parsed.query}"
            conn.putrequest("POST", path_q)
            conn.putheader("Authorization", f"Bearer {gh_token}")
            conn.putheader("Accept", "application/vnd.github+json")
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(total))
            conn.putheader("User-Agent", "TweveCloudWorker/2.0")
            conn.endheaders()

            sent = 0
            with file_path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    if cancelled_ref[0]:
                        raise JobCancelled("Cancelled by admin during GitHub upload")
                    conn.send(chunk)
                    sent += len(chunk)
                    sent_ref[0] = sent
                    if on_progress:
                        on_progress(sent, total)

            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                data = json.loads(body)
                return int(data["id"])
            last_err = RuntimeError(f"GitHub HTTP {resp.status}: {body[:160]}")
        except JobCancelled:
            raise
        except Exception as exc:
            if cancelled_ref[0]:
                raise JobCancelled("Cancelled by admin during GitHub upload") from exc
            last_err = exc
        finally:
            stop_hb = True
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        time.sleep(3 * attempt)
    raise RuntimeError(f"GitHub upload failed: {last_err}")


def action_buttons(game_id: str, system: str) -> dict:
    alt = "PSP" if system == "PS2" else "PS2"
    return {
        "inline_keyboard": [
            [
                {"text": "📷 Weka Picha ya Game", "callback_data": f"cover_set:{game_id}"},
                {"text": "⏭ Ruka Picha", "callback_data": f"cover_skip:{game_id}"},
            ],
            [
                {"text": f"🕹 Badili -> {alt}", "callback_data": f"sys:{game_id}:{alt}"},
                {"text": "💰 Weka Bei (TZS)", "callback_data": f"price_set:{game_id}"},
            ],
        ]
    }


async def ensure_tg_client(client_holder: list):
    if client_holder[0] is not None:
        return client_holder[0]
    saved_session = cf_bot_state({"action": "get_session"}).get("session", "")
    client = TelegramClient(StringSession(saved_session), API_ID, API_HASH)
    try:
        await client.start(bot_token=BOT_TOKEN)
    except Exception:
        try:
            await client.disconnect()
        except Exception:
            pass
        cf_bot_state({"action": "clear_session"})
        client = TelegramClient(StringSession(""), API_ID, API_HASH)
        await client.start(bot_token=BOT_TOKEN)
    new_session = client.session.save()
    if new_session and new_session != saved_session:
        cf_bot_state({"action": "save_session", "session": new_session})
    client_holder[0] = client
    return client


async def process_all() -> None:
    client_holder = [None]

    total_processed = 0
    try:
        while True:
            if MAX_JOBS_PER_RUN > 0 and total_processed >= MAX_JOBS_PER_RUN:
                print(f"Reached batch limit ({MAX_JOBS_PER_RUN}). Pausing until next scheduled run.", flush=True)
                break
            if total_processed > 0 and COOLDOWN_BETWEEN_GAMES_SEC > 0:
                print(f"Cooldown {COOLDOWN_BETWEEN_GAMES_SEC}s before next game...", flush=True)
                time.sleep(COOLDOWN_BETWEEN_GAMES_SEC)
            claimed = cf_bot_state({"action": "claim_jobs", "limit": 1, "allowR2Migrate": True}).get("jobs", [])
            if not claimed:
                print(f"Queue empty. Processed {total_processed} jobs.", flush=True)
                break

            for job in claimed:
                job_id = int(job["id"])
                chat_id = int(job["chat_id"])
                msg_id = int(job["message_id"])
                status_msg_id = int(job.get("status_message_id") or 0)
                file_id = str(job.get("file_id") or "")
                is_r2_migrate = file_id.startswith("r2_migrate:")
                file_name = job["file_name"]
                storage = "github" if is_r2_migrate else job["storage"]
                system = job.get("system") or "PSP"
                user_id = job["telegram_user_id"]
                ext = (file_name.rsplit(".", 1)[-1] if "." in file_name else "iso").lower()
                title = clean_title(file_name)
                game_id = str(job.get("game_id") or "").strip() or slugify_id(title, system)
                key_name = f"{game_id}.{ext}"
                storage_label = "🐙 GitHub Release" if storage != "r2" else "☁️ Cloudflare R2"

                tmp_dir = Path(tempfile.gettempdir()) / f"tg_job_{job_id}"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                local_file = tmp_dir / key_name
                try:
                    if not status_msg_id and chat_id:
                        sent = tg_http("sendMessage", {
                            "chat_id": chat_id,
                            "parse_mode": "Markdown",
                            "text": f"⏳ *Inaandaa...*\n🎮 *{title}*",
                        })
                        status_msg_id = int((sent.get("result") or {}).get("message_id") or 0)

                    expected_sz = int(job.get("file_size") or 0)
                    if local_file.exists() and expected_sz > 0 and local_file.stat().st_size == expected_sz:
                        print(f"Reusing cached download for job {job_id}: {local_file}", flush=True)
                    elif is_r2_migrate:
                        if status_msg_id:
                            tg_http("editMessageText", {
                                "chat_id": chat_id,
                                "message_id": status_msg_id,
                                "parse_mode": "Markdown",
                                "text": f"📥 *Inapakua kutoka R2 (0%)...*\n🎮 *{title}*",
                            })
                        last_dl_edit = [0.0]

                        def r2_dl_cb(cur_dl: int, total_dl: int) -> None:
                            now = time.time()
                            if status_msg_id and (now - last_dl_edit[0] >= 4.0 or (total_dl > 0 and cur_dl >= total_dl)):
                                last_dl_edit[0] = now
                                pct = int(cur_dl * 100 / total_dl) if total_dl > 0 else 0
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": f"📥 *Inapakua kutoka R2 ({pct}%)...*\n🎮 *{title}* ({fmt_size(cur_dl)} / {fmt_size(total_dl or cur_dl)})",
                                })

                        download_r2_resumable(file_name, local_file, int(job.get("file_size") or 0), job_id, on_progress=r2_dl_cb)
                    else:
                        if status_msg_id:
                            tg_http("editMessageText", {
                                "chat_id": chat_id,
                                "message_id": status_msg_id,
                                "parse_mode": "Markdown",
                                "text": f"⏳ *Inapakua kutoka Telegram...*\n🎮 *{title}*\n📦 Inaelekea: *{storage_label}*",
                            })

                        client = await ensure_tg_client(client_holder)
                        tg_msg = await client.get_messages(chat_id, ids=msg_id)
                        if not tg_msg or not tg_msg.media:
                            raise RuntimeError("Telegram message/media not found")

                        last_edit = [0.0]
                        last_tg_hb = [0.0]

                        def progress_cb(current: int, total: int) -> None:
                            now = time.time()
                            if now - last_tg_hb[0] >= 15.0:
                                last_tg_hb[0] = now
                                if send_heartbeat(job_id, current):
                                    raise JobCancelled("Cancelled by admin during Telegram download")
                            if total > 0 and now - last_edit[0] >= 5.0 and status_msg_id:
                                last_edit[0] = now
                                pct = int(current * 100 / total)
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": f"⏳ *Inapakua kutoka Telegram ({pct}%)...*\n🎮 *{title}* ({fmt_size(current)} / {fmt_size(total)})",
                                })

                        await client.download_media(
                            tg_msg,
                            file=str(local_file),
                            progress_callback=progress_cb,
                        )

                    if status_msg_id:
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "parse_mode": "Markdown",
                            "text": (
                                f"🔍 *Inakagua kama inaweza kuchezwa kwenye TG...*\n"
                                f"🎮 *{title}*\n"
                                f"📦 {fmt_size(local_file.stat().st_size)}"
                            ),
                        })

                    extract_dir = tmp_dir / "extracted"
                    extract_dir.mkdir(parents=True, exist_ok=True)
                    orig_is_archive = is_archive_name(file_name)
                    analyze_start = time.time()
                    if orig_is_archive:
                        # Already compressed! Fast header/table analysis ONLY (< 25s) — NEVER extract multi-GB files!
                        try:
                            verdict = prepare_upload(local_file, file_name, work_dir=None)
                        except Rejected as rej:
                            cf_bot_state({
                                "action": "complete_job",
                                "jobId": job_id,
                                "status": "failed",
                                "errorMessage": rej.reason[:400],
                            })
                            reject_text = (
                                f"🛑 *Haiwezi kuchezwa kwenye TG*\n"
                                f"🎮 *{title}*\n"
                                f"📎 `{file_name}`\n\n"
                                f"{rej.reason}\n\n"
                                f"_Faili hili HALIJAPAKIWA._"
                            )
                            if status_msg_id:
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": reject_text,
                                })
                            else:
                                tg_http("sendMessage", {
                                    "chat_id": chat_id,
                                    "reply_to_message_id": msg_id,
                                    "parse_mode": "Markdown",
                                    "text": reject_text,
                                })
                            print(f"REJECTED job {job_id}: {rej.reason}", flush=True)
                            continue
                        # Keep the original already-compressed archive intact!
                        upload_path = local_file
                        ext = (file_name.rsplit(".", 1)[-1] if "." in file_name else verdict.format or "zip").lower()
                        system = verdict.system or system
                        verdict.keep_archive = True
                    else:
                        try:
                            verdict = prepare_upload(local_file, file_name, work_dir=extract_dir)
                        except Rejected as rej:
                            cf_bot_state({
                                "action": "complete_job",
                                "jobId": job_id,
                                "status": "failed",
                                "errorMessage": rej.reason[:400],
                            })
                            reject_text = (
                                f"🛑 *Haiwezi kuchezwa kwenye TG*\n"
                                f"🎮 *{title}*\n"
                                f"📎 `{file_name}`\n\n"
                                f"{rej.reason}\n\n"
                                f"_Faili hili HALIJAPAKIWA._"
                            )
                            if status_msg_id:
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": reject_text,
                                })
                            else:
                                tg_http("sendMessage", {
                                    "chat_id": chat_id,
                                    "reply_to_message_id": msg_id,
                                    "parse_mode": "Markdown",
                                    "text": reject_text,
                                })
                            print(f"REJECTED job {job_id}: {rej.reason}", flush=True)
                            continue
                        upload_path = verdict.upload_path or local_file
                        ext = (verdict.format or ext).lower()
                        system = verdict.system or system

                    analyze_secs = round(time.time() - analyze_start, 1)
                    print(f"ANALYSIS DONE job {job_id} in {analyze_secs}s ({system}/{ext})", flush=True)
                    # Auto-compress opened / large game files (up to 5 GB+) to ZIP — NEVER zip APK or already-compressed archives!
                    already_compressed = {
                        "apk", "xapk", "apks",
                        "zip", "7z", "rar", "ray", "gz", "tgz", "bz2", "xz", "tar", "cso", "chd", "zso",
                    }
                    compressed_note = ""
                    if not orig_is_archive and ext not in already_compressed:
                        orig_size = upload_path.stat().st_size
                        last_comp_edit = [0.0]
                        last_comp_hb = [0.0]

                        def comp_cb(done_c: int, tot_c: int) -> None:
                            now = time.time()
                            if now - last_comp_hb[0] >= 15.0:
                                last_comp_hb[0] = now
                                if send_heartbeat(job_id, done_c):
                                    raise JobCancelled("Cancelled by admin during compression")
                            if status_msg_id and (now - last_comp_edit[0] >= 4.0 or done_c >= tot_c):
                                last_comp_edit[0] = now
                                pct = int(done_c * 100 / tot_c) if tot_c > 0 else 0
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": (
                                        f"🗜 *Ina-compress kwenda ZIP ({pct}%)...*\n"
                                        f"🎮 *{title}* ({fmt_size(done_c)} / {fmt_size(orig_size)})"
                                    ),
                                })

                        zip_out = tmp_dir / f"{game_id}.zip"
                        if zip_out.exists() and zip_out.stat().st_size > 0:
                            print(f"Reusing cached zip for job {job_id}: {zip_out}", flush=True)
                        else:
                            compress_file_to_zip(upload_path, zip_out, inner_name=f"{game_id}.{ext}", level=4, on_progress=comp_cb)
                        zip_size = zip_out.stat().st_size
                        # If a huge 5 GB game compressed to > 1.95 GiB, try 7z ultra compression to fit GitHub 2 GiB limit
                        if zip_size > 1_950_000_000 and shutil.which("7z"):
                            seven_out = tmp_dir / f"{game_id}.7z"
                            subprocess.run(["7z", "a", "-t7z", "-mx=7", str(seven_out), str(upload_path)], check=False)
                            if seven_out.exists() and 0 < seven_out.stat().st_size < zip_size:
                                zip_out.unlink(missing_ok=True)
                                zip_out = seven_out
                                zip_size = seven_out.stat().st_size
                                ext = "7z"
                            else:
                                ext = "zip"
                        else:
                            ext = "zip"

                        if zip_size > 0 and (zip_size < orig_size or ext in {"iso", "bin", "img", "cue", "mdf", "nrg", "zip", "7z"}):
                            upload_path = zip_out
                            compressed_note = f"\n🗜 _Ime-compress: {fmt_size(orig_size)} → {fmt_size(zip_size)}_"
                    elif orig_is_archive:
                        compressed_note = "\n✅ _Tayari ilikuwa compressed — imekaguliwa tu bila ku-compress tena._"

                    key_name = f"{game_id}.{ext}"
                    actual_size = upload_path.stat().st_size
                    # Smart post-compression routing: GitHub Release (<= 1.9 GB) vs Cloudflare R2 (> 1.9 GB)
                    GH_MAX_SAFE = 1_950_000_000
                    if storage == "auto":
                        storage = "github" if actual_size <= GH_MAX_SAFE else "r2"
                    elif storage == "github" and actual_size > GH_MAX_SAFE:
                        print(f"File {fmt_size(actual_size)} exceeds GitHub limit; auto-routing to Cloudflare R2", flush=True)
                        storage = "r2"
                        compressed_note += "\n↪️ _Imebadilishwa auto kwenda Cloudflare R2 (> 1.9 GB)._"
                    storage_label = "🐙 GitHub Release" if storage != "r2" else "☁️ Cloudflare R2"

                    if status_msg_id:
                        note = compressed_note
                        if is_archive_name(file_name) and not verdict.keep_archive:
                            note = f"\n📂 _Imetolewa kutoka archive → `.{ext}`_{compressed_note}"
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "parse_mode": "Markdown",
                            "text": (
                                f"🚀 *Inapakia kwenye {storage_label} (0%)...*\n"
                                f"🎮 *{title}* ({fmt_size(actual_size)})"
                                f"{note}"
                            ),
                        })

                    sha = hashlib.sha256()
                    with upload_path.open("rb") as fh:
                        for blk in iter(lambda: fh.read(1024 * 1024), b""):
                            sha.update(blk)
                    digest = sha.hexdigest()

                    try_auto_cover(title, game_id)

                    r2_key = ""
                    asset_id = 0
                    last_up_edit = [0.0]
                    up_start = time.time()

                    def up_progress_cb(done_u: int, tot_u: int, label: str = "Cloudflare R2") -> None:
                        now = time.time()
                        if status_msg_id and (now - last_up_edit[0] >= 4.0 or done_u >= tot_u):
                            last_up_edit[0] = now
                            pct = int(done_u * 100 / tot_u) if tot_u > 0 else 0
                            elapsed = max(0.5, now - up_start)
                            spd = fmt_size(int(done_u / elapsed)) + "/s"
                            tg_http("editMessageText", {
                                "chat_id": chat_id,
                                "message_id": status_msg_id,
                                "parse_mode": "Markdown",
                                "text": (
                                    f"🚀 *Inapakia kwenye {label} ({pct}%)...*\n"
                                    f"🎮 *{title}* ({fmt_size(done_u)} / {fmt_size(tot_u)} · {spd})"
                                ),
                            })

                    if storage == "r2":
                        upload_to_r2(upload_path, key_name, job_id=job_id, on_progress=lambda d, t: up_progress_cb(d, t, "Cloudflare R2"))
                        r2_key = key_name
                    else:
                        try:
                            asset_id = upload_to_github(upload_path, key_name, job_id=job_id, on_progress=lambda d, t: up_progress_cb(d, t, "GitHub Release"))
                        except JobCancelled:
                            raise
                        except Exception as gh_exc:
                            # Auto-failover straight to Cloudflare R2 if GitHub Release fails or stalls!
                            print(f"GitHub upload failed ({gh_exc}); auto-switching to Cloudflare R2!", flush=True)
                            storage = "r2"
                            storage_label = "☁️ Cloudflare R2 (auto-fallback)"
                            up_start = time.time()
                            last_up_edit[0] = 0.0
                            if status_msg_id:
                                tg_http("editMessageText", {
                                    "chat_id": chat_id,
                                    "message_id": status_msg_id,
                                    "parse_mode": "Markdown",
                                    "text": f"↪️ *GitHub Release imechelewa/kufeli — inajiswitch kwenda Cloudflare R2...*\n🎮 *{title}*",
                                })
                            upload_to_r2(upload_path, key_name, job_id=job_id, on_progress=lambda d, t: up_progress_cb(d, t, "Cloudflare R2"))
                            r2_key = key_name

                    cf_bot_state({
                        "action": "complete_job",
                        "jobId": job_id,
                        "userId": user_id,
                        "status": "done",
                        "game": {
                            "id": game_id,
                            "title": title,
                            "system": system,
                            "format": ext,
                            "size": actual_size,
                            "r2Key": r2_key,
                            "assetId": asset_id,
                            "coverKey": f"covers/{game_id}.png",
                            "sha256": digest,
                            "description": f"Play {title} offline on TweveGames ({system}).",
                            "published": True,
                        },
                    })

                    done_text = (
                        f"✅ *Imepakiwa LIVE!*\n\n"
                        f"🎮 *Jina:* {title}\n"
                        f"🕹 *System:* {system}\n"
                        f"📦 *Ukubwa:* {fmt_size(actual_size)}\n"
                        f"🗄 *Storage:* {storage_label}\n"
                    )
                    if is_archive_name(file_name) and not verdict.keep_archive:
                        done_text += f"📂 *Imetolewa:* `{file_name}` → `.{ext}`\n"
                    done_text += (
                        f"\n🖼 *Je, una picha (cover/poster) ya game hili?*\n"
                        f"Bonyeza *📷 Weka Picha ya Game* (au tuma picha moja kwa moja sasa hivi), au bonyeza *⏭ Ruka Picha*."
                    )
                    if status_msg_id:
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "parse_mode": "Markdown",
                            "text": done_text,
                            "reply_markup": action_buttons(game_id, system),
                        })
                    else:
                        tg_http("sendMessage", {
                            "chat_id": chat_id,
                            "reply_to_message_id": msg_id,
                            "parse_mode": "Markdown",
                            "text": done_text,
                            "reply_markup": action_buttons(game_id, system),
                        })
                    total_processed += 1
                    print(f"DONE job {job_id}: {title} ({ext}/{system}) -> {storage}", flush=True)
                except JobCancelled:
                    print(f"CANCELLED job {job_id}: {title} (stopped by admin)", flush=True)
                    if status_msg_id:
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "parse_mode": "Markdown",
                            "text": f"🛑 *Imesitishwa na Admin*\n🎮 *{title}*",
                        })
                except Rejected as rej:
                    print(f"REJECTED job {job_id}: {rej.reason}", flush=True)
                    cf_bot_state({
                        "action": "complete_job",
                        "jobId": job_id,
                        "status": "failed",
                        "errorMessage": rej.reason[:400],
                    })
                    if status_msg_id:
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "parse_mode": "Markdown",
                            "text": (
                                f"🛑 *Haiwezi kuchezwa kwenye TG*\n"
                                f"🎮 *{title}*\n\n{rej.reason}\n\n_Faili hili HALIJAPAKIWA._"
                            ),
                        })
                except Exception as exc:
                    print(f"FAILED job {job_id}: {exc}", flush=True)
                    cf_bot_state({
                        "action": "complete_job",
                        "jobId": job_id,
                        "status": "failed",
                        "errorMessage": str(exc),
                    })
                    if status_msg_id:
                        tg_http("editMessageText", {
                            "chat_id": chat_id,
                            "message_id": status_msg_id,
                            "text": f"❌ Imeshindikana kupakia {file_name}: {str(exc)[:180]}",
                        })
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
    finally:
        if client_holder[0] is not None:
            await client_holder[0].disconnect()


if __name__ == "__main__":
    asyncio.run(process_all())
