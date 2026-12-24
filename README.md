# Sentient Cyrodiil 2.3

Sentient adds living, voiced NPC conversations, `[O]` player voice & 3rd-person lip-sync, save-linked SQLite memory timelines, and a Live 3D Map & Control Panel to **The Elder Scrolls IV: Oblivion** (classic `1.2.0416` with `OBSE` / `xOBSE`).

> **Base-game-only support:** `OblivionAIChat.esp` requires **only `Oblivion.esm`**. Shivering Isles, Knights of the Nine, and other DLCs/mods are automatically detected and integrated when installed.

## Version 2.3

- Grounded Direct, Auto Talk, Listen and Bark with verified actors and recipient roles.
- Six-turn cloud conversation batches, stronger scene and room eligibility, and action validation.
- Native save-linked NPC memories retain the earlier branch and exclude abandoned future dialogue.
- Actual native HUD playback, save/reload, and clean package installation verified. Cloud tested; local model quality and arbitrary mod combinations vary. Hidden QA diagnostic tools are not included.

## Version 2.2

- The local 3D map uses the land height samples and sharper ground detail, with terrain color kept crisp across neighboring samples.
- Oblivion tree records now draw the game’s original alpha-cutout billboard textures at their placed sizes and positions.
- Building and object surfaces retain their game textures through the map renderer.

## Install

1. Install **OBSE / xOBSE** for classic Oblivion `1.2.0416` ([xOBSE installation guide](https://github.com/llde/xOBSE#installation)).
2. Download either release ZIP from [GitHub Releases](https://github.com/Booska9185/Sentient-Oblivion/releases):
   - **`Sentient Cyrodiil-2.3-One-Click.zip`** (Windows automated installer with private Python 3.12.10 runtime and automatic MO2 Startup setup) — install with Mod Organizer 2 or Vortex, or extract to a folder and run `Install Sentient.cmd`.
   - **`Sentient Cyrodiil-2.3-Nexus.zip`** (clean FOMOD / MO2 / Vortex mod archive with no batch launchers or bundled runtime).
3. Enable `OblivionAIChat.esp` in your load order and launch through your OBSE / xOBSE entry (or the `Play Sentient Oblivion` desktop shortcut).

The default AI backend runs locally through LM Studio on port `1234` (`google/gemma-4-12b-qat`). Cloud providers (e.g. Gemini) are opt-in only. Microphone transcription (`http://127.0.0.1:8080/inference`) and generated NPC/player voices (`http://127.0.0.1:8021`) use separately configured local Whisper and voice-clone services alongside FFmpeg or LAME.

| Control | Action |
| --- | --- |
| **K** | Start or end a focused conversation |
| **V** | Toggle the hands-free open mic |
| **L** | Toggle Listen In & radiant NPC conversations |
| **O** | Speak an in-character line aloud as your player character |
| **Y / N** | Accept or decline an NPC offer |

Open the local Control Panel & Live 3D Map at `http://127.0.0.1:17814`. Gameplay actions can be enabled in the Control Panel.

**Community & Support Discord:** https://discord.gg/ahYdDkcdZ5

## Build from source

Use Python 3.11 or 3.12, the Visual Studio C++ v143/v145 toolset with Win32 support, and the Windows SDK. Check out `xOBSE` under `tools/xOBSE` (commit `99930e168e73843f412dcd3fdfae8a04f4d3bbad`).

```powershell
git clone --recurse-submodules https://github.com/llde/xOBSE.git tools/xOBSE
git -C tools/xOBSE checkout 99930e168e73843f412dcd3fdfae8a04f4d3bbad
git -C tools/xOBSE submodule update --init --recursive
py -3.11 tools/build_oblivion_ai_esp.py
msbuild plugin/OblivionAIChat.vcxproj /t:Build /p:Configuration=Release /p:Platform=Win32
py -3.11 tools/build_public_release.py --version 2.3 --edition both
py -3.11 tools/check_public_release.py "public-release/Sentient Cyrodiil-2.3-Nexus.zip"
```

Installer sources live in `installer/`. To rebuild the One-Click bundle, place `sentient-python-3.12.10.zip` in `installer/runtime/` and pass `--edition oneclick --installer-kit installer` to `tools/build_public_release.py`.

Sentient builds its book cache at runtime from the player's installed game masters. This repository contains the bridge, C++ OBSE plugin source, ESP generator, curated/derived metadata indexes, and unit tests.
