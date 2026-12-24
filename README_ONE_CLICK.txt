Sentient Cyrodiil 2.3 (Oblivion) | One-Click install

1. Install xOBSE for classic Oblivion 1.2.0416 (https://github.com/llde/xOBSE).
2. Install the ZIP with Mod Organizer 2 or Vortex and enable OblivionAIChat.esp.
   In MO2, right-click the enabled mod and choose Open in Explorer. In Vortex,
   deploy first. For a manual install, extract the archive to its own folder.
3. Run Install Sentient.cmd and choose the folder containing Oblivion.exe.
   The installer unpacks its own Python 3.12.10 into %LOCALAPPDATA%\Sentient.
   The setup options can install microphone packages and prepare a local
   LM Studio model. Skip those steps if you already have them set up.
4. Start the game with the Play Sentient Oblivion desktop shortcut or
   Play Sentient.cmd. If you use Sentient Startup in MO2, restart MO2 after
   setup and launch through your usual xOBSE entry.

The Control Panel opens at http://127.0.0.1:17814. Press K for focused
conversation, V for the open mic, L for Listen In, and O to describe the scene.
Gameplay actions can be enabled in the Control Panel.

Optional voice
- Microphone transcription needs a compatible Whisper server, by default
  at http://127.0.0.1:8080/inference.
- Generated speech needs a compatible voice-clone server, by default at
  http://127.0.0.1:8021. Set Voice.FFmpegPath in OblivionAIChat.ini to your
  ffmpeg.exe or put lame.exe beside Oblivion.exe.

The default model endpoint is local. If you select a cloud provider,
conversation data is sent to that provider. The mod generates dialogue
and optional voice during play.
