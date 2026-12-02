"""Repository hygiene checks that run with the unit tests."""

import subprocess
import sys
from pathlib import Path

from booking_autopilot.scaffold import FILES

ROOT = Path(__file__).resolve().parents[1]
FOOTER = (
    "Maintained by [Protector47](https://github.com/Protector47) · https://www.protector47.com/"
)


def test_examples_match_scaffold():
    for name, text in FILES.items():
        path = ROOT / (name if name == ".env.example" else f"examples/{name}")
        assert path.read_text(encoding="utf-8") == text, f"{path} is out of date"


def test_required_files_exist():
    for name in (
        "README.md",
        "LICENSE",
        "CONTRIBUTING.md",
        "SECURITY.md",
        ".gitignore",
        "assets/logo.svg",
        "assets/banner.svg",
        ".github/workflows/ci.yml",
    ):
        assert (ROOT / name).exists(), name


def test_license_and_footer():
    assert "Copyright (c) 2026 Protector47" in (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert FOOTER in (ROOT / "README.md").read_text(encoding="utf-8")


def test_no_em_or_en_dashes():
    result = subprocess.run(
        [sys.executable, "scripts/check_dashes.py"], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout


def test_gitignore_keeps_state_and_tokens_out():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".booking-autopilot/", ".env", "*token*.json", "client_secret*.json"):
        assert pattern in text
