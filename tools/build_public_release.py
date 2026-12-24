"""Build Sentient Cyrodiil's Nexus and GitHub One-Click release archives."""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_VERSION = (ROOT / "VERSION.txt").read_text(encoding="utf-8-sig").strip().split()[-1]
DEFAULT_OUTPUT = ROOT / "public-release"
INSTALLER_KIT = ROOT.parent / "Sentient Installer"
RUNTIME = "runtime/sentient-python-3.12.10.zip"
INSTALLER_FILES = {
    "Install Sentient.cmd": "dist/oblivion/Install Sentient.cmd",
    "Play Sentient.cmd": "dist/oblivion/Play Sentient.cmd",
    "sentient_oneclick.py": "dist/oblivion/sentient_oneclick.py",
    "sentient_oblivion_setup.pyw": "work/oblivion/sentient_oblivion_setup.pyw",
    "sentient_oblivion_launcher.pyw": "work/oblivion/sentient_oblivion_launcher.pyw",
    "sentient_oblivion_install.py": "work/stable-release/oblivion/sentient_oblivion_install.py",
    "sentient_mo2.py": "kit/sentient_mo2.py",
    "sentient_mo2_start.py": "kit/sentient_mo2_start.py",
    RUNTIME: "dist/sentient-python-3.12.10.zip",
}

RELEASE_INI = r"""[Bridge]
Host=127.0.0.1
Port=17813
AutoStart=1
ShowConsole=1
AutoOpenBrowser=1
PythonExecutable=python.exe
WebPanel=1
WebPanelPort=17814
Debug=0

[Model]
; Local OpenAI-compatible server is the default. Cloud providers are opt-in.
Backend=local
Model=google/gemma-4-12b-qat
OpenAIBaseURL=http://127.0.0.1:1234/v1
OpenAIAPIKey=
GeminiModel=gemini-2.5-flash
GeminiAPIKey=

[LocalModel]
; Reuse a running local server. Set AutoStart=1 and fill in machine-local paths if desired.
AutoStart=0
Port=1234
Executable=
Model=
Device=Vulkan0

[Voice]
Enabled=1
MicEnabled=1
MicAutoStart=1
Hotkey=V
; Optional Python override for the open-mic voice service; defaults to PythonExecutable above.
TTSExecutable=
VoiceServiceScript=Data\tools\oblivion_voice_service.py
CloneServerURL=http://127.0.0.1:8021
CloneServerScript=
STTURL=http://127.0.0.1:8080/inference
STTServer=
FFmpegPath=
MaleProfile=ob_imperial_m
FemaleProfile=ob_imperial_f

[Hotkeys]
Talk=K
Listen=L
Describe=O
Accept=Y
Decline=N

[Scene]
WhisperUnits=150
NormalUnits=550
RaisedUnits=1000
ShoutUnits=1800
OutdoorMultiplier=1.25
Radiant=1
AmbientBarks=1
RadiantMinSeconds=12
RadiantMaxSeconds=20
RadiantMaxActors=5
RadiantGatherSeconds=18
RadiantNpcCooldownSeconds=90
RadiantPairCooldownSeconds=180

[Memory]
MaxHistory=12

[Actions]
Enabled=0
"""

README = """Sentient Cyrodiil 2.2

Install
1. Install xOBSE for classic Oblivion 1.2.0416 (https://github.com/llde/xOBSE).
2. Install the ZIP with Mod Organizer 2 or Vortex and enable OblivionAIChat.esp.
   For a manual install, extract into the folder containing Oblivion.exe,
   preserving the Data folder. Enable the ESP in your load order.
3. Install Python 3.11 or 3.12. Add it to PATH or set Bridge.PythonExecutable
   to the full path to python.exe in Data/OBSE/Plugins/OblivionAIChat.ini.
4. In LM Studio, load google/gemma-4-12b-qat and start the local server on
   port 1234. Launch Oblivion using your normal xOBSE game entry.

Optional voice
- For microphone capture, run `python -m pip install numpy sounddevice`
  with the Python set in the INI, and start a compatible Whisper server at
  http://127.0.0.1:8080/inference.
- For generated speech, start a compatible voice-clone server at
  http://127.0.0.1:8021. Set Voice.FFmpegPath to your ffmpeg.exe, or put
  lame.exe beside Oblivion.exe. Configure alternate endpoints in the INI.

Defaults
- Local model first: google/gemma-4-12b-qat through 127.0.0.1:1234.
- Open mic starts enabled. V toggles capture, L toggles Listen In, K starts
  or ends a focused conversation, and O describes the scene.
- Radiant NPC conversations work indoors and outdoors. Nearby actors start in
  place; only distant, noncombat participants use Oblivion's walk-over action.
- AI scenes temporarily hold participating noncombat NPCs and release them
  when the scene ends. Combat continues during AI speech. Ambient barks can
  occur while NPCs travel or fight.
- Nearby NPC scenes tolerate blocked line of sight within the engine's voice
  hearing range, so counters and tables do not automatically block a scene.
- The web panel is local-only at http://127.0.0.1:17814.
- Gameplay actions can be enabled in the Control Panel.

Privacy and safety
- This archive contains no API keys, model weights, game masters, saves, logs,
  or third-party runtime binaries.
- Cloud model use is opt-in and sends conversation data to the provider chosen
  by the player. The default model endpoint is local loopback.
- The plugin has no updater or author telemetry.
- The mod generates dialogue and optional voice during play.

Requirements not bundled
- Base Oblivion 1.2.0416 (no DLCs required; Shivering Isles, Knights of the Nine, and other DLCs are automatically supported when installed) and OBSE/xOBSE, installed by the player from their normal sources.
- Python and any local model/STT/TTS services selected by the player.
"""

FOMOD = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<config xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\" xsi:noNamespaceSchemaLocation=\"http://fomod.org/schemas/ModuleConfig.xsd\">
  <moduleName>OblivionAIChat</moduleName>
  <installSteps order=\"Explicit\">
    <installStep name=\"Core\">
      <optionalFileGroups order=\"Explicit\">
        <group name=\"Core files\" type=\"SelectExactlyOne\">
          <plugins order=\"Explicit\">
            <plugin name=\"OblivionAIChat\" description=\"Install the core OBSE plugin, ESP, bridge, and read-only lore indexes.\" image=\"\">
              <files>
                <folder source=\"Data\" destination=\"\" priority=\"0\" />
              </files>
            </plugin>
          </plugins>
        </group>
      </optionalFileGroups>
    </installStep>
  </installSteps>
</config>
"""


def _source_files() -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = [
        (ROOT / "oblivion_bridge_server.py", "Data/oblivion_bridge_server.py"),
        (ROOT / "tools" / "oblivion_voice_service.py", "Data/tools/oblivion_voice_service.py"),
        (ROOT / "tools" / "oblivion_lip.py", "Data/tools/oblivion_lip.py"),
        (ROOT / "notes" / "oblivion_ai_prompt.txt", "Data/notes/oblivion_ai_prompt.txt"),
        (ROOT / "plugin" / "build" / "OblivionAIChat.dll", "Data/OBSE/Plugins/OblivionAIChat.dll"),
        (ROOT / "plugin" / "build" / "OblivionAIChat.esp", "Data/OblivionAIChat.esp"),
        (ROOT / "plugin" / "build" / "OblivionAIChat.ini", "Data/OBSE/Plugins/OblivionAIChat.ini"),
        (ROOT / "Data" / "esm_npc_canon.json", "Data/esm_npc_canon.json"),
        (ROOT / "Data" / "esm_action_lookup.json", "Data/esm_action_lookup.json"),
        (ROOT / "Data" / "esm_map_markers.json", "Data/esm_map_markers.json"),
        (ROOT / "Data" / "esm_fact.csv", "Data/esm_fact.csv"),
        (ROOT / "Data" / "esm_qust.csv", "Data/esm_qust.csv"),
    ]
    files.extend((path, f"Data/oblivion_bridge/{path.name}") for path in sorted((ROOT / "oblivion_bridge").glob("*.py")))
    files.append((ROOT / "sentient_core" / "conduct.py", "Data/sentient_core/conduct.py"))
    files.extend(
        (path, f"Data/cyrodiil_knowledge/{path.relative_to(ROOT / 'Data' / 'cyrodiil_knowledge').as_posix()}" )
        for path in sorted((ROOT / "Data" / "cyrodiil_knowledge").rglob("*.toml"))
    )
    return files


def _write_text(zf: zipfile.ZipFile, name: str, text: str) -> None:
    zf.writestr(name, text.replace("\r\n", "\n"))


def _public_source(source: Path, arcname: str) -> bytes:
    data = source.read_bytes()
    if arcname == "Data/esm_qust.csv":
        # The fallback lore lookup needs searchable quest names, not the
        # game's journal text, script source, bytecode, or other raw records.
        fields = ("form_id", "editor_id", "subrecord_type", "text")
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        writer.writerows({**row, "text": row["text"].strip()} for row in reader
                         if row["subrecord_type"] in {"EDID", "FULL"})
        return output.getvalue().encode("utf-8")
    if arcname == "Data/oblivion_bridge/map_colors.py":
        return re.sub(
            rb"The master copy lives in ``[^`\r\n]+``\. Edit it there and run ``stamp\.py``\.",
            b"Shared colour core module stamped into the Sentient game packages.",
            data,
        )
    if arcname == "Data/tools/oblivion_voice_service.py":
        return re.sub(
            rb'(?m)^(DEFAULT_CLONE_SERVER|DEFAULT_FFMPEG) = [^\r\n]+',
            rb'\1 = ""',
            data,
        )
    return data


def build(version: str, output_dir: Path, *, oneclick: bool = False,
          installer_kit: Path = INSTALLER_KIT) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = f"Sentient Cyrodiil-{version}-One-Click.zip" if oneclick else f"Sentient Cyrodiil-{version}-Nexus.zip"
    archive = output_dir / filename
    source_files = _source_files()
    readme_name = "README_ONE_CLICK.txt" if oneclick else "README_NEXUS.txt"
    readme = (ROOT / readme_name).read_text(encoding="utf-8") if oneclick else README
    notes = (ROOT / "RELEASE_NOTES.txt").read_text(encoding="utf-8")
    fomod = FOMOD
    if oneclick:
        flat_kit = (installer_kit / "Install Sentient.cmd").is_file()
        use_root = (installer_kit == INSTALLER_KIT)
        for name, source in INSTALLER_FILES.items():
            chosen = ROOT / name if (use_root and name != RUNTIME and (ROOT / name).is_file()) else installer_kit / (name if flat_kit else source)
            source_files.append((chosen, name))
        document = ET.fromstring(FOMOD)
        files = document.find(".//files")
        ET.SubElement(files, "folder", source="runtime", destination="runtime", priority="0")
        for name in (*INSTALLER_FILES, readme_name, "RELEASE_NOTES.txt", "VERSION.txt", "release_manifest.json"):
            if name != RUNTIME:
                ET.SubElement(files, "file", source=name, destination=name, priority="0")
        ET.indent(document, space="  ")
        fomod = ET.tostring(document, encoding="unicode", xml_declaration=True)
    missing = [str(src) for src, arc in source_files
               if arc != "Data/OBSE/Plugins/OblivionAIChat.ini" and not src.is_file()]
    if missing:
        raise FileNotFoundError("Missing required release files:\n" + "\n".join(missing))

    manifest = [arc for _, arc in source_files] + [
        readme_name, "RELEASE_NOTES.txt", "VERSION.txt", "fomod/ModuleConfig.xml", "release_manifest.json",
    ]
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        _write_text(zf, readme_name, readme)
        _write_text(zf, "RELEASE_NOTES.txt", notes)
        _write_text(zf, "VERSION.txt", f"Sentient Cyrodiil {version}\n")
        _write_text(zf, "fomod/ModuleConfig.xml", fomod)
        _write_text(zf, "release_manifest.json", json.dumps({"format": 1, "version": version, "files": manifest}, indent=2) + "\n")
        for source, arcname in source_files:
            if arcname == "Data/OBSE/Plugins/OblivionAIChat.ini":
                _write_text(zf, arcname, RELEASE_INI)
            elif arcname == RUNTIME:
                zf.write(source, arcname, compress_type=zipfile.ZIP_STORED)
            else:
                data = _public_source(source, arcname)
                if arcname.endswith(".cmd"):
                    data = re.sub(rb"(?i) -ExecutionPolicy Bypass\b", b"", data)
                zf.writestr(arcname, data)

    return archive


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--edition", choices=("nexus", "oneclick", "both"), default="nexus")
    parser.add_argument("--installer-kit", type=Path, default=INSTALLER_KIT)
    args = parser.parse_args()
    for oneclick in {"nexus": (False,), "oneclick": (True,), "both": (False, True)}[args.edition]:
        archive = build(args.version, args.output_dir.resolve(), oneclick=oneclick, installer_kit=args.installer_kit)
        print(f"Built {archive} ({archive.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
