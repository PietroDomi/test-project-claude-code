#!/usr/bin/env python3
"""Scan a downloads folder, read file contents, and move files into categorized folders."""

import argparse
import logging
import os
import re
import shutil
from pathlib import Path

# ---------------------------------------------------------------------------
# Category definitions
# ---------------------------------------------------------------------------
# Each category has:
#   extensions  - file extensions that strongly suggest the category
#   keywords    - words searched for inside the file contents (case-insensitive)

CATEGORIES: dict[str, dict] = {
    "invoices": {
        "extensions": set(),
        "keywords": [
            "invoice", "bill to", "amount due", "payment due",
            "remittance", "tax invoice", "billing",
        ],
    },
    "reports": {
        "extensions": set(),
        "keywords": [
            "report", "summary", "analysis", "findings",
            "quarterly", "annual report", "executive summary",
        ],
    },
    "spreadsheets": {
        "extensions": {".csv", ".xls", ".xlsx", ".ods", ".tsv"},
        "keywords": [],
    },
    "images": {
        "extensions": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".svg", ".webp", ".tiff"},
        "keywords": [],
    },
    "documents": {
        "extensions": {".doc", ".docx", ".odt", ".rtf"},
        "keywords": [],
    },
    "pdfs": {
        "extensions": {".pdf"},
        "keywords": [],
    },
    "presentations": {
        "extensions": {".ppt", ".pptx", ".odp", ".key"},
        "keywords": [],
    },
    "archives": {
        "extensions": {".zip", ".tar", ".gz", ".bz2", ".7z", ".rar", ".xz"},
        "keywords": [],
    },
    "code": {
        "extensions": {".py", ".js", ".ts", ".java", ".c", ".cpp", ".go", ".rs", ".rb", ".sh"},
        "keywords": [],
    },
}

# Files that don't match any category end up here.
UNCATEGORIZED_FOLDER = "other"

# Maximum bytes to read when scanning file contents for keywords.
MAX_READ_BYTES = 1_048_576  # 1 MiB

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_text_content(path: Path) -> str:
    """Try to read the first MAX_READ_BYTES of a file as UTF-8 text.

    Returns the lowercased text, or an empty string if the file is binary or
    unreadable.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return fh.read(MAX_READ_BYTES).lower()
    except (OSError, ValueError):
        return ""


def _match_by_extension(ext: str) -> str | None:
    """Return the first category whose extension set contains *ext*, or None."""
    ext = ext.lower()
    for category, rules in CATEGORIES.items():
        if ext in rules["extensions"]:
            return category
    return None


def _match_by_content(text: str) -> str | None:
    """Return the first category whose keywords appear in *text*, or None.

    Categories are checked in definition order; the first match wins.  A
    category matches if **any** of its keywords are found in the text.
    """
    if not text:
        return None
    for category, rules in CATEGORIES.items():
        for kw in rules["keywords"]:
            if re.search(re.escape(kw), text):
                return category
    return None


def classify_file(path: Path) -> str:
    """Determine which category *path* belongs to.

    Strategy:
    1. Check the file extension against known sets.
    2. If no extension match, read the file contents and look for keywords.
    3. Fall back to UNCATEGORIZED_FOLDER.
    """
    ext_match = _match_by_extension(path.suffix)
    if ext_match:
        # Even for extension-matched files, peek at contents to see if a
        # higher-priority content category (invoices / reports) applies.
        text = _read_text_content(path)
        content_match = _match_by_content(text)
        if content_match in ("invoices", "reports"):
            return content_match
        return ext_match

    # No extension match -- rely entirely on content.
    text = _read_text_content(path)
    content_match = _match_by_content(text)
    if content_match:
        return content_match

    return UNCATEGORIZED_FOLDER


def organize(downloads_dir: Path, *, dry_run: bool = False) -> dict[str, list[str]]:
    """Scan *downloads_dir* and move each file into a categorized sub-folder.

    Returns a mapping of ``{category: [filenames]}``.
    """
    if not downloads_dir.is_dir():
        raise FileNotFoundError(f"Directory does not exist: {downloads_dir}")

    results: dict[str, list[str]] = {}

    for entry in sorted(downloads_dir.iterdir()):
        # Skip directories and hidden files.
        if entry.is_dir() or entry.name.startswith("."):
            continue

        category = classify_file(entry)
        dest_dir = downloads_dir / category
        dest_path = dest_dir / entry.name

        # Handle name collisions by appending a counter.
        counter = 1
        while dest_path.exists():
            stem = entry.stem
            suffix = entry.suffix
            dest_path = dest_dir / f"{stem}_{counter}{suffix}"
            counter += 1

        results.setdefault(category, []).append(entry.name)

        if dry_run:
            logger.info("[DRY RUN] %s -> %s/", entry.name, category)
        else:
            dest_dir.mkdir(exist_ok=True)
            shutil.move(str(entry), str(dest_path))
            logger.info("Moved %s -> %s/%s", entry.name, category, dest_path.name)

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Organize a downloads folder into categorized sub-folders.",
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=os.path.expanduser("~/Downloads"),
        help="Path to the downloads folder (default: ~/Downloads)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be moved without actually moving files.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose logging.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    downloads = Path(args.directory)
    results = organize(downloads, dry_run=args.dry_run)

    if not results:
        print("No files to organize.")
        return

    print()
    total = 0
    for category, files in sorted(results.items()):
        print(f"  {category}/ ({len(files)} files)")
        for f in files:
            print(f"    - {f}")
        total += len(files)
    print(f"\n  Total: {total} file(s) {'would be' if args.dry_run else ''} organized.\n")


if __name__ == "__main__":
    main()
