"""Unit tests for sync_common.py."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from sync_common import check_sync, normalized_sha256


class SyncCommonTests(unittest.TestCase):
    def _setup_repo(self, synced_sha: str | None = "abcdef1234567890") -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        common = tmp / ".agents" / "common"
        common.mkdir(parents=True)
        sample = common / "core-principles.md"
        sample.write_bytes(b"# Core\n")
        digest = normalized_sha256(sample.read_bytes())
        manifest = common / "UPSTREAM.json"
        manifest.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "upstream_repo": "johnshew/agent-standards",
                    "synced_sha": synced_sha,
                    "files": {
                        "common/core-principles.md": {
                            "local_path": ".agents/common/core-principles.md",
                            "sha256": digest,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        return tmp, manifest

    def test_in_sync_returns_zero_silently(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            fetch_sha=lambda _r, _b: "1111222233334444",
        )
        self.assertEqual(code, 0)
        self.assertEqual(msgs, [])

    def test_upstream_ahead_returns_one(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            fetch_sha=lambda _r, _b: "9999888877776666",
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("UPSTREAM_AHEAD" in m for m in msgs))

    def test_local_modification_detected(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        (root / ".agents/common/core-principles.md").write_text("# Edited\n", encoding="utf-8")
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("MODIFIED" in m for m in msgs))

    def test_missing_file_detected(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        (root / ".agents/common/core-principles.md").unlink()
        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 1)
        self.assertTrue(any("MISSING" in m for m in msgs))

    def test_crlf_local_file_matches_lf_upstream_hash(self) -> None:
        root, manifest = self._setup_repo("1111222233334444")
        upstream_bytes = b"# Core\nSecond line\n"
        crlf_bytes = b"# Core\r\nSecond line\r\n"
        upstream_hash = hashlib.sha256(upstream_bytes).hexdigest()
        self.assertEqual(normalized_sha256(upstream_bytes), upstream_hash)
        self.assertEqual(normalized_sha256(crlf_bytes), upstream_hash)

        (root / ".agents/common/core-principles.md").write_bytes(crlf_bytes)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["files"]["common/core-principles.md"]["sha256"] = upstream_hash
        manifest.write_text(json.dumps(data), encoding="utf-8")

        code, msgs = check_sync(
            manifest,
            repo_root=root,
            check_remote=False,
        )
        self.assertEqual(code, 0)
        self.assertEqual(msgs, [])


if __name__ == "__main__":
    unittest.main()
