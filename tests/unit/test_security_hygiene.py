"""Automated repository hygiene tests verifying zero hardcoded secrets or internal strings."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GOOGLE_API_KEY", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("OPENAI_KEY", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("GITHUB_PAT", re.compile(r"ghp_[A-Za-z0-9]{30,}")),
    ("PRIVATE_KEY_HEADER", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

_FORBIDDEN_INTERNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CORP_INTERNAL_HOST", re.compile(r"\b[a-z0-9-]+\.(?:corp|internal)\.[a-z]+\b", re.IGNORECASE)),
    ("INTERNAL_PROXY_URL", re.compile(r"airlock-proxy|uplink\.goog", re.IGNORECASE)),
    ("HARDCODED_BEARER_TOKEN", re.compile(r"Authorization:\s*Bearer\s+[A-Za-z0-9._-]{24,}")),
)

_SCAN_EXTENSIONS = {
    ".py",
    ".tf",
    ".tfvars",
    ".yaml",
    ".yml",
    ".json",
    ".md",
    ".html",
    ".js",
    ".css",
    ".toml",
    ".example",
}

_EXCLUDED_DIRS = {".git", ".venv", "__pycache__", "data", "artifacts", ".terraform"}


class TestSecurityHygiene(unittest.TestCase):
    def _iter_repo_files(self):
        for path in _REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if any(part in _EXCLUDED_DIRS for part in path.parts):
                continue
            if path.name in {".env", "test_security_hygiene.py", "test_observability_and_pii.py"}:
                continue
            if path.suffix in _SCAN_EXTENSIONS or path.name in {"Dockerfile", "Makefile"}:
                yield path

    def test_zero_hardcoded_secrets_in_repository(self) -> None:
        violations: list[str] = []
        for file_path in self._iter_repo_files():
            text = file_path.read_text(encoding="utf-8", errors="ignore")
            for label, pattern in _SECRET_PATTERNS:
                if pattern.search(text):
                    violations.append(f"{label} in {file_path.relative_to(_REPO_ROOT)}")
        self.assertEqual(violations, [], f"Hardcoded secrets detected: {violations}")

    def test_zero_internal_or_personal_identifiers_in_public_repo(self) -> None:
        violations: list[str] = []
        for file_path in self._iter_repo_files():
            text = file_path.read_text(encoding="utf-8", errors="ignore")
            for label, pattern in _FORBIDDEN_INTERNAL_PATTERNS:
                if pattern.search(text):
                    violations.append(
                        f"{label} in {file_path.relative_to(_REPO_ROOT)}"
                    )
        self.assertEqual(
            violations, [], f"Internal/private URLs or tokens found: {violations}"
        )


if __name__ == "__main__":
    unittest.main()
