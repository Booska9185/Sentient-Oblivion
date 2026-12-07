from __future__ import annotations

import configparser
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from tools.build_public_release import build
from tools.check_public_release import check_archive


@unittest.skipUnless(
    (Path(__file__).resolve().parents[1] / "plugin" / "build" / "OblivionAIChat.dll").is_file(),
    "requires built plugin/build/OblivionAIChat.dll",
)
class PublicReleaseTests(unittest.TestCase):
    def test_built_archive_passes_its_own_nexus_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oblivion_release_gate_") as temp:
            archive = build("test", Path(temp))
            self.assertEqual(check_archive(archive), [])

    def test_release_config_keeps_open_mic_on_and_uses_packaged_voice_script(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oblivion_release_gate_") as temp:
            archive = build("test", Path(temp))
            with zipfile.ZipFile(archive) as package:
                config_text = package.read("Data/OBSE/Plugins/OblivionAIChat.ini").decode("utf-8")
            config = configparser.ConfigParser()
            config.read_string(config_text)
            self.assertEqual(config.get("Voice", "MicAutoStart"), "1")
            self.assertEqual(config.get("Voice", "VoiceServiceScript"), r"Data\tools\oblivion_voice_service.py")

    def test_nexus_gate_rejects_oneclick_instructions_and_game_book_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oblivion_release_gate_") as temp:
            archive = build("test", Path(temp))
            with zipfile.ZipFile(archive, "a") as package:
                package.writestr("Data/esm_books.json", "{}")
            bad_archive = Path(temp) / "bad-docs.zip"
            with zipfile.ZipFile(archive) as source, zipfile.ZipFile(bad_archive, "w") as target:
                for name in source.namelist():
                    data = source.read(name)
                    if name == "README_NEXUS.txt":
                        data += b"\nRun Install Sentient.cmd."
                    target.writestr(name, data)

            errors = check_archive(bad_archive)
            self.assertTrue(any("One-Click reference in Nexus documentation" in error for error in errors), errors)
            self.assertTrue(any("game book cache must be generated" in error for error in errors), errors)

    def test_nexus_gate_rejects_fomod_source_missing_from_archive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oblivion_release_gate_") as temp:
            root = Path(temp)
            archive = build("test", root)
            bad_archive = root / "bad-fomod.zip"
            with zipfile.ZipFile(archive) as source, zipfile.ZipFile(bad_archive, "w", zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    payload = source.read(info.filename)
                    if info.filename == "fomod/ModuleConfig.xml":
                        document = ET.fromstring(payload)
                        folder = next(node for node in document.iter() if node.tag == "folder")
                        folder.set("source", "MissingPayload")
                        payload = ET.tostring(document, encoding="utf-8", xml_declaration=True)
                    target.writestr(info.filename, payload)

            errors = check_archive(bad_archive)
            self.assertTrue(any("FOMOD folder source has no archived payload" in error for error in errors), errors)

