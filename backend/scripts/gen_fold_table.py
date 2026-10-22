"""Regenerate app/agent/i18n_fold_data.py from OpenCC's TSCharacters.txt.

Usage:
    cd backend && uv run python scripts/gen_fold_table.py [path/to/TSCharacters.txt]

Default source path is overridable via $OPENCC_TSCHARS (then the positional
arg). The file lives at data/dictionary/TSCharacters.txt in an OpenCC
checkout/clone (https://github.com/BYVoid/OpenCC, Apache-2.0). Char-level
trad→simp: the FIRST space-separated value wins (most-common mapping).
"""

import os
import sys
from pathlib import Path

DEFAULT_PATH = os.environ.get("OPENCC_TSCHARS", "/tmp/TSCharacters.txt")
OUT = Path(__file__).resolve().parent.parent / "app" / "agent" / "i18n_fold_data.py"


def build_entries(src: str) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for line in src.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            raise ValueError(f"malformed line (no tab): {line!r}")
        key, vals = parts
        first = vals.split(" ")[0].strip()
        if len(key) != 1 or len(first) != 1 or not key or not first:
            raise ValueError(f"non-single-char entry: {line!r}")
        entries.append((key, first))
    keys = [k for k, _ in entries]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate keys in source dictionary")
    if len(entries) < 3000:
        raise ValueError(f"suspiciously small dictionary ({len(entries)} entries) — wrong file?")
    return entries


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PATH
    entries = build_entries(open(path, encoding="utf-8").read())
    with open(OUT, "w", encoding="utf-8") as f:
        f.write('''"""Traditional→Simplified single-character map for fold_script().

GENERATED FILE — do not hand-edit. Regenerate with:
    cd backend && uv run python scripts/gen_fold_table.py [TSCharacters.txt]

Source: OpenCC data/dictionary/TSCharacters.txt (char-level trad→simp,
most-common mapping first). License: Apache-2.0 — https://github.com/BYVoid/OpenCC
Char-level mapping is nearly all many-to-one; the few context-dependent
characters keep OpenCC's first (most common) target, which is correct for
COMPARE-ONLY folding (both sides folded by the same table).
"""

FOLD_MAP: dict[str, str] = {
''')
        for k, v in entries:
            f.write(f'    "{k}": "{v}",\n')
        f.write("}\n")
    print(f"wrote {OUT} ({len(entries)} entries)")


if __name__ == "__main__":
    main()
