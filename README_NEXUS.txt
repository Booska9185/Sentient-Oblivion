Sentient Cyrodiil 2.2 (for classic Oblivion)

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
