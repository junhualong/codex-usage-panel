"""Exercise package policy without invoking PyInstaller or any desktop process."""
import hashlib
import io
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from test_usage import WORK
from tools import build_windows as build


class BuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=WORK, prefix="package ")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.app = self.folder / build.APP
        self.archive = self.folder / "sample.zip"
        self.sums = self.folder / "SHA256SUMS.txt"

    def populate(self):
        for name in build.REQUIRED:
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name in build.DOCUMENTS:
                shutil.copyfile(build.ROOT / name, path)
            else:
                path.write_bytes(b"fixture")

    def test_preview_keeps_release_name_and_directory_separate(self):
        release = build.output_path(tag="v" + build.VERSION)
        preview = build.output_path(preview=True)
        self.assertEqual(release, build.ROOT / "dist" / f"{build.APP}-v{build.VERSION}-windows-x64.zip")
        self.assertEqual(preview.parent, release.parent / "preview")
        self.assertIn("-preview-", preview.name)

    def test_mismatched_tag_is_rejected(self):
        for invalid in ("", build.VERSION, "v" + build.VERSION + "-rc", "v0.0.0"):
            with self.subTest(tag=invalid), self.assertRaisesRegex(ValueError, "VERSION"):
                build.output_path(tag=invalid)

    def test_existing_release_is_protected_before_starting_pyinstaller(self):
        with patch.object(build, "ROOT", self.folder), patch.object(sys, "argv", ["build_windows.py"]), \
                patch.object(sys, "stderr", io.StringIO()), patch.object(build.subprocess, "run") as run:
            archive = build.output_path()
            archive.parent.mkdir()
            archive.write_bytes(b"published")
            with self.assertRaises(SystemExit) as caught:
                build.main()
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("--preview", sys.stderr.getvalue())
            self.assertEqual(archive.read_bytes(), b"published")
            run.assert_not_called()

    def test_all_readme_images_ship_with_their_relative_paths(self):
        readme = (build.ROOT / "README.md").read_text(encoding="utf-8")
        images = set(re.findall(r"!\[[^\]]*\]\(([^)]+)\)", readme))
        self.assertTrue(images)
        self.assertEqual(images, {p for p in build.DOCUMENTS if p.endswith(".png")})
        for path in images:
            self.assertTrue((build.ROOT / path).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_required_documents_and_licenses(self):
        self.populate()
        for name in ["LICENSE", "PRIVACY.md", "licenses/Python.txt", "docs/screenshots/mini.png"]:
            path = self.app / name
            data = path.read_bytes()
            path.unlink()
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Missing required"):
                build.bundle_files(self.app)
            path.write_bytes(data)

    def test_unexpected_files_and_embedded_profile_data_are_rejected(self):
        self.populate()
        for name in ["config.json", "debug.txt", "docs/screenshots/real.png", "_internal/STATUS.JSON",
                     "_internal/auth.json", "_internal/.local/cache", "_internal/profile/trace.JSONL",
                     "_internal/state_5.sqlite-wal", "_internal/error.log", "_internal/.env"]:
            path = self.app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Refusing"):
                build.bundle_files(self.app)
            path.unlink()

    def test_verified_zip_and_checksum_use_the_same_bytes(self):
        self.populate()
        with patch("builtins.print"):
            build.package(self.app, self.archive)
        expected = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.assertEqual(self.sums.read_text(encoding="ascii"), f"{expected}  {self.archive.name}\n")
        with zipfile.ZipFile(self.archive) as bundle:
            self.assertEqual(set(bundle.namelist()), {f"{build.APP}/{p}" for p in build.REQUIRED})
            for name in build.DOCUMENTS:
                self.assertEqual(bundle.read(f"{build.APP}/{name}"), (build.ROOT / name).read_bytes())

    def test_stale_document_stops_packaging(self):
        self.populate()
        (self.app / "PRIVACY.md").write_bytes(b"stale")
        with self.assertRaisesRegex(RuntimeError, "differs"):
            build.package(self.app, self.archive)
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.sums.exists())

    def test_failed_inspection_preserves_previous_pair(self):
        self.populate()
        self.archive.write_bytes(b"old zip")
        self.sums.write_bytes(b"old digest")
        with patch.object(build, "smoke_test", side_effect=RuntimeError("inspection failed")):
            with self.assertRaisesRegex(RuntimeError, "inspection failed"):
                build.package(self.app, self.archive, inspect_exe=True)
        self.assertEqual(self.archive.read_bytes(), b"old zip")
        self.assertEqual(self.sums.read_bytes(), b"old digest")
        self.assertFalse(list(self.folder.glob(".pack-*")))


if __name__ == "__main__":
    unittest.main()
