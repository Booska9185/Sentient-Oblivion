"""Small, dependency-free bridge configuration.

The local model is the default backend (`google/gemma-4-e2b` at `127.0.0.1:1234/v1`);
Gemini is an explicit opt-in. Hearing, scene, voice, hotkey, and Web Control
Panel tuning live in OblivionAIChat.ini (or `plugin/build/OblivionAIChat.ini`
while staged out of game).
"""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _bool(raw: str, default: bool = True) -> bool:
    clean = str(raw or "").strip().lower()
    if not clean:
        return default
    return clean not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class SceneSettings:
    """Hearing, awareness and scene rules from notes/OPEN_MIC_DESIGN.md.

    Distances are game units (about 70 per metre). Voice radii apply indoors and
    double outdoors, mirroring fSneakMaxDistance; no line of sight halves them.
    """

    whisper_units: float = 150.0
    normal_units: float = 550.0
    raised_units: float = 1000.0
    shout_units: float = 1800.0
    outdoor_multiplier: float = 1.25
    no_sight_multiplier: float = 0.5
    voices_band: float = 1.4
    max_hearers: int = 6
    max_speakers: int = 2
    max_sentences: int = 4
    combat_sentences: int = 1
    sentence_chars: int = 130
    recently_detected_seconds: float = 30.0
    wary_seconds: float = 60.0
    last_speaker_seconds: float = 20.0
    facing_degrees: float = 30.0
    chime_in_seconds: float = 60.0
    leave_seconds: float = 3.0
    scene_idle_seconds: float = 30.0
    radiant: bool = True
    ambient_barks: bool = True
    radiant_min_seconds: float = 20.0
    radiant_max_seconds: float = 30.0
    bark_min_seconds: float = 90.0
    bark_max_seconds: float = 180.0
    radiant_units: float = 500.0
    radiant_separation_units: float = 800.0
    radiant_max_actors: int = 5
    # NPCs farther than this from the scene's anchor walk over first (StartConversation); talk starts when all are
    # within it, or after radiant_gather_seconds with whoever made it.
    # 300 froze a walker ~4 m short, mid-walk (live 2026-11-30 23:56: "Fathis didn't come over"); ~2 m reads as
    # standing together.
    radiant_meet_units: float = 150.0
    # How far away (from the first speaker, who must be within the player's earshot) others can be recruited.
    radiant_recruit_units: float = 1100.0
    radiant_gather_seconds: float = 25.0
    # Vanilla ambient chatter (random NPC conversations, idle and detection comments) stays silenced this long after
    # an AI scene ends; quest dialogue is never affected.
    vanilla_quiet_after_seconds: float = 30.0
    radiant_lines: int = 6
    npc_cooldown_seconds: float = 90.0
    pair_cooldown_seconds: float = 180.0
    player_quiet_seconds: float = 20.0
    address_player_units: float = 400.0
    player_first_token_seconds: float = 20.0
    player_total_seconds: float = 45.0
    radiant_total_seconds: float = 30.0

    def radius(self, loudness: str) -> float:
        return {
            "whisper": self.whisper_units,
            "raised": self.raised_units,
            "shout": self.shout_units,
        }.get(loudness, self.normal_units)


@dataclass(frozen=True)
class HotkeySettings:
    """Default unbound Oblivion hotkeys (matching familiar K/V/L/O/Y/N layout)."""

    talk: str = "K"
    mic: str = "V"
    listen: str = "L"
    describe: str = "O"
    accept: str = "Y"
    decline: str = "N"


@dataclass(frozen=True)
class BridgeConfig:
    root: Path = field(default_factory=lambda: Path(os.environ.get("SENTIENT_GAME_ROOT", str(Path(__file__).resolve().parents[2]))).resolve())
    host: str = "127.0.0.1"
    port: int = 17813
    web_panel_enabled: bool = True
    web_panel_port: int = 17814
    auto_open_browser: bool = True
    show_console: bool = True
    backend: str = "local"
    model: str = "google/gemma-4-e2b"
    openai_base_url: str = "http://127.0.0.1:1234/v1"
    openai_api_key: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    memory_dir: Path | None = None
    prompt_path: Path | None = None
    log_path: Path | None = None
    world_knowledge_path: Path | None = None
    max_history: int = 12
    voice_enabled: bool = True
    mic_enabled: bool = True
    clone_server_url: str = "http://127.0.0.1:8021"
    stt_url: str = "http://127.0.0.1:8080/inference"
    voice_profile_male: str = "ob_imperial_m"
    voice_profile_female: str = "ob_imperial_f"
    actions_enabled: bool = False
    debug: bool = False
    scene: SceneSettings = field(default_factory=SceneSettings)
    hotkeys: HotkeySettings = field(default_factory=HotkeySettings)

    @staticmethod
    def ini_candidates(game_root: Path) -> list[Path]:
        return [
            game_root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat.ini",
            game_root / "plugin" / "build" / "OblivionAIChat.ini",
        ]

    @classmethod
    def from_root(cls, root: Path | str | None = None) -> "BridgeConfig":
        game_root = (
            Path(root or os.environ.get("OBLIVION_ROOT", "")).resolve()
            if root or os.environ.get("OBLIVION_ROOT")
            else cls().root
        )
        ini = configparser.ConfigParser(interpolation=None)
        for candidate in cls.ini_candidates(game_root):
            if candidate.is_file():
                ini.read(candidate, encoding="utf-8")
                break

        def setting(env_name: str, section: str, key: str, default: str) -> str:
            return _env(env_name, ini.get(section, key, fallback="").strip() or default)

        def scene_value(key: str, default: object) -> str:
            return ini.get("Scene", key, fallback="").strip() or str(default)

        plugin_dir = game_root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat"
        base = SceneSettings()
        scene = SceneSettings(
            whisper_units=float(scene_value("WhisperUnits", base.whisper_units)),
            normal_units=float(scene_value("NormalUnits", base.normal_units)),
            raised_units=float(scene_value("RaisedUnits", base.raised_units)),
            shout_units=float(scene_value("ShoutUnits", base.shout_units)),
            outdoor_multiplier=float(scene_value("OutdoorMultiplier", base.outdoor_multiplier)),
            radiant=_bool(scene_value("Radiant", "1"), base.radiant),
            ambient_barks=_bool(scene_value("AmbientBarks", "1"), base.ambient_barks),
            radiant_min_seconds=float(scene_value("RadiantMinSeconds", base.radiant_min_seconds)),
            radiant_max_seconds=float(scene_value("RadiantMaxSeconds", base.radiant_max_seconds)),
            radiant_max_actors=max(2, min(5, int(scene_value("RadiantMaxActors", base.radiant_max_actors)))),
            radiant_gather_seconds=max(5.0, float(scene_value("RadiantGatherSeconds", base.radiant_gather_seconds))),
            npc_cooldown_seconds=max(0.0, float(scene_value("RadiantNpcCooldownSeconds", base.npc_cooldown_seconds))),
            pair_cooldown_seconds=max(0.0, float(scene_value("RadiantPairCooldownSeconds", base.pair_cooldown_seconds))),
        )
        hotkeys = HotkeySettings(
            talk=setting("OBLIVION_HOTKEY_TALK", "Hotkeys", "Talk", "K")[:1].upper() or "K",
            mic=setting("OBLIVION_HOTKEY_MIC", "Voice", "Hotkey", "V")[:1].upper() or "V",
            listen=setting("OBLIVION_HOTKEY_LISTEN", "Hotkeys", "Listen", "L")[:1].upper() or "L",
            describe=setting("OBLIVION_HOTKEY_DESCRIBE", "Hotkeys", "Describe", "O")[:1].upper() or "O",
            accept=setting("OBLIVION_HOTKEY_ACCEPT", "Hotkeys", "Accept", "Y")[:1].upper() or "Y",
            decline=setting("OBLIVION_HOTKEY_DECLINE", "Hotkeys", "Decline", "N")[:1].upper() or "N",
        )
        return cls(
            root=game_root,
            host=setting("OBLIVION_BRIDGE_HOST", "Bridge", "Host", "127.0.0.1"),
            port=int(setting("OBLIVION_BRIDGE_PORT", "Bridge", "Port", "17813")),
            web_panel_enabled=_bool(setting("OBLIVION_WEB_PANEL", "Bridge", "WebPanel", "1"), True),
            web_panel_port=int(setting("OBLIVION_WEB_PANEL_PORT", "Bridge", "WebPanelPort", "17814")),
            auto_open_browser=_bool(setting("OBLIVION_AUTO_OPEN_BROWSER", "Bridge", "AutoOpenBrowser", "1"), True),
            show_console=_bool(setting("OBLIVION_SHOW_CONSOLE", "Bridge", "ShowConsole", "1"), True),
            backend=setting("OBLIVION_BACKEND", "Model", "Backend", "local").lower(),
            model=setting("OBLIVION_MODEL", "Model", "Model", "google/gemma-4-e2b"),
            openai_base_url=setting("OBLIVION_OPENAI_BASE_URL", "Model", "OpenAIBaseURL", "http://127.0.0.1:1234/v1"),
            openai_api_key=setting("OBLIVION_OPENAI_API_KEY", "Model", "OpenAIAPIKey", ""),
            gemini_api_key=setting("OBLIVION_GEMINI_API_KEY", "Model", "GeminiAPIKey", ""),
            gemini_model=setting("OBLIVION_GEMINI_MODEL", "Model", "GeminiModel", "gemini-2.5-flash"),
            memory_dir=Path(_env("OBLIVION_MEMORY_DIR", str(plugin_dir / "Memories"))),
            prompt_path=Path(_env("OBLIVION_PROMPT_FILE", str(game_root / "Data" / "notes" / "oblivion_ai_prompt.txt"))),
            log_path=Path(setting("OBLIVION_BRIDGE_LOG", "Bridge", "Log", str(plugin_dir / "bridge.log"))),
            world_knowledge_path=Path(_env("OBLIVION_WORLD_KNOWLEDGE", str(plugin_dir / "world_knowledge.txt"))),
            max_history=int(setting("OBLIVION_MAX_HISTORY", "Memory", "MaxHistory", "12")),
            voice_enabled=_bool(setting("OBLIVION_VOICE_ENABLED", "Voice", "Enabled", "1"), True),
            mic_enabled=_bool(setting("OBLIVION_MIC_ENABLED", "Voice", "MicEnabled", "1"), True),
            clone_server_url=setting("OBLIVION_CLONE_SERVER_URL", "Voice", "CloneServerURL", "http://127.0.0.1:8021"),
            stt_url=setting("OBLIVION_STT_URL", "Voice", "STTURL", "http://127.0.0.1:8080/inference"),
            voice_profile_male=setting("OBLIVION_VOICE_MALE", "Voice", "MaleProfile", "ob_imperial_m"),
            voice_profile_female=setting("OBLIVION_VOICE_FEMALE", "Voice", "FemaleProfile", "ob_imperial_f"),
            actions_enabled=_bool(setting("OBLIVION_ACTIONS_ENABLED", "Actions", "Enabled", "0"), False),
            debug=_bool(setting("OBLIVION_DEBUG", "Bridge", "Debug", "0"), False),
            scene=scene,
            hotkeys=hotkeys,
        )
