#!/usr/bin/env python3
"""Fail if any tracked text file contains an em dash or en dash.

The project style forbids both characters so the writing does not read as if a
machine produced it. Run this locally or in CI.
"""

from __future__ import annotations

import subprocess
import sys

EM_DASH = "\u2014"
EN_DASH = "\u2013"
TEXT_SUFFIXES = (
    ".py",
    ".md",
    ".txt",
    ".yaml",
    ".yml",
    ".toml",
    ".cfg",
    ".ini",
    ".svg",
    ".json",
    ".csv",
    ".example",
)


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line.endswith(TEXT_SUFFIXES)]


def main() -> int:
    problems: list[str] = []
    for path in tracked_files():
        try:
            with open(path, encoding="utf-8") as handle:
                for number, line in enumerate(handle, start=1):
                    if EM_DASH in line or EN_DASH in line:
                        problems.append(f"{path}:{number}: {line.rstrip()}")
        except (OSError, UnicodeDecodeError):
            continue
    if problems:
        print("Found forbidden dash characters (use a plain hyphen or reword):")
        for item in problems:
            print(item)
        return 1
    print("No em or en dashes found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
