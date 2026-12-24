"""Oblivion's installation and launch paths, shared by its two entry points."""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import sentient_oneclick as oc

PACKAGE_ROOT = Path(__file__).resolve().parent
CFG = oc.GAMES["oblivion"]
INI = Path("Data/OBSE/Plugins/OblivionAIChat.ini")
FLAT_INI = Path(*INI.parts[1:])
LAUNCH_FILES = ("sentient_oneclick.py", "sentient_mo2.py", "sentient_mo2_start.py", "sentient_oblivion_install.py", CFG["launcher"], "release_manifest.json")


def default_game_root() -> Path:
    for folder in (PACKAGE_ROOT, *PACKAGE_ROOT.parents):
        if (folder / CFG["exe"]).is_file():
            return folder
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        if base := os.environ.get(var):
            for rel in ("Steam/steamapps/common/Oblivion", "GOG Galaxy/Games/Oblivion"):
                folder = Path(base) / rel
                if (folder / CFG["exe"]).is_file():
                    return folder
    try:
        game_root, _ = read_install()
        if (game_root / CFG["exe"]).is_file():
            return game_root
    except RuntimeError:
        pass
    return PACKAGE_ROOT


def install_state() -> Path:
    return oc.runtime_dir().parent / "oblivion-launcher.json"


def read_install() -> tuple[Path, Path]:
    state_path = PACKAGE_ROOT / ".sentient_oblivion_launcher.json"
    if not state_path.is_file():
        state_path = install_state()
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        game_root = Path(state["game_root"])
        package_root = Path(state["package_root"])
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError("Run Install Sentient.cmd or sentient_oblivion_setup.pyw and select your Oblivion folder first.") from None
    return game_root, package_root


def copy_file(source: Path, destination: Path) -> None:
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def copy_manual_payload(game_root: Path) -> None:
    manifest = json.loads((PACKAGE_ROOT / "release_manifest.json").read_text(encoding="utf-8"))
    for name in manifest["files"]:
        relative = Path(name)
        if not relative.parts or relative.parts[0] != "Data" or relative.drive or ".." in relative.parts:
            continue
        target = game_root / relative
        if relative == INI and target.is_file():
            continue
        copy_file(PACKAGE_ROOT / relative, target)


def virtual_ini(package_root: Path, mo2: dict | None) -> Path | None:
    if mo2 and package_root.parent.resolve() == mo2["mods"].resolve():
        path = package_root / FLAT_INI
        if path.is_file():
            return path
        raise RuntimeError("OblivionAIChat.ini is missing from the MO2 mod. Reinstall the archive in MO2, "
                           "enable the mod, and run Install Sentient.cmd or sentient_oblivion_setup.pyw from its folder.")
    return None


def update_ini(ini_path: Path, section: str, key: str, value: str) -> None:
    """Change one setting while retaining comments and other player settings."""
    with ini_path.open(encoding="utf-8-sig", newline="") as source:
        original = source.read()
    newline = "\r\n" if "\r\n" in original else "\n"
    headers = list(re.finditer(r"(?m)^[ \t]*\[([^]\r\n]+)\][^\r\n]*", original))
    match = next(((i, header) for i, header in enumerate(headers)
                  if header.group(1).strip().casefold() == section.casefold()), None)
    setting = f"{key}={value}"
    if match is None:
        edited = original + ("" if original.endswith(newline) else newline)
        edited += f"{newline}[{section}]{newline}{setting}{newline}"
    else:
        index, header = match
        end = headers[index + 1].start() if index + 1 < len(headers) else len(original)
        body = original[header.end():end]
        pattern = re.compile(rf"(?im)^[ \t]*{re.escape(key)}[ \t]*[=:][^\r\n]*")
        if pattern.search(body):
            body = pattern.sub(lambda _: setting, body)
        else:
            body = newline + setting + (body or newline)
        edited = original[:header.end()] + body + original[end:]
    if edited != original:
        # Vortex's deployed file may be a hard link to its staging directory.
        with ini_path.open("w", encoding="utf-8", newline="") as target:
            target.write(edited)


def update_python(ini_path: Path, python: Path) -> None:
    update_ini(ini_path, "Bridge", "PythonExecutable", str(python))


def _write_json_atomic(path: Path, data: dict) -> None:
    payload = json.dumps(data) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as pending:
        pending.write(payload)
    try:
        Path(pending.name).replace(path)
    finally:
        Path(pending.name).unlink(missing_ok=True)


def save_install(game_root: Path, python: Path | None = None) -> None:
    install_payload = {"game_root": str(game_root), "package_root": str(PACKAGE_ROOT)}
    for state in (game_root / ".sentient_oblivion_launcher.json", install_state()):
        _write_json_atomic(state, install_payload)
    if python is not None:
        _write_json_atomic(game_root / ".sentient_mo2.json", {"python": str(python)})


def launch_config(game_root: Path, mo2: dict | None) -> dict:
    if not (game_root / CFG["exe"]).is_file():
        raise RuntimeError("Select the folder that contains Oblivion.exe.")
    if not (game_root / "obse_1_2_416.dll").is_file():
        raise RuntimeError("Install OBSE or xOBSE for Oblivion 1.2.0416 before starting the game.")
    has_loader = (game_root / CFG["loader"]).is_file()
    has_steam_hook = (game_root / "obse_steam_loader.dll").is_file()
    if not has_loader and not has_steam_hook:
        raise RuntimeError("OBSE is missing obse_loader.exe or the Steam hook obse_steam_loader.dll.")
    if has_steam_hook and (not has_loader or "steamapps" in {p.casefold() for p in game_root.parts}):
        steam_target = dict(CFG, loader=CFG["exe"])
        if mo2 and has_loader and not oc.mo2_title(mo2, steam_target["loader"]) and oc.mo2_title(mo2, CFG["loader"]):
            return CFG
        return steam_target
    return CFG


def install(game_root: Path, audio: bool, ai: bool, log: oc.Log) -> str:
    if not (game_root / CFG["exe"]).is_file():
        raise RuntimeError("Select the folder that contains Oblivion.exe.")
    python = oc.unpack_runtime(PACKAGE_ROOT, log) or oc.active_python(windowed=False)
    if python is None:
        raise RuntimeError("Could not find Python 3.10+. Install Python from python.org or use the GitHub One-Click bundle.")
    mo2 = oc.find_mo2(game_root, PACKAGE_ROOT)
    mo2_ini = virtual_ini(PACKAGE_ROOT, mo2)
    ini = mo2_ini or game_root / INI
    if mo2_ini is None and (PACKAGE_ROOT / INI).is_file():
        log("Copying Sentient's mod files...")
        copy_manual_payload(game_root)
    if not ini.is_file():
        raise RuntimeError("OblivionAIChat.ini is missing. Deploy the mod in Vortex or run setup from a fresh "
                           "extraction of the release ZIP.")
    if not mo2_ini:
        for name in (CFG["dll"], "Data/" + CFG["esp"], "Data/oblivion_bridge_server.py"):
            if not (game_root / name).is_file():
                raise RuntimeError(f"{name} is missing. Deploy the complete mod before running setup.")
    update_python(ini, python)
    if audio:
        log("Installing audio support into Python...")
        oc.pip_install(python, ["numpy", "sounddevice"], log)
    if ai:
        log("Preparing the local AI model...")
        oc.install_ai(game_root, log, oblivion_ini=ini)
    for name in LAUNCH_FILES:
        copy_file(PACKAGE_ROOT / name, game_root / name)
    save_install(game_root, python)
    oc.play_shortcut(CFG, game_root)
    try:
        if oc.install_mo2_startup(game_root, PACKAGE_ROOT, log):
            update_ini(ini, "LocalModel", "AutoStart", "0")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log(f"MO2 startup setup: {exc}")
    try:
        cfg = launch_config(game_root, mo2)
    except RuntimeError as exc:
        problems = [str(exc)]
    else:
        problems = oc.install_checks(cfg, game_root, PACKAGE_ROOT)
    message = "The Play Sentient Oblivion shortcut is on your desktop."
    return "\n".join([message, *problems])


def play(log: oc.Log) -> str:
    game_root, package_root = read_install()
    mo2 = oc.find_mo2(game_root, package_root)
    cfg = launch_config(game_root, mo2)
    problems = oc.install_checks(cfg, game_root, package_root)
    if problems:
        raise RuntimeError("\n".join(problems))
    ini = virtual_ini(package_root, mo2) or game_root / INI
    if not ini.is_file():
        raise RuntimeError("OblivionAIChat.ini was not found. Run Install Sentient.cmd or sentient_oblivion_setup.pyw again.")
    python = oc.runtime_python(windowed=False) or oc.active_python(windowed=False)
    if python is None:
        raise RuntimeError("Python was not found. Install Python 3.10+ or run Install Sentient.cmd again.")
    update_python(ini, python)
    log("Starting the AI model...")
    oc.ensure_ai_running(game_root, log, oblivion_ini=ini)
    # The OBSE plugin starts and owns the Python bridge and voice process.
    return oc.launch_game(cfg, game_root, package_root)


def run_worker(window, operation, progress, finished) -> None:
    messages = queue.SimpleQueue()

    def work() -> None:
        try:
            result = operation(lambda message: messages.put(("progress", message)))
        except Exception as exc:
            messages.put(("error", str(exc)))
        else:
            messages.put(("done", result))

    def poll() -> None:
        while True:
            try:
                kind, message = messages.get_nowait()
            except queue.Empty:
                window.after(100, poll)
                return
            if kind == "progress":
                progress(message)
            else:
                finished(message, kind == "error")
                return

    threading.Thread(target=work, daemon=True).start()
    window.after(100, poll)
