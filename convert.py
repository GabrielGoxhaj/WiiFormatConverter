#!/usr/bin/env python3
"""
Wii Image Converter - RVZ <-> WBFS <-> ISO
Drag and drop a .rvz, .wbfs, or .iso file onto this script.

Flows:
WBFS -> RVZ : WIT (WBFS->temporary ISO) + DolphinTool (ISO->RVZ) + temporary ISO cleanup
RVZ -> WBFS : DolphinTool (RVZ->temporary ISO) + WIT (ISO->WBFS) + temporary ISO cleanup
ISO -> RVZ : direct DolphinTool conversion (original ISO is NOT deleted)
ISO -> WBFS : direct WIT conversion (original ISO is NOT deleted)
"""

import sys
import subprocess
import configparser
import time
import tempfile
import shutil
import ctypes
import re
import msvcrt
from pathlib import Path

# ── ANSI colors ──────────────────────────────────────────────────────────────
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
CYAN = "\033[96m"
RESET = "\033[0m"
BOLD = "\033[1m"

def info(msg): print(f"{CYAN}[INFO]{RESET} {msg}")
def ok(msg): print(f"{GREEN}[OK]{RESET} {msg}")
def warn(msg): print(f"{YELLOW}[WARN]{RESET} {msg}")
def error(msg): print(f"{RED}[ERR]{RESET} {msg}")
def step(n, msg): print(f"\n{BOLD}-- Step {n}: {msg}{RESET}")

# ── Base path ────────────────────────────────────────────────────────────────
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).parent.resolve()
else:
    BASE_DIR = Path(__file__).parent.resolve()

CONFIG_FILE = BASE_DIR / "config.ini"

DEFAULT_CONFIG = """\
[paths]
dolphin_tool = C:\\Dolphin\\DolphinTool.exe
wit_tool = C:\\WiimmsISOTools\\wit.exe

[output]
output_rvz = .\\RVZ
output_wbfs = .\\WBFS

[conversion]
rvz_compression = zstd
rvz_compression_level = 5
"""

# ── Pause ────────────────────────────────────────────────────────────────────
def pause(msg="Press any key to close..."):
    """Wait for a single key press (no Enter needed). Returns immediately if
    there is no interactive console."""
    print(f"\n{msg}", end="", flush=True)
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            msvcrt.getch()
    except Exception:
        pass
    print()

# ── Native Windows dialog ────────────────────────────────────────────────────
def ask_format_dialog(filename: str) -> str:
    """
    Show a native Windows dialog with two buttons: RVZ and WBFS.
    Returns 'rvz' or 'wbfs'. If closed/cancelled, exits the program.
    Uses a MessageBox with Yes/No buttons mapped to RVZ/WBFS.
    """
    MB_YESNO = 0x00000004
    MB_ICONQUESTION = 0x00000020
    IDYES = 6
    IDNO = 7

    msg = (f"ISO file detected:\n{filename}\n\n"
           f"Which format do you want to convert it to?\n\n"
           f" [Yes] -> RVZ\n"
           f" [No] -> WBFS")
    title = "Wii Converter - Choose output format"

    result = ctypes.windll.user32.MessageBoxW(
        0, msg, title, MB_YESNO | MB_ICONQUESTION
    )

    if result == IDYES:
        return "rvz"
    elif result == IDNO:
        return "wbfs"
    else:
        warn("Dialog closed without a selection. Exiting.")
        sys.exit(0)

# ── Config ───────────────────────────────────────────────────────────────────
def load_config():
    if not CONFIG_FILE.exists():
        info(f"config.ini not found - creating the default file in: {CONFIG_FILE}")
        CONFIG_FILE.write_text(DEFAULT_CONFIG, encoding="utf-8")
        warn("Open config.ini and set the paths to DolphinTool.exe and wit.exe!")
        pause("Press any key to exit...")
        sys.exit(1)
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_FILE, encoding="utf-8")
    return cfg

def resolve_tool(cfg, key):
    raw = cfg.get("paths", key, fallback="").strip()
    p = Path(raw)
    if not p.is_absolute():
        p = BASE_DIR / p
    p = p.resolve()
    return (p, True) if p.exists() else (p, False)

def get_output_dir(cfg, fmt: str) -> Path:
    key = "output_rvz" if fmt == "rvz" else "output_wbfs"
    default = f".\\{fmt.upper()}"
    raw = cfg.get("output", key, fallback=default).strip()
    p = Path(raw)
    if not p.is_absolute():
        p = BASE_DIR / p
    p = p.resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p

# ── Utilities ────────────────────────────────────────────────────────────────
def run_cmd(cmd: list, desc: str) -> bool:
    info(f"Command: {' '.join(str(c) for c in cmd)}")
    print()
    t0 = time.time()
    result = subprocess.run(cmd)
    elapsed = time.time() - t0
    if result.returncode != 0:
        error(f"{desc} failed (exit code {result.returncode})")
        return False
    ok(f"{desc} completed in {elapsed:.1f}s")
    return True

def print_sizes(src: Path, dst: Path, show_ratio=False):
    mb_src = src.stat().st_size / 1_048_576
    mb_dst = dst.stat().st_size / 1_048_576
    info(f"Source : {mb_src:,.1f} MB")
    info(f"Output : {mb_dst:,.1f} MB")
    if show_ratio and mb_src > 0:
        info(f"Saved  : {(1 - mb_dst / mb_src) * 100:.1f}%")

# ── Disc header / USB loader layout ─────────────────────────────────────────
def read_disc_header(iso: Path):
    """Read (game_id, title) from the disc header inside an ISO file.
    Game ID = 6 ASCII bytes at 0x00, internal title = 64 bytes at 0x20."""
    with open(iso, "rb") as f:
        hdr = f.read(0x60)
    if len(hdr) < 0x60:
        raise ValueError("file too small to be a Wii/GameCube disc image")
    game_id = hdr[0:6].decode("ascii", errors="replace")
    if not re.fullmatch(r"[A-Za-z0-9]{6}", game_id):
        raise ValueError(f"invalid game ID in disc header: {game_id!r}")
    title = hdr[0x20:0x60].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    return game_id.upper(), title

def sanitize_title(title: str, fallback: str) -> str:
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    return title or fallback

def wbfs_dest_for(iso: Path, cfg) -> Path:
    """Build <output_wbfs>/<TITLE> [<GAMEID>]/<GAMEID>.wbfs from the ISO header."""
    game_id, title = read_disc_header(iso)
    folder = f"{sanitize_title(title, game_id)} [{game_id}]"
    info(f"Disc header: ID={game_id}  Title='{title}'")
    game_dir = get_output_dir(cfg, "wbfs") / folder
    game_dir.mkdir(parents=True, exist_ok=True)
    return game_dir / f"{game_id}.wbfs"

# ── Conversions ──────────────────────────────────────────────────────────────
def convert_wbfs_to_rvz(source: Path, cfg, dolphin: Path, wit: Path):
    out_dir = get_output_dir(cfg, "rvz")
    dest = out_dir / (source.stem + ".rvz")
    comp = cfg.get("conversion", "rvz_compression", fallback="zstd")
    level = cfg.get("conversion", "rvz_compression_level", fallback="5")

    tmp_dir = Path(tempfile.mkdtemp(prefix="wii_conv_"))
    iso_tmp = tmp_dir / (source.stem + ".iso")

    try:
        step(1, "WBFS -> ISO (wit, temporary file)")
        info(f"Source   : {source}")
        info(f"Temp ISO : {iso_tmp}")
        if not run_cmd([
            str(wit), "copy", str(source), str(iso_tmp),
            "--iso", "--overwrite",
        ], "WBFS -> ISO"):
            return False

        step(2, "ISO -> RVZ (DolphinTool)")
        info(f"Temp ISO : {iso_tmp}")
        info(f"Dest     : {dest}")
        if not run_cmd([
            str(dolphin), "convert",
            "--input", str(iso_tmp),
            "--output", str(dest),
            "--format", "rvz",
            "--compression", comp,
            "--compression_level", level,
            "--block_size", "131072",
        ], "ISO -> RVZ"):
            return False

        step(3, "Result")
        ok(f"Created file: {dest}")
        if dest.exists():
            print_sizes(source, dest, show_ratio=True)
        return True

    finally:
        step("*", "Temporary ISO cleanup")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        ok(f"Removed temp folder: {tmp_dir}")

def convert_rvz_to_wbfs(source: Path, cfg, dolphin: Path, wit: Path):
    tmp_dir = Path(tempfile.mkdtemp(prefix="wii_conv_"))
    iso_tmp = tmp_dir / (source.stem + ".iso")

    try:
        step(1, "RVZ -> ISO (DolphinTool, temporary file)")
        info(f"Source   : {source}")
        info(f"Temp ISO : {iso_tmp}")
        if not run_cmd([
            str(dolphin), "convert",
            "--input", str(source),
            "--output", str(iso_tmp),
            "--format", "iso",
        ], "RVZ -> ISO"):
            return False

        step(2, "ISO -> WBFS (wit)")
        try:
            dest = wbfs_dest_for(iso_tmp, cfg)
        except ValueError as e:
            error(f"Cannot read disc header: {e}")
            return False
        info(f"Temp ISO : {iso_tmp}")
        info(f"Dest     : {dest}")
        if not run_cmd([
            str(wit), "copy", str(iso_tmp), str(dest),
            "--wbfs", "--split", "--overwrite",
        ], "ISO -> WBFS"):
            return False

        step(3, "Result")
        ok(f"Created file: {dest}")
        if dest.exists():
            print_sizes(source, dest)
        return True

    finally:
        step("*", "Temporary ISO cleanup")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        ok(f"Removed temp folder: {tmp_dir}")

def convert_iso_to_rvz(source: Path, cfg, dolphin: Path):
    """The original ISO is NOT deleted."""
    out_dir = get_output_dir(cfg, "rvz")
    dest = out_dir / (source.stem + ".rvz")
    comp = cfg.get("conversion", "rvz_compression", fallback="zstd")
    level = cfg.get("conversion", "rvz_compression_level", fallback="5")

    step(1, "ISO -> RVZ (DolphinTool)")
    info(f"Source : {source}")
    info(f"Dest   : {dest}")
    if not run_cmd([
        str(dolphin), "convert",
        "--input", str(source),
        "--output", str(dest),
        "--format", "rvz",
        "--compression", comp,
        "--compression_level", level,
        "--block_size", "131072",
    ], "ISO -> RVZ"):
        return False

    step(2, "Result")
    ok(f"Created file: {dest}")
    ok(f"Original ISO preserved: {source}")
    if dest.exists():
        print_sizes(source, dest, show_ratio=True)
    return True

def convert_iso_to_wbfs(source: Path, cfg, wit: Path):
    """The original ISO is NOT deleted."""
    try:
        dest = wbfs_dest_for(source, cfg)
    except ValueError as e:
        error(f"Cannot read disc header: {e}")
        return False

    step(1, "ISO -> WBFS (wit)")
    info(f"Source : {source}")
    info(f"Dest   : {dest}")
    if not run_cmd([
        str(wit), "copy", str(source), str(dest),
        "--wbfs", "--split", "--overwrite",
    ], "ISO -> WBFS"):
        return False

    step(2, "Result")
    ok(f"Created file: {dest}")
    ok(f"Original ISO preserved: {source}")
    if dest.exists():
        print_sizes(source, dest)
    return True

# ── Main ─────────────────────────────────────────────────────────────────────
def process_file(source: Path, cfg, dolphin: Path, wit: Path, iso_choice: list) -> bool:
    step(0, "Checking source file")
    if not source.exists():
        error(f"File not found: {source}")
        return False

    ext = source.suffix.lower()
    if ext not in (".rvz", ".wbfs", ".iso"):
        error(f"Unsupported format: '{ext}' (supported: .rvz .wbfs .iso)")
        return False

    ok(f"File : {source.name} ({source.stat().st_size / 1_048_576:,.1f} MB)")

    if ext == ".wbfs":
        return convert_wbfs_to_rvz(source, cfg, dolphin, wit)
    if ext == ".rvz":
        return convert_rvz_to_wbfs(source, cfg, dolphin, wit)

    # ISO: ask once per batch, reuse the answer for every ISO
    if not iso_choice:
        iso_choice.append(ask_format_dialog(source.name))
        info(f"Selected format for all ISOs: {iso_choice[0].upper()}")
    if iso_choice[0] == "rvz":
        return convert_iso_to_rvz(source, cfg, dolphin)
    return convert_iso_to_wbfs(source, cfg, wit)

def require_tool(cfg, key, label):
    path, found = resolve_tool(cfg, key)
    if not found:
        error(f"{label} not found: {path}")
        error(f"Edit '{key}' in config.ini.")
        pause("Press any key to exit...")
        sys.exit(1)
    ok(f"{label} : {path}")
    return path

def main():
    print(f"\n{BOLD}{CYAN}=========================================={RESET}")
    print(f"{BOLD}{CYAN} Wii Converter | RVZ <-> WBFS <-> ISO{RESET}")
    print(f"{BOLD}{CYAN}=========================================={RESET}\n")

    if len(sys.argv) < 2:
        warn("No file specified.")
        warn("Drag and drop one or more .rvz, .wbfs, or .iso files onto the script or the .exe.")
        pause("Press any key to exit...")
        sys.exit(1)

    sources = [Path(a).resolve() for a in sys.argv[1:]]
    ok(f"Base : {BASE_DIR}")
    ok(f"Files queued : {len(sources)}")

    cfg = load_config()
    dolphin = require_tool(cfg, "dolphin_tool", "DolphinTool")
    wit = require_tool(cfg, "wit_tool", "WIT")

    iso_choice = []
    results = []
    for n, source in enumerate(sources, 1):
        print(f"\n{BOLD}{CYAN}######## File {n} of {len(sources)}: {source.name}{RESET}")
        try:
            success = process_file(source, cfg, dolphin, wit, iso_choice)
        except Exception as e:  # keep the batch going
            error(f"Unexpected error: {e}")
            success = False
        results.append((source, success))

    print(f"\n{BOLD}{CYAN}======== Summary ========{RESET}")
    for source, success in results:
        print(f"  {GREEN + 'OK  ' if success else RED + 'FAIL'}{RESET}  {source.name}")
    failed = sum(1 for _, s in results if not s)
    print()
    if failed:
        print(f"{BOLD}{RED}XX {failed} of {len(results)} conversion(s) failed. Check the messages above.{RESET}")
    else:
        print(f"{BOLD}{GREEN}OK All {len(results)} conversion(s) completed successfully!{RESET}")

    pause()
    sys.exit(1 if failed else 0)

if __name__ == "__main__":
    main()
