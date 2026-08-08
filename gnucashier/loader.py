"""Resolve import arguments (``.zip`` or a spreadsheet) to a list of report paths."""
from __future__ import annotations

import os
import re
import zipfile

# Alfa switched from legacy BIFF `.xls` to `.xlsx` mid-2026; calamine reads both.
REPORT_SUFFIXES = (".xls", ".xlsx")


def expand_report_paths(args: list[str], workdir: str) -> list[str]:
    """Return report paths, extracting any .zip into ``workdir`` (ASCII-renamed)."""
    paths: list[str] = []
    for arg in args:
        if arg.lower().endswith(".zip"):
            with zipfile.ZipFile(arg) as zf:
                found = 0
                for info in zf.infolist():
                    ext = os.path.splitext(info.filename)[1].lower()
                    if info.is_dir() or ext not in REPORT_SUFFIXES:
                        continue
                    acct = re.search(r"(\d{6,})", info.filename)
                    name = (f"account_{acct.group(1)}{ext}" if acct
                            else os.path.basename(info.filename))
                    target = os.path.join(workdir, name)
                    with open(target, "wb") as out:
                        out.write(zf.read(info))
                    paths.append(target)
                    found += 1
                if not found:
                    listing = ", ".join(i.filename for i in zf.infolist() if not i.is_dir())
                    raise ValueError(
                        f"{arg}: no {'/'.join(REPORT_SUFFIXES)} reports in the archive "
                        f"(contains: {listing or 'nothing'})")
        else:
            paths.append(arg)
    return paths
