# Sentient Oblivion

Sentient adds voiced NPC conversations and save-linked memory to **The Elder Scrolls IV: Oblivion**. Start a focused conversation, listen to NPCs talk among themselves, or use the local Control Panel to browse the live map and Memory Journal.

## Install

1. Install xOBSE for classic Oblivion 1.2.0416. Follow its launch instructions for your game edition and mod manager. [xOBSE installation guide](https://github.com/llde/xOBSE#installation)
2. Get the One-Click ZIP from [GitHub Releases](https://github.com/Booska9185/Sentient-Oblivion/releases). Install it with Mod Organizer 2 or Vortex, or extract it to a new folder. Enable `OblivionAIChat.esp` in your load order.
3. Run `Install Sentient.cmd` and select the directory containing `Oblivion.exe`. Use the Play Sentient Oblivion shortcut or your regular MO2 launch entry after setup. See `README_ONE_CLICK.txt` inside the archive for mod manager and manual install details.

The One-Click installer includes Python 3.12.10. The default model runs locally through LM Studio on port 1234. Microphone transcription and generated voices use separately configured local Whisper and compatible voice-clone services. Generated speech also needs FFmpeg or LAME. If you choose a cloud model, conversations are sent to that provider.

| Control | Action |
| --- | --- |
| **K** | Start or end a focused conversation |
| **V** | Toggle the open mic |
| **L** | Toggle Listen In |
| **O** | Describe the scene |
| **Y / N** | Accept or decline an NPC offer |

Open the Control Panel at `http://127.0.0.1:17814`. You can enable gameplay actions there.

## Build from source

Use Python 3.11 or 3.12, the Visual Studio C++ v143 toolset with Win32 support, and the Windows SDK. Check out xOBSE under `tools/xOBSE`. The staged plugin build uses xOBSE commit `99930e168e73843f412dcd3fdfae8a04f4d3bbad`.

```powershell
git clone --recurse-submodules https://github.com/llde/xOBSE.git tools/xOBSE
git -C tools/xOBSE checkout 99930e168e73843f412dcd3fdfae8a04f4d3bbad
git -C tools/xOBSE submodule update --init --recursive
py -3.11 tools/build_oblivion_ai_esp.py
msbuild plugin/OblivionAIChat.vcxproj /t:Build /p:Configuration=Release /p:Platform=Win32 /p:PlatformToolset=v143
py -3.11 tools/build_public_release.py
py -3.11 tools/check_public_release.py public-release/OblivionAIChat-1.0.0-rc.6-Nexus.zip
```

The installer source is in `installer/`. To rebuild the GitHub archive, put the published ZIP's inner `sentient-python-3.12.10.zip` in `installer/runtime/` and pass `--edition oneclick --installer-kit installer` to the release builder.

Sentient builds its book cache from the player's installed game master. The repository includes the bridge, native plugin source, ESP generator, and curated and derived lore indexes.
