"""Rewrite the hard-coded install paths in the ETK Lokal Transbase config files.

ETK Lokal was installed to C:\\BMWgroup\\ETKLokal on another machine and then
copied here, so dblist.ini / dbconf.ini / tbwin.ini still point at the old
location and the old host name. This script points them at the folder this
repo actually contains. Each file is backed up once as <name>.orig before the
first change; running it again is harmless.

Usage:  python tools/relocate_transbase.py [path\\to\\ETKLokal]
"""

from __future__ import annotations

import re
import socket
import sys
from pathlib import Path

OLD_ROOT_RE = re.compile(r"[A-Za-z]:\\BMWgroup\\ETKLokal", re.IGNORECASE)


def rewrite(path: Path, new_root: str, hostname: str) -> bool:
    text = path.read_text(encoding="latin-1")
    new = OLD_ROOT_RE.sub(lambda _m: new_root, text)
    # "admintool\..\x" -> "x": keeps paths short and free of '..'
    new = new.replace("\\admintool\\..\\", "\\")
    if path.name.lower() == "dblist.ini":
        new = re.sub(r"(?m)^dbhost=.*$", f"dbhost={hostname}", new)
    if new == text:
        return False
    backup = path.with_name(path.name + ".orig")
    if not backup.exists():
        backup.write_text(text, encoding="latin-1")
    path.write_text(new, encoding="latin-1")
    return True


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "BMWgroup" / "ETKLokal"
    root = root.resolve()
    tb = root / "transbase"
    if not (tb / "dblist.ini").exists():
        sys.exit(f"not an ETKLokal folder: {root}")
    if " " in str(root):
        sys.exit("Transbase 6.1 cannot handle spaces in paths; move the folder first")
    hostname = socket.gethostname()
    files = [tb / "dblist.ini", tb / "tbwin.ini", *sorted(tb.glob("etk_*/dbconf.ini"))]
    for f in files:
        changed = rewrite(f, str(root), hostname)
        print(f"{'updated ' if changed else 'ok      '} {f}")


if __name__ == "__main__":
    main()
