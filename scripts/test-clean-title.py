#!/usr/bin/env python3
"""Regression battery for clean_title() + classify() against real release names."""
import importlib.util, sys

spec = importlib.util.spec_from_file_location(
    "p2m", "/home/djmcnay/Documents/GitHub/pirate-dock/scripts/promote-to-media.py")
p2m = importlib.util.module_from_spec(spec)
sys.modules["p2m"] = p2m
spec.loader.exec_module(p2m)

CASES = [
    # (input stem, expected clean title)
    # Dangling-paren from the quality-tail strip is dropped, then the newly
    # exposed trailing "(year)" is re-stripped (the folder builder re-appends
    # " (<year>)" itself). Real bug: "The Odyssey (2026) (1080p ... Celdra)"
    # promoted as folder "The Odyssey (2026) ( (2026)".
    ("The Odyssey (2026) (1080p AMZN WEB-DL x265 Celdra)", "The Odyssey"),
    ("The Odyssey 2026 1080p AMZN WEB-DL DDP5 1 H 264-Kitsune", "The Odyssey"),
    ("The Odyssey (2026) (1080p AMZN WEB-DL x265 10bit EAC3 5.1 Celdra)", "The Odyssey"),
    ("Pressure.2026.1080p.WEBRip.x265.10bit.AAC5.1-[YTS.GG - YTS.BZ]", "Pressure"),
    ("The.Tigger.Movie.2000.1080p.BluRay.DDP.5.1.x265-edge2020", "The Tigger Movie"),
    ("Casino Royale (2006) 1080p BluRay x264-SPARKS", "Casino Royale"),
    ("Blade Runner 2049 (2017) 2160p WEB-DL HEVC DTS", "Blade Runner 2049"),
    ("1984 (1956) 720p BluRay x264", "1984"),          # film literally named "1984"
    ("Apollo 13 (1995) 1080p BluRay", "Apollo 13"),
    ("Grand Adventure [YTS.LT] 720p WEBRip", "Grand Adventure"),
    ("www.UIndex.org    -    Nova 2026 1080p AMZN WEB-DL DDP5 1 H 264", "Nova"),
    ("Movie (2023) (1080p", "Movie"),                   # truncated release name
    ("Title", "Title"),                                 # plain, no year
    ("Film Name (2024)", "Film Name"),                  # explicit year only
]

fails = 0
for stem, want in CASES:
    got = p2m.clean_title(stem)
    ok = got == want
    print(("PASS" if ok else "FAIL"), f"| {stem!r}")
    if not ok:
        fails += 1
        print(f"      want {want!r}  got {got!r}")

# classification of the real Odyssey wrapper dir name should still hit movies
sec, title, year = p2m.classify.__wrapped__ if hasattr(p2m.classify, '__wrapped__') else (None, None, None)
from pathlib import Path
import tempfile, os
with tempfile.TemporaryDirectory() as td:
    d = Path(td) / "The Odyssey (2026) (1080p AMZN WEB-DL x265 Celdra)"
    d.mkdir()
    f = d / "The Odyssey (2026) (1080p AMZN WEB-DL x265 Celdra).mkv"
    f.write_bytes(b"\x1aE\xdf\xa3dummy")
    sec, title, year = p2m.classify(d)
    print("classify:", sec, repr(title), year)
    if sec != "movies" or title != "The Odyssey" or year != "2026":
        fails += 1
        print("      classify MISMATCH")

print("FAILED:", fails)
sys.exit(1 if fails else 0)