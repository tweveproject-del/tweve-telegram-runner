"""Inspect game files / archives and decide what Tweve Games can play.

Used by the Telegram queue worker: reject unplayable uploads, and when an
archive holds one playable game, extract that file so the store gets the
inner ROM/disc — not the wrapper archive.
"""
from __future__ import annotations

import gzip
import lzma
import re
import shutil
import struct
import subprocess
import zipfile
from dataclasses import dataclass
from pathlib import Path

ARCHIVE_EXTS = frozenset({"zip", "7z", "rar", "ray", "gz", "tgz", "bz2", "xz", "tar"})
DISC_EXTS = frozenset({"iso", "cso", "pbp", "chd", "zso", "isz", "cue", "m3u", "bin", "img", "mdf", "nrg", "elf", "irx"})
ROM_EXTS = frozenset({
    "nes", "smc", "sfc", "gba", "gbc", "gb", "n64", "z64", "v64", "nds",
    "sms", "gg", "gen", "smd", "md", "a26", "a78", "lnx", "pce", "ngp", "ngc",
    "ws", "wsc", "3ds", "dosz",
})
ANDROID_EXTS = frozenset({"apk", "xapk", "apks"})
PLAYABLE_EXTS = DISC_EXTS | ROM_EXTS | ANDROID_EXTS
PSP_BUNDLE_BOOTS = frozenset({"eboot.pbp", "eboot.old", "eboot.bin", "boot.bin"})
NON_ROM_EXTS = frozenset({
    "txt", "nfo", "md", "jpg", "jpeg", "png", "gif", "bmp", "webp", "url", "lnk",
    "exe", "bat", "sh", "html", "htm", "pdf", "xml", "json", "sfv", "md5", "ds_store",
})
MULTI_DISC_EXTS = frozenset({"iso", "cso", "chd", "zso", "isz", "pbp", "img"})
ISO_SECTOR = 2048


@dataclass
class PlayabilityResult:
    ok: bool
    reason: str = ""
    upload_path: Path | None = None
    format: str = ""
    system: str = ""
    title_hint: str = ""
    keep_archive: bool = False


class Rejected(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def ext_of(name: str) -> str:
    return (name.rsplit(".", 1)[-1] if "." in name else "").lower()


def basename(name: str) -> str:
    return name.replace("\\", "/").split("/")[-1]


def is_archive_name(name: str) -> bool:
    return ext_of(name) in ARCHIVE_EXTS


def detect_archive_magic(header: bytes) -> str | None:
    if len(header) >= 6 and header[:6] == b"Rar!\x1a\x07":
        return "rar"
    if len(header) >= 6 and header[:6] == b"7z\xbc\xaf'\x1c":
        return "7z"
    if len(header) >= 4 and header[0:2] == b"PK" and header[2] in (0x03, 0x05, 0x07):
        return "zip"
    if len(header) >= 2 and header[0:2] == b"\x1f\x8b":
        return "gz"
    if len(header) >= 6 and header[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if len(header) >= 3 and header[:3] == b"BZh":
        return "bz2"
    if len(header) >= 262 and header[257:262] == b"ustar":
        return "tar"
    return None


def detect_disc_magic(header: bytes) -> str | None:
    if len(header) >= 4 and header[:4] == b"CISO":
        return "cso"
    if len(header) >= 8 and header[:8] == b"MComprHD":
        return "chd"
    if len(header) >= 4 and header[:4] == b"\x00PBP":
        return "pbp"
    if len(header) >= 4 and header[:4] == b"ZISO":
        return "zso"
    return None


def read_at(fh, offset: int, size: int) -> bytes:
    fh.seek(offset)
    return fh.read(size)


def inspect_iso_system(path: Path) -> str | None:
    try:
        with path.open("rb") as fh:
            first = read_at(fh, 0, 64)
            if len(first) >= 0x20:
                if first[0x1C:0x20] == bytes([0xC2, 0x33, 0x9F, 0x3D]):
                    raise Rejected("GameCube/Wii hazichezeki kwenye TG.")
                if first[0x18:0x1C] == bytes([0x5D, 0x1C, 0x9E, 0xA3]):
                    raise Rejected("GameCube/Wii hazichezeki kwenye TG.")
            pvd = read_at(fh, 16 * ISO_SECTOR, ISO_SECTOR)
            if len(pvd) < 170 or pvd[0] != 1 or pvd[1:6] != b"CD001":
                # Still might be a raw ISO without readable PVD — allow as PS2/PSP by size later
                return None
            root_lba = struct.unpack_from("<I", pvd, 158)[0]
            root_size = min(struct.unpack_from("<I", pvd, 166)[0], 2 * 1024 * 1024)
            if not root_lba or not root_size:
                return None
            directory = read_at(fh, root_lba * ISO_SECTOR, root_size)
            index = 0
            system_cnf: tuple[int, int] | None = None
            while index < len(directory):
                length = directory[index]
                if length == 0:
                    index = ((index // ISO_SECTOR) + 1) * ISO_SECTOR
                    continue
                if index + length > len(directory) or length < 34:
                    break
                id_len = directory[index + 32]
                if 33 + id_len <= length:
                    name = directory[index + 33:index + 33 + id_len].decode("ascii", "ignore").split(";")[0].upper()
                    lba = struct.unpack_from("<I", directory, index + 2)[0]
                    size = min(struct.unpack_from("<I", directory, index + 10)[0], 16 * 1024)
                    if name in ("PSP_GAME", "UMD_DATA.BIN"):
                        return "PSP"
                    if name == "PS3_GAME":
                        raise Rejected("PS3/PS4/PS5 hazichezeki kwenye TG.")
                    if name == "SYSTEM.CNF":
                        system_cnf = (lba * ISO_SECTOR, size)
                index += length
            if system_cnf:
                cfg = read_at(fh, system_cnf[0], system_cnf[1]).decode("ascii", "ignore")
                if re.search(r"(?im)^\s*BOOT2\s*=", cfg):
                    return "PS2"
                if re.search(r"(?im)^\s*BOOT\s*=", cfg):
                    return "PS1"
    except Rejected:
        raise
    except Exception:
        return None
    return None


def system_from_name(name: str, size: int = 0) -> str:
    lower = name.lower()
    ext = ext_of(name)
    if ext in ANDROID_EXTS:
        return "APK"
    if ext == "nes":
        return "NES"
    if ext in ("sfc", "smc"):
        return "SNES"
    if ext == "gba":
        return "Game Boy Advance"
    if ext == "gbc":
        return "Game Boy Color"
    if ext == "gb":
        return "Game Boy"
    if ext == "nds":
        return "Nintendo DS"
    if ext in ("n64", "z64", "v64"):
        return "Nintendo 64"
    if ext in ("md", "gen", "smd"):
        return "Genesis"
    if ext == "sms":
        return "Master System"
    if ext == "gg":
        return "Game Gear"
    if ext == "pbp" or ext == "cso":
        return "PSP"
    if re.search(r"\bps2\b|playstation\s*2|aethersx|pcsx2", lower):
        return "PS2"
    if re.search(r"\bpsp\b|ppsspp", lower):
        return "PSP"
    if re.search(r"\bps1\b|\bpsx\b", lower):
        return "PS1"
    if ext in ("bin", "cue", "img"):
        return "PS1"
    if ext == "chd":
        return "PS2" if size > 1_850_000_000 else "PS1"
    if ext in ("iso", "zso", "isz"):
        return "PS2" if size > 1_850_000_000 else "PSP"
    return "PSP"


def detect_direct_playable(path: Path, file_name: str) -> PlayabilityResult:
    """Validate a non-archive (or already-extracted) game file."""
    ext = ext_of(file_name)
    header = b""
    try:
        with path.open("rb") as fh:
            header = fh.read(512)
    except Exception as exc:
        raise Rejected(f"Imeshindikana kusoma faili: {exc}") from exc

    magic_arch = detect_archive_magic(header)
    if magic_arch and ext not in ANDROID_EXTS:
        # Misnamed archive — treat as archive (never treat APK/XAPK/APKS zip-container as archive!)
        return prepare_from_archive(path, file_name, forced_format=magic_arch)

    if ext in ANDROID_EXTS:
        if path.stat().st_size < 10_000:
            raise Rejected("Faili `.apk` ni ndogo sana au imeharibika.")
        return PlayabilityResult(
            ok=True,
            upload_path=path,
            format=ext,
            system="APK",
            title_hint=Path(file_name).stem,
            keep_archive=True,
        )

    disc_magic = detect_disc_magic(header)
    if disc_magic:
        ext = disc_magic

    if ext not in PLAYABLE_EXTS and ext not in ARCHIVE_EXTS:
        raise Rejected(
            f"Format `.{ext or '?'}` haiwezi kuchezwa kwenye TG "
            f"(tunahitaji .iso/.cso/.chd/.pbp/.zip yenye game ndani, au ROM)."
        )

    if ext == "cue" or ext == "m3u":
        raise Rejected(
            "Faili `.cue`/`.m3u` peke yake haitoshi. Tuma disc moja "
            "(.iso / .chd / .cso / .pbp) au archive yenye disc kamili."
        )

    system = system_from_name(file_name, path.stat().st_size)
    if ext == "iso":
        detected = inspect_iso_system(path)
        if detected is None and not re.search(r"\b(ps1|ps2|psp|psx)\b", file_name, re.I):
            # Allow ISO if size suggests console disc even without SYSTEM.CNF
            if path.stat().st_size < 1_000_000:
                raise Rejected("Faili `.iso` ni ndogo sana au si disc image ya mchezo.")
            system = system_from_name(file_name, path.stat().st_size)
        elif detected:
            system = detected
        elif detected is None:
            # inspect returned None without Rejected — try size heuristic
            system = system_from_name(file_name, path.stat().st_size)

    if system in ("PS3 / PS4 / PS5", "PS3", "PS4", "PS5"):
        raise Rejected("PS3/PS4/PS5 hazichezeki kwenye TG.")

    return PlayabilityResult(
        ok=True,
        upload_path=path,
        format=ext or "iso",
        system=system,
        title_hint=Path(file_name).stem,
    )


def _list_zip_entries(path: Path) -> list[tuple[str, int, int]]:
    """Return (name, uncompressed, compressed) for non-dir entries."""
    out: list[tuple[str, int, int]] = []
    with zipfile.ZipFile(path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise Rejected("Archive imefungwa kwa password — bot haiwezi kuifungua.")
            name = info.filename.replace("\\", "/")
            out.append((name, info.file_size, info.compress_size))
    return out


def _list_7z_entries(path: Path) -> list[tuple[str, int, int]]:
    """Use p7zip `7z l -slt` to list entries quickly (<= 20s). compressed size unknown -> 0."""
    try:
        res = subprocess.run(
            ["7z", "l", "-slt", str(path)],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Rejected("Ukaguzi wa archive umezidi sekunde 20 — jaribu kutuma kama .zip au .iso/.cso.") from exc
    except FileNotFoundError as exc:
        raise Rejected("Server haiwezi kufungua .7z/.rar (7z haipo). Jaribu tena baadaye.") from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout or b"").decode("utf-8", "ignore")[:200]
        if "password" in err.lower() or "encrypted" in err.lower():
            raise Rejected("Archive imefungwa kwa password — bot haiwezi kuifungua.")
        raise Rejected(f"Archive imevunjika au haiwezi kufunguliwa: {err or '7z error'}")
    text = res.stdout.decode("utf-8", "ignore") if isinstance(res.stdout, bytes) else res.stdout
    entries: list[tuple[str, int, int]] = []
    cur_path = ""
    cur_size = 0
    cur_folder = False

    def flush() -> None:
        nonlocal cur_path, cur_size, cur_folder
        if cur_path and not cur_folder and basename(cur_path) != path.name:
            entries.append((cur_path.replace("\\", "/"), cur_size, 0))
        cur_path = ""
        cur_size = 0
        cur_folder = False

    for line in text.splitlines():
        if line.startswith("Path = "):
            flush()
            cur_path = line[7:].strip()
        elif line.startswith("Size = "):
            try:
                cur_size = int(line[7:].strip() or "0")
            except ValueError:
                cur_size = 0
        elif line.startswith("Folder = "):
            cur_folder = line[9:].strip() == "+"
        elif not line.strip():
            flush()
    flush()
    return entries


def _extract_zip_member(archive: Path, member: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "r") as zf:
        # Prefer exact match; fall back to basename match
        names = zf.namelist()
        target = member if member in names else next(
            (n for n in names if basename(n.replace("\\", "/")) == basename(member)),
            None,
        )
        if not target:
            raise Rejected(f"Entry `{basename(member)}` haipatikani ndani ya archive.")
        with zf.open(target) as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)


def _extract_7z_member(archive: Path, member: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    out_dir = dest.parent
    try:
        res = subprocess.run(
            ["7z", "e", "-y", f"-o{out_dir}", str(archive), member],
            capture_output=True,
            timeout=600,
            check=False,
        )
    except FileNotFoundError as exc:
        raise Rejected("Server haiwezi kutoa faili kutoka .7z/.rar (7z haipo).") from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout or b"").decode("utf-8", "ignore")[:200]
        if "password" in err.lower() or "encrypted" in err.lower():
            raise Rejected("Archive imefungwa kwa password — bot haiwezi kuifungua.")
        raise Rejected(f"Imeshindikana kutoa faili kutoka archive: {err or '7z error'}")
    extracted = out_dir / basename(member)
    if not extracted.is_file():
        # 7z may flatten differently
        candidates = list(out_dir.rglob(basename(member)))
        if not candidates:
            raise Rejected(f"Entry `{basename(member)}` haikutolewa.")
        extracted = candidates[0]
    if extracted.resolve() != dest.resolve():
        if dest.exists():
            dest.unlink()
        extracted.replace(dest)


def _decompress_stream(path: Path, kind: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if kind == "gz":
        with gzip.open(path, "rb") as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
    elif kind == "xz":
        with lzma.open(path, "rb") as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
    elif kind == "bz2":
        import bz2
        with bz2.open(path, "rb") as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
    else:
        raise Rejected(f"Stream archive `.{kind}` haitumiki.")


def _pick_playable_entries(entries: list[tuple[str, int, int]], archive_size: int) -> list[tuple[str, int]]:
    """Filter to playable candidates; raise if multi-disc or cue-only."""
    playable: list[tuple[str, int]] = []
    for name, usize, _csize in entries:
        base = basename(name)
        if base.startswith(".") or base.lower() == "thumbs.db":
            continue
        e = ext_of(base)
        if e in NON_ROM_EXTS:
            continue
        if e in PLAYABLE_EXTS:
            playable.append((name, usize))

    if not playable:
        # Single large ratio entry (arcade or unknown) — handled by caller
        return []

    discs = [(n, s) for n, s in playable if ext_of(n) in MULTI_DISC_EXTS]
    if len(discs) > 1:
        names = ", ".join(basename(n) for n, _ in discs[:5])
        more = f" (+{len(discs) - 5})" if len(discs) > 5 else ""
        raise Rejected(
            f"Archive ina disc zaidi ya moja ({names}{more}). "
            "Tuma kila disc peke yake."
        )

    cues = [(n, s) for n, s in playable if ext_of(n) in ("cue", "m3u")]
    bins = [(n, s) for n, s in playable if ext_of(n) in ("bin", "img")]
    if cues and not bins and not discs:
        raise Rejected(
            "Archive ina `.cue` bila faili za `.bin`/disc. "
            "Tuma disc moja (.iso / .chd / .cso / .pbp)."
        )
    if cues and bins and not discs:
        # Multi-file cue/bin set — catalog is single-file; reject
        raise Rejected(
            "Seti ya `.cue`+`.bin` haiwezi kupakiwa kama faili moja. "
            "Tuma disc moja (.iso / .chd / .cso / .pbp)."
        )
    if len(bins) > 1 and not discs:
        names = ", ".join(basename(n) for n, _ in bins[:5])
        raise Rejected(
            f"Archive ina disc zaidi ya moja ({names}). Tuma kila disc peke yake."
        )

    return playable


def prepare_from_archive(
    path: Path,
    file_name: str,
    forced_format: str | None = None,
    work_dir: Path | None = None,
) -> PlayabilityResult:
    header = b""
    with path.open("rb") as fh:
        header = fh.read(512)
    kind = forced_format or detect_archive_magic(header) or ext_of(file_name)
    if kind == "ray":
        kind = "rar"
    if kind == "tgz":
        kind = "gz"

    analyze_only = work_dir is None
    if not analyze_only:
        out_root = work_dir
        out_root.mkdir(parents=True, exist_ok=True)
    else:
        out_root = path.parent

    if kind in ("gz", "xz", "bz2"):
        if analyze_only:
            inner_guess = Path(file_name).stem
            sys_guess = system_from_name(inner_guess or file_name, path.stat().st_size)
            return PlayabilityResult(
                ok=True,
                upload_path=path,
                format=kind,
                system=sys_guess,
                title_hint=Path(inner_guess or file_name).stem,
                keep_archive=True,
            )
        # Single-stream: decompress then re-inspect
        inner_guess = Path(file_name).stem
        if ext_of(inner_guess) not in PLAYABLE_EXTS:
            # often name.iso.gz -> stem is name.iso
            pass
        dest = out_root / (basename(inner_guess) if ext_of(inner_guess) in PLAYABLE_EXTS else f"extracted.bin")
        try:
            _decompress_stream(path, kind, dest)
        except Rejected:
            raise
        except Exception as exc:
            raise Rejected(f"Imeshindikana kufungua archive: {exc}") from exc
        # If still an archive (tar.gz), recurse once
        with dest.open("rb") as fh:
            h2 = fh.read(512)
        if detect_archive_magic(h2) == "tar" or ext_of(dest.name) == "tar" or ext_of(file_name) == "tgz":
            raise Rejected("`.tar` archives hazitumiki. Tuma disc/ROM moja au zip/7z yenye game moja.")
        inner_name = dest.name if ext_of(dest.name) in PLAYABLE_EXTS else (
            f"{Path(file_name).stem}.{detect_disc_magic(h2) or 'iso'}"
        )
        if dest.name != inner_name:
            renamed = out_root / basename(inner_name)
            if renamed.exists():
                renamed.unlink()
            dest.replace(renamed)
            dest = renamed
        return detect_direct_playable(dest, dest.name)

    if kind == "tar":
        raise Rejected("`.tar` archives hazitumiki. Tuma disc/ROM moja au zip/7z yenye game moja.")

    if kind == "zip":
        try:
            entries = _list_zip_entries(path)
        except zipfile.BadZipFile as exc:
            raise Rejected("Zip imevunjika au si zip halali.") from exc
        except Exception as exc:
            raise Rejected(f"Imeshindikana kusoma zip: {exc}") from exc
    elif kind in ("7z", "rar"):
        entries = _list_7z_entries(path)
    else:
        raise Rejected(f"Archive `.{kind}` haitumiki kwenye bot.")

    if not entries:
        raise Rejected("Archive haina faili ndani — bot inakataa.")

    archive_size = path.stat().st_size

    # Recognize unpacked PSP folder bundles (e.g., PES NBC 2027, PES 2025 NBC):
    # PSP/GAME/<Title>/PSP_GAME/SYSDIR/(EBOOT.PBP|EBOOT.OLD|EBOOT.BIN|BOOT.BIN)
    has_psp_bundle = any(
        "PSP_GAME/SYSDIR/" in name.upper() and basename(name).lower() in PSP_BUNDLE_BOOTS
        for name, _u, _c in entries
    )
    if has_psp_bundle:
        return PlayabilityResult(
            ok=True,
            upload_path=path,
            format=kind,
            system="PSP",
            title_hint=Path(file_name).stem,
            keep_archive=True,
        )

    playable = _pick_playable_entries(entries, archive_size)

    if not playable:
        # Arcade ROM set: zip of small chips, no console ROMs
        if kind == "zip":
            ratio_hit = any(
                csize > 0 and archive_size > 0 and (csize / archive_size) > 0.90
                for _n, _u, csize in entries
            )
            only_small = all(usize < 64 * 1024 * 1024 for _n, usize, _c in entries)
            has_console = any(ext_of(n) in (DISC_EXTS | ROM_EXTS) for n, _u, _c in entries)
            if not has_console and (ratio_hit or only_small):
                return PlayabilityResult(
                    ok=True,
                    upload_path=path,
                    format="zip",
                    system="Arcade",
                    title_hint=Path(file_name).stem,
                    keep_archive=True,
                )
        raise Rejected(
            "Ndani ya archive hakuna faili inayochezeka kwenye TG "
            "(.iso/.cso/.chd/.pbp, PSP_GAME bundle, APK, au ROM)."
        )

    # Prefer largest disc image; else largest playable
    discs = [(n, s) for n, s in playable if ext_of(n) in MULTI_DISC_EXTS]
    chosen_name, chosen_size = max(discs or playable, key=lambda t: t[1])
    chosen_ext = ext_of(chosen_name)

    if analyze_only:
        sys_guess = system_from_name(f"{file_name} {chosen_name}", chosen_size or archive_size)
        return PlayabilityResult(
            ok=True,
            upload_path=path,
            format=kind,
            system=sys_guess,
            title_hint=Path(file_name).stem,
            keep_archive=True,
        )

    dest = out_root / basename(chosen_name)

    if kind == "zip":
        _extract_zip_member(path, chosen_name, dest)
    else:
        _extract_7z_member(path, chosen_name, dest)

    if not dest.is_file() or dest.stat().st_size == 0:
        raise Rejected("Extract imeshindikana — faili tupu.")

    result = detect_direct_playable(dest, dest.name)
    if chosen_ext and result.format != chosen_ext and chosen_ext in PLAYABLE_EXTS:
        result.format = chosen_ext
    return result


def prepare_upload(path: Path, file_name: str, work_dir: Path | None = None) -> PlayabilityResult:
    """Main entry: return the file that should be uploaded, or raise Rejected."""
    try:
        with path.open("rb") as fh:
            header = fh.read(512)
    except Exception as exc:
        raise Rejected(f"Imeshindikana kusoma faili: {exc}") from exc

    ext = ext_of(file_name)
    if ext in ANDROID_EXTS:
        return detect_direct_playable(path, file_name)
    magic = detect_archive_magic(header)
    if magic or is_archive_name(file_name):
        return prepare_from_archive(path, file_name, forced_format=magic, work_dir=work_dir)
    return detect_direct_playable(path, file_name)
