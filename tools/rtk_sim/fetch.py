"""Download the public GNSS data used by the RTK correction simulation.

Sources need no login:

- 1 Hz Hatanaka-compressed RINEX 3 observations in 15-minute files from the
  BKG GNSS data centre (IGS and EUREF high-rate archives).
- Merged broadcast navigation for the day from the same data centre.
- The IGS antenna model file (ANTEX) from the IGS central bureau.

TLS certificates are always verified. Hatanaka files are expanded with the
CRX2RNX tool, whose path is given on the command line. Each window's
15-minute files are merged into one RINEX file per station.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BKG = "https://igs.bkg.bund.de/root_ftp"
ANTEX_URL = "https://files.igs.org/pub/station/general/igs20.atx"


@dataclass(frozen=True)
class Window:
    """Two co-observing stations over whole hours of one day."""

    name: str
    base: str  # long station name with data-source letter, e.g. MAR600SWE_S
    rover: str
    archive: str  # IGS or EUREF
    year: int
    doy: int
    first_hour: int
    hours: int


WINDOWS = {
    w.name: w
    for w in (
        Window("mar-a", "MAR600SWE_S", "MAR700SWE_S", "IGS", 2026, 335, 10, 2),
        Window("mar-b", "MAR600SWE_S", "MAR700SWE_S", "IGS", 2026, 342, 19, 2),
        Window("met-a", "METG00FIN_R", "MET300FIN_R", "IGS", 2026, 335, 10, 2),
        Window("met-b", "METG00FIN_R", "MET300FIN_R", "IGS", 2026, 342, 19, 2),
    )
}


def chunk_names(window: Window, station: str) -> list[tuple[str, str]]:
    """Return (url, filename) of every 15-minute file of ``station``."""
    out = []
    for hour in range(window.first_hour, window.first_hour + window.hours):
        letter = chr(ord("a") + hour)
        for minute in (0, 15, 30, 45):
            name = (
                f"{station}_{window.year}{window.doy:03d}{hour:02d}{minute:02d}"
                "_15M_01S_MO.crx.gz"
            )
            url = (
                f"{BKG}/{window.archive}/highrate/{window.year}/"
                f"{window.doy:03d}/{letter}/{name}"
            )
            out.append((url, name))
    return out


def nav_name(window: Window) -> tuple[str, str]:
    name = f"BRDC00WRD_S_{window.year}{window.doy:03d}0000_01D_MN.rnx.gz"
    url = f"{BKG}/IGS/BRDC/{window.year}/{window.doy:03d}/{name}"
    return url, name


def download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    tmp = dest.with_suffix(dest.suffix + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "rtk-sim-fetch"})
    with (
        urllib.request.urlopen(request, timeout=120) as response,
        tmp.open("wb") as out,
    ):
        shutil.copyfileobj(response, out)
    tmp.replace(dest)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def expand_crx(src: Path, crx2rnx: str) -> bytes:
    """Return the plain RINEX text of a gzip-compressed Hatanaka file."""
    with gzip.open(src, "rb") as handle:
        compact = handle.read()
    result = subprocess.run(
        [crx2rnx, "-"], input=compact, capture_output=True, check=True, timeout=300
    )
    return result.stdout


def merge_chunks(texts: list[bytes]) -> bytes:
    """Concatenate RINEX observation files, keeping only the first header."""
    out = bytearray()
    for index, text in enumerate(texts):
        marker = b"END OF HEADER"
        pos = text.find(marker)
        if pos < 0:
            raise ValueError("RINEX file without END OF HEADER")
        body_start = text.find(b"\n", pos) + 1
        if index == 0:
            out += text[:body_start]
        out += text[body_start:]
    return bytes(out)


def fetch_window(window: Window, data_dir: Path, crx2rnx: str) -> dict:
    raw = data_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    out_dir = data_dir / window.name
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"window": window.name, "files": {}}
    for role, station in (("base", window.base), ("rover", window.rover)):
        texts = []
        for url, name in chunk_names(window, station):
            dest = raw / name
            download(url, dest)
            manifest["files"][name] = sha256(dest)
            texts.append(expand_crx(dest, crx2rnx))
        (out_dir / f"{role}.obs").write_bytes(merge_chunks(texts))
    url, name = nav_name(window)
    dest = raw / name
    download(url, dest)
    manifest["files"][name] = sha256(dest)
    with gzip.open(dest, "rb") as handle:
        (out_dir / "brdc.nav").write_bytes(handle.read())
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--crx2rnx", required=True, help="path to the CRX2RNX tool")
    parser.add_argument(
        "--window", action="append", choices=sorted(WINDOWS), help="default: all"
    )
    args = parser.parse_args(argv)
    args.data_dir.mkdir(parents=True, exist_ok=True)
    manifests = []
    for name in args.window or sorted(WINDOWS):
        print(f"fetching {name}", file=sys.stderr)
        manifests.append(fetch_window(WINDOWS[name], args.data_dir, args.crx2rnx))
    antex = args.data_dir / "igs20.atx"
    download(ANTEX_URL, antex)
    manifests.append({"files": {"igs20.atx": sha256(antex)}})
    (args.data_dir / "manifest.json").write_text(json.dumps(manifests, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
