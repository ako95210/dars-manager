from __future__ import annotations
import copy
import json
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from backend.app.archive_format import InvalidArchive
from backend.app.studio_package import build_studio_package, extract_studio_package


class StudioPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source.wav"
        self.source.write_bytes(b"audio fixture")
        self.key = uuid.uuid4().hex
        self.snapshot = {
            "title": "Lot été",
            "rows": [
                {
                    "title": "Cours",
                    "options": {"montage": True},
                    "media": {
                        "source": {
                            "file": self.key,
                            "filename": "source.wav",
                            "mime_type": "audio/wav",
                        }
                    },
                    "results": [],
                }
            ],
        }
        self.archive = self.root / "lot.dars"
        self.manifest = build_studio_package(
            self.archive, self.snapshot, {self.key: self.source}
        )

    def rewrite(self, mutate, extra=None, media=None):
        value = copy.deepcopy(self.manifest)
        mutate(value)
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("manifest.json", json.dumps(value))
            archive.writestr(
                self.manifest["files"][0]["path"], media or self.source.read_bytes()
            )
            if extra:
                archive.writestr(extra, b"unexpected")

    def test_roundtrip_preserves_choices_and_media(self):
        snapshot, paths = extract_studio_package(self.archive, self.root / "restored")
        self.assertEqual(snapshot, self.snapshot)
        self.assertEqual(paths[self.key].read_bytes(), self.source.read_bytes())

    def test_checksum_tampering_is_rejected(self):
        self.rewrite(lambda m: None, media=b"audio changed")
        with self.assertRaises(InvalidArchive):
            extract_studio_package(self.archive, self.root / "restored")

    def test_unlisted_path_traversal_is_rejected(self):
        self.rewrite(lambda m: None, extra="../escaped.wav")
        with self.assertRaises(InvalidArchive):
            extract_studio_package(self.archive, self.root / "restored")
        self.assertFalse((self.root / "escaped.wav").exists())

    def test_declared_path_traversal_is_rejected(self):
        self.rewrite(lambda m: m["files"][0].update(path="../escaped.wav"))
        with self.assertRaises(InvalidArchive):
            extract_studio_package(self.archive, self.root / "restored")

    def test_missing_source_reference_is_rejected(self):
        self.rewrite(
            lambda m: m["snapshot"]["rows"][0]["media"]["source"].update(file="f" * 32)
        )
        with self.assertRaises(InvalidArchive):
            extract_studio_package(self.archive, self.root / "restored")

    def test_duplicate_entries_are_rejected(self):
        self.rewrite(lambda m: m["files"].append(copy.deepcopy(m["files"][0])))
        with self.assertRaises(InvalidArchive):
            extract_studio_package(self.archive, self.root / "restored")

    def test_legacy_schema_has_actionable_error(self):
        self.rewrite(lambda m: m.update(schema=3))
        with self.assertRaisesRegex(InvalidArchive, "anciens cours"):
            extract_studio_package(self.archive, self.root / "restored")

    def test_duplicate_result_kind_is_rejected(self):
        def duplicate(manifest):
            value = {"kind": "audio", **self.snapshot["rows"][0]["media"]["source"]}
            manifest["snapshot"]["rows"][0]["results"] = [value, dict(value)]

        self.rewrite(duplicate)
        with self.assertRaisesRegex(InvalidArchive, "dupliqué"):
            extract_studio_package(self.archive, self.root / "restored")


if __name__ == "__main__":
    unittest.main()
