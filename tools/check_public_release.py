"""Check OblivionAIChat's public release archives.

This is a packaging and trust gate, not a guarantee of Nexus moderation or
VirusTotal results. It rejects game files, nested archives, secrets, logs,
developer artifacts, and unexpected binary payloads. Only the One-Click
edition permits the named launcher files and bundled Python archive.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath


ALLOWED_PLUGIN_DLL = "data/obse/plugins/oblivionaichat.dll"
ALLOWED_PLUGIN_ESP = "data/oblivionaichat.esp"
PUBLIC_ROOT_FILES = {"release_notes.txt", "version.txt", "release_manifest.json", "fomod/moduleconfig.xml"}
ONECLICK_RUNTIME = "runtime/sentient-python-3.12.10.zip"
ONECLICK_FILES = {
    "readme_one_click.txt", "install sentient.cmd", "play sentient.cmd",
    "sentient_oneclick.py", "sentient_oblivion_setup.pyw", "sentient_oblivion_launcher.pyw",
    "sentient_oblivion_install.py", "sentient_mo2.py", "sentient_mo2_start.py", ONECLICK_RUNTIME,
}
ONECLICK_MENTION = re.compile(r"one[- ]?click|(?:Install|Play) Sentient\.cmd|GitHub Releases|github\.com/Booska9185", re.I)
PRIVATE_PATH = re.compile(r"(?i)BETHESDA MODDING|[a-z]:[\\/]+Users[\\/]+")
POLICY_BYPASS = re.compile(r"(?i)ExecutionPolicy\s+Bypass")
REQUIRED_FILES = {
    ALLOWED_PLUGIN_DLL,
    ALLOWED_PLUGIN_ESP,
    "data/obse/plugins/oblivionaichat.ini",
    "data/oblivion_bridge_server.py",
    "data/oblivion_bridge/scene.py",
    "data/oblivion_bridge/scheduler.py",
    "data/tools/oblivion_voice_service.py",
    "data/tools/oblivion_lip.py",
}
FORBIDDEN_EXTENSIONS = {
    ".7z", ".bat", ".bsa", ".cmd", ".com", ".crashdump", ".db", ".dll", ".dmp",
    ".elf", ".esm", ".exe", ".iso", ".log", ".msi", ".pdb", ".ps1", ".rar", ".scr",
    ".sh", ".so", ".tmp", ".vbs", ".zip",
}
FORBIDDEN_PARTS = {
    ".env", ".git", ".hg", ".svn", "__pycache__", "decompiled", "logs", "saves", "backup",
    "backups", "supervisor-build", "node_modules",
}
SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?:sk|rk)-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?:api[_-]?key|gemini[_-]?api[_-]?key)[ \t]*[:=][ \t]*[^\r\n# \t]{12,}", re.I),
)


def _text_bytes(info: zipfile.ZipInfo, zf: zipfile.ZipFile) -> bytes:
    if info.file_size > 2_000_000:
        return b""
    try:
        return zf.read(info)
    except (OSError, RuntimeError, zipfile.BadZipFile):
        return b""


def _validate_fomod(zf: zipfile.ZipFile, names: set[str], errors: list[str]) -> None:
    fomod_name = "fomod/moduleconfig.xml"
    fomod_info = next(
        (info for info in zf.infolist() if info.filename.replace("\\", "/").lower() == fomod_name),
        None,
    )
    if fomod_info is None:
        errors.append("FOMOD module configuration is missing")
        return
    try:
        root = ET.fromstring(zf.read(fomod_info))
    except (ET.ParseError, OSError, RuntimeError) as exc:
        errors.append(f"FOMOD module configuration is invalid XML: {exc}")
        return

    if root.tag != "config":
        errors.append("FOMOD root element must be <config>")
    references = 0
    for node in root.iter():
        if node.tag not in {"file", "folder"}:
            continue
        source = node.get("source", "").replace("\\", "/").strip("/")
        destination = node.get("destination", "").replace("\\", "/").strip("/")
        if not source or ".." in PurePosixPath(source).parts or PurePosixPath(source).is_absolute():
            errors.append(f"unsafe or empty FOMOD source: {source!r}")
            continue
        if ".." in PurePosixPath(destination).parts or PurePosixPath(destination).is_absolute():
            errors.append(f"unsafe FOMOD destination: {destination!r}")
            continue
        source_key = source.lower()
        if node.tag == "file":
            if source_key not in names:
                errors.append(f"FOMOD file source is missing from archive: {source}")
        elif not any(name.startswith(source_key + "/") for name in names):
            errors.append(f"FOMOD folder source has no archived payload: {source}")
        references += 1
    if references == 0:
        errors.append("FOMOD contains no file or folder install sources")
    if not any(node.tag == "folder" and node.get("source", "").replace("\\", "/").strip("/").lower() == "data"
               and not node.get("destination", "").strip("/\\") for node in root.iter()):
        errors.append("FOMOD must install the packaged Data folder at the mod root")


def check_archive(archive: Path, *, oneclick: bool = False) -> list[str]:
    errors: list[str] = []
    if archive.suffix.lower() != ".zip":
        return [f"archive must be an unencrypted .zip: {archive.name}"]
    try:
        zf = zipfile.ZipFile(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        return [f"cannot read archive: {exc}"]

    edition_files = ONECLICK_FILES if oneclick else {"readme_nexus.txt"}
    root_files = PUBLIC_ROOT_FILES | edition_files
    with zf:
        infos = zf.infolist()
        if not infos:
            errors.append("archive is empty")
        seen: set[str] = set()
        archive_names = {
            PurePosixPath(info.filename.replace("\\", "/")).as_posix().lower()
            for info in infos if not info.is_dir()
        }
        if zf.testzip() is not None:
            errors.append("archive contains a file with a failed CRC check")
        for info in infos:
            raw = info.filename.replace("\\", "/")
            path = PurePosixPath(raw)
            name = str(path).lower()
            if path.is_absolute() or ".." in path.parts:
                errors.append(f"path traversal or absolute path: {raw}")
            if name in seen:
                errors.append(f"duplicate archive member: {raw}")
            seen.add(name)
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                errors.append(f"encrypted archive member: {raw}")
            if name not in root_files and not name.startswith("data/"):
                errors.append(f"unexpected public archive root path: {raw}")
            if name == "data/esm_books.json":
                errors.append(f"game book cache must be generated from the player's installation: {raw}")
            suffix = path.suffix.lower()
            if suffix in FORBIDDEN_EXTENSIONS and name not in edition_files | {ALLOWED_PLUGIN_DLL}:
                errors.append(f"forbidden file type: {raw}")
            if suffix == ".dll" and name != ALLOWED_PLUGIN_DLL:
                errors.append(f"unapproved DLL: {raw}")
            if suffix == ".esp" and name != ALLOWED_PLUGIN_ESP:
                errors.append(f"unapproved plugin: {raw}")
            if any(part.lower() in FORBIDDEN_PARTS for part in path.parts):
                errors.append(f"forbidden path segment: {raw}")
            if info.file_size == 0:
                errors.append(f"empty public file: {raw}")
            data = _text_bytes(info, zf)
            if name == "data/esm_qust.csv" and not data:
                errors.append(f"could not verify the compact quest index: {raw}")
            if data:
                text = data.decode("utf-8", errors="ignore")
                patterns = SECRET_PATTERNS[:2]
                if suffix in {".env", ".ini", ".json", ".toml", ".txt"}:
                    patterns = SECRET_PATTERNS
                for pattern in patterns:
                    if pattern.search(text):
                        errors.append(f"possible secret in: {raw}")
                        break
                if suffix in {".cmd", ".ini", ".py", ".pyw", ".txt", ".xml"}:
                    if PRIVATE_PATH.search(text):
                        errors.append(f"local path in: {raw}")
                    if POLICY_BYPASS.search(text):
                        errors.append(f"ExecutionPolicy Bypass in: {raw}")
                if not oneclick and name in {"readme_nexus.txt", "release_notes.txt"} and ONECLICK_MENTION.search(text):
                    errors.append(f"One-Click reference in Nexus documentation: {raw}")
                if name == "data/esm_qust.csv":
                    index = csv.DictReader(io.StringIO(text))
                    if index.fieldnames != ["form_id", "editor_id", "subrecord_type", "text"] or any(
                        row.get("subrecord_type") not in {"EDID", "FULL"} for row in index
                    ):
                        errors.append(f"raw quest records in: {raw}")
        if not any(str(PurePosixPath(info.filename)).lower() == "data/obse/plugins/oblivionaichat.dll" for info in infos):
            errors.append("authored OBSE plugin DLL is missing")
        if not any(str(PurePosixPath(info.filename)).lower() == "data/oblivionaichat.esp" for info in infos):
            errors.append("OblivionAIChat.esp is missing")
        for required in sorted((REQUIRED_FILES | root_files) - archive_names):
            errors.append(f"required runtime file is missing: {required}")
        if oneclick and ONECLICK_RUNTIME in archive_names:
            try:
                with zipfile.ZipFile(io.BytesIO(zf.read(ONECLICK_RUNTIME))) as runtime:
                    if runtime.testzip() is not None or not {"LICENSE.txt", "python.exe", "pythonw.exe"} <= set(runtime.namelist()):
                        errors.append("bundled Python runtime is incomplete or damaged")
            except (KeyError, zipfile.BadZipFile):
                errors.append("bundled Python runtime is missing or invalid")
        _validate_fomod(zf, archive_names, errors)
        try:
            manifest = json.loads(zf.read("release_manifest.json"))
            listed = {str(path).replace("\\", "/").lower() for path in manifest.get("files", [])}
            actual = archive_names
            if listed != actual:
                errors.append("release manifest does not exactly match archive files")
            if not manifest.get("version"):
                errors.append("release manifest has no version")
        except (KeyError, json.JSONDecodeError, UnicodeDecodeError, AttributeError, TypeError) as exc:
            errors.append(f"release manifest is missing or invalid: {exc}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--oneclick", action="store_true")
    args = parser.parse_args()
    errors = check_archive(args.archive.resolve(), oneclick=args.oneclick)
    gate = "ONE-CLICK GATE" if args.oneclick else "NEXUS GATE"
    if errors:
        print(f"{gate}: FAIL")
        for error in errors:
            print(f"- {error}")
        return 1
    print(f"{gate}: PASS")
    print("- clean, unencrypted ZIP")
    print("- no game masters, saves, logs, or secrets")
    if args.oneclick:
        print("- the installer files and private Python runtime passed verification")
    else:
        print("- no nested archives or launchers")
    print("- only the authored OblivionAIChat OBSE DLL is allowed as a binary")
    return 0


if __name__ == "__main__":
    sys.exit(main())
