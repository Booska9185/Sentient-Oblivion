"""One-click install and play for the Sentient mods (shared by every game's setup and launcher window).

* Python: Sentient ships its own official Python 3.12 (python.org files, signed by the Python Software Foundation)
  as runtime/sentient-python-3.12.10.zip. "Install Sentient.cmd" unpacks it once into
  %LOCALAPPDATA%\\Sentient\\python-3.12.10 (shared by every Sentient game). Nothing is added to PATH, nothing is
  registered with Windows, and a Python the player already has is never touched.
* AI: installs LM Studio with winget (which checks the installer's hash), downloads the model with LM Studio's own
  `lms` tool, and before play starts LM Studio's server and loads the model.
* Game: starts the game through Mod Organizer 2 when MO2 manages it (so MO2's mods are loaded), otherwise through
  the script extender's loader in the game folder.

Standard library only; runs on any Python 3.9+.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile
from pathlib import Path
from typing import Callable, Optional

Log = Callable[[str], None]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
PY_VERSION = "3.12.10"
RUNTIME_ZIP = Path("runtime") / f"sentient-python-{PY_VERSION}.zip"
PY_FLAGS = ["-E", "-s"]   # ignore PYTHONPATH/PYTHONHOME and the player's user site-packages

GAMES = {
    "newvegas": {"title": "Sentient Vegas", "game": "Fallout: New Vegas", "exe": "FalloutNV.exe",
                 "loader": "nvse_loader.exe", "extender": "xNVSE", "esp": "Sentient.esp",
                 "dll": "Data/NVSE/Plugins/FalloutNVAIChat.dll",
                 "setup": "sentient_newvegas_setup.pyw", "launcher": "sentient_newvegas_launcher.pyw"},
    "fallout3": {"title": "Sentient DC", "game": "Fallout 3", "exe": "Fallout3.exe",
                 "loader": "fose_loader.exe", "extender": "FOSE", "esp": "Sentient.esp",
                 "dll": "Data/FOSE/Plugins/Fallout3AIChat.dll",
                 "setup": "sentient_fallout3_setup.pyw", "launcher": "sentient_fallout3_launcher.pyw"},
    "skyrimse": {"title": "Sentient Skyrim SE", "game": "Skyrim Special Edition", "exe": "SkyrimSE.exe",
                 "loader": "skse64_loader.exe", "extender": "SKSE64", "esp": "Sentient.esp",
                 "dll": "Data/SKSE/Plugins/SkyrimSEAIChat.dll",
                 "setup": "sentient_skyrimse_setup.pyw", "launcher": "sentient_skyrimse_launcher.pyw"},
    "skyrimle": {"title": "Sentient Skyrim LE", "game": "Skyrim", "exe": "TESV.exe",
                 "loader": "skse_loader.exe", "extender": "SKSE", "esp": "Sentient.esp",
                 "dll": "Data/SKSE/Plugins/SkyrimLEAIChat.dll",
                 "setup": "sentient_skyrimle_setup.pyw", "launcher": "sentient_skyrimle_launcher.pyw"},
    "fallout4": {"title": "Sentient Fallout 4", "game": "Fallout 4", "exe": "Fallout4.exe",
                 "loader": "f4se_loader.exe", "extender": "F4SE", "esp": "Sentient.esp",
                 "dll": "Data/F4SE/Plugins/Fallout4AIChat.dll",
                 "setup": "sentient_fallout4_setup.pyw", "launcher": "sentient_fallout4_launcher.pyw"},
    "oblivion": {"title": "Sentient Oblivion", "game": "Oblivion", "exe": "Oblivion.exe",
                 "loader": "obse_loader.exe", "extender": "OBSE/xOBSE", "esp": "OblivionAIChat.esp",
                 "dll": "Data/OBSE/Plugins/OblivionAIChat.dll",
                 "setup": "sentient_oblivion_setup.pyw", "launcher": "sentient_oblivion_launcher.pyw",
                 "archive_name": "Sentient Oblivion-{version}-Nexus.zip"},
    "morrowind": {"title": "Sentient Morrowind", "game": "Morrowind", "exe": "Morrowind.exe",
                  "setup": "sentient_morrowind_setup.pyw", "launcher": "sentient_morrowind_launcher.pyw",
                  "archive_name": "Sentient_Morrowind_Public_Release {version}.zip"},
}


# ----------------------------------------------------------------------------------------------- the private Python
def runtime_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Sentient" / f"python-{PY_VERSION}"


def runtime_python(windowed: bool = False) -> Optional[Path]:
    exe = runtime_dir() / ("pythonw.exe" if windowed else "python.exe")
    return exe if exe.is_file() else None


def unpack_runtime(package_root: Path, log: Log) -> Optional[Path]:
    """Unpack the bundled Python if it is not there yet (the .cmd files normally did this already)."""
    if runtime_python():
        return runtime_python()
    archive = package_root / RUNTIME_ZIP
    if not archive.is_file():
        return None
    target = runtime_dir()
    log(f"Unpacking Sentient's private Python {PY_VERSION} ...")
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            parts = Path(member.filename).parts
            if member.is_dir() or not parts or ".." in parts or Path(member.filename).is_absolute():
                continue
            out = target.joinpath(*parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    return runtime_python()


def using_runtime(python: str | Path) -> bool:
    try:
        return Path(python).resolve().parent == runtime_dir().resolve()
    except OSError:
        return False


def python_flags(python: str | Path) -> list[str]:
    """Keep -s only for Sentient's isolated runtime so user-site packages work on system Python."""
    return ["-E", "-s"] if using_runtime(python) else ["-E"]


def active_python(windowed: bool = False) -> Optional[Path]:
    """Return Sentient's private Python if unpacked, else the running/installed system Python."""
    bundled = runtime_python(windowed=windowed)
    if bundled is not None:
        return bundled
    current = Path(sys.executable) if sys.executable else None
    if current and current.is_file():
        if windowed and current.name.lower() == "python.exe":
            alt = current.with_name("pythonw.exe")
            if alt.is_file():
                return alt
        elif not windowed and current.name.lower() == "pythonw.exe":
            alt = current.with_name("python.exe")
            if alt.is_file():
                return alt
        return current
    found = shutil.which("pythonw" if windowed else "python")
    return Path(found) if found else None


def _run(cmd: list[str], timeout: Optional[float] = None, **kw) -> subprocess.CompletedProcess:
    env = dict(os.environ, NO_COLOR="1", FORCE_COLOR="0")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=CREATE_NO_WINDOW, env=env, **kw)


def ensure_pip(python: str | Path, log: Log) -> None:
    if _run([str(python), *PY_FLAGS, "-m", "pip", "--version"], 120).returncode == 0:
        return
    log("Adding pip to the private Python (offline, from Python's own copy) ...")
    result = _run([str(python), *PY_FLAGS, "-m", "ensurepip", "--default-pip"], 600)
    if result.returncode != 0:
        raise RuntimeError("pip could not be set up: " + (result.stderr or result.stdout).strip()[-300:])


def pip_install(python: str | Path, packages: list[str], log: Log) -> None:
    """Install into the private Python itself; into the user site only for a Python the player installed."""
    if using_runtime(python):
        ensure_pip(python, log)
        extra = []
    else:
        extra = ["--user"]
    result = _run([str(python), *python_flags(python), "-m", "pip", "install", "--disable-pip-version-check",
                   "--no-warn-script-location", "--upgrade", *extra, *packages], 1800)
    for line in (result.stdout + result.stderr).strip().splitlines()[-3:]:
        log("  " + line)
    if result.returncode != 0:
        raise RuntimeError("pip could not install " + ", ".join(packages) + " (see above).")


# ----------------------------------------------------------------------------------------------- LM Studio
def read_env(game_root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    env_name = ".env"
    if (game_root / "Data Files/Morrowind.esm").is_file() and not (game_root / env_name).is_file():
        env_name = ".env.txt"  # The Morrowind daemon still supports this older file name.
    for name in ("env_template.txt", env_name):
        try:
            for line in (game_root / name).read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    out[m.group(1)] = m.group(2).strip().strip('"')
        except OSError:
            pass
    return out


def local_ai(game_root: Path, *, oblivion_ini: Optional[Path] = None) -> Optional[tuple[str, str]]:
    """Return the local server URL and model, or None for a cloud backend."""
    default_url = "http://127.0.0.1:1234/v1"
    default_model = "google/gemma-4-12b-qat"
    if oblivion_ini is not None:
        import configparser
        ini = configparser.ConfigParser(interpolation=None)
        ini.read(oblivion_ini, encoding="utf-8-sig")
        backend = ini.get("Model", "Backend", fallback="local").strip().lower()
        if backend not in ("local", "lmstudio", "lm_studio", "lm-studio"):
            return None
        return (ini.get("Model", "OpenAIBaseURL", fallback="").strip() or default_url,
                ini.get("Model", "Model", fallback="").strip() or default_model)
    env = read_env(game_root)
    if (env.get("API_PROVIDER") or "local").lower() not in ("local", "lmstudio", "lm_studio", "lm-studio"):
        return None
    return env.get("LOCAL_LLM_URL") or default_url, env.get("LOCAL_LLM_MODEL") or default_model


def server_models(url: str) -> Optional[list[str]]:
    try:
        req = urllib.request.Request(url.rstrip("/") + "/models", headers={"User-Agent": "Sentient-oneclick/1.0"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        return [str(m.get("id")) for m in payload.get("data", []) if m.get("id")]
    except Exception:
        return None


def lms_exe() -> Optional[Path]:
    for candidate in (Path.home() / ".lmstudio" / "bin" / "lms.exe", shutil.which("lms")):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def lm_studio_app() -> Optional[Path]:
    roots = [os.environ.get("LOCALAPPDATA", "") + r"\Programs", os.environ.get("ProgramFiles", ""),
             os.environ.get("ProgramW6432", "")]
    for root in roots:
        exe = Path(root) / "LM Studio" / "LM Studio.exe"
        if root and exe.is_file():
            return exe
    return None


def install_lm_studio(log: Log) -> Path:
    """LM Studio and its `lms` tool, installed with winget when missing. Returns lms.exe."""
    lms = lms_exe()
    if lms:
        return lms
    app = lm_studio_app()
    if app is None:
        winget = shutil.which("winget")
        if not winget:
            raise RuntimeError("LM Studio is not installed and Windows' winget is missing. Install LM Studio from "
                               "https://lmstudio.ai (free), then press Install again.")
        log("Installing LM Studio (free) with winget; this takes a few minutes ...")
        result = _run([winget, "install", "-e", "--id", "ElementLabs.LMStudio", "--silent",
                       "--accept-package-agreements", "--accept-source-agreements"], 3600)
        app = lm_studio_app()
        if app is None:
            raise RuntimeError("winget could not install LM Studio: " + (result.stdout + result.stderr).strip()[-300:])
        log("LM Studio is installed.")
    log("Opening LM Studio once so it can finish setting itself up ...")
    subprocess.Popen([str(app)], creationflags=DETACHED, close_fds=True)
    for _ in range(180):
        time.sleep(1)
        lms = lms_exe()
        if lms:
            return lms
    raise RuntimeError("LM Studio did not finish its first start. Open LM Studio once yourself, then press Install again.")


def model_downloaded(lms: Path, model: str) -> bool:
    result = _run([str(lms), "ls", "--json"], 120)
    try:
        return any(str(m.get("modelKey", "")).lower() == model.lower() for m in json.loads(result.stdout or "[]"))
    except ValueError:
        return model.lower() in (result.stdout or "").lower()


def install_ai(game_root: Path, log: Log, *, oblivion_ini: Optional[Path] = None) -> None:
    """Setup step: LM Studio + the model this game is set to use (skipped when a cloud key is chosen)."""
    ai = local_ai(game_root, oblivion_ini=oblivion_ini)
    if ai is None:
        log("AI: a cloud model is set in .env; LM Studio is not needed.")
        return
    url, model = ai
    lms = install_lm_studio(log)
    if model_downloaded(lms, model):
        log(f"AI model {model} is already downloaded.")
        return
    log(f"Downloading the AI model {model} with LM Studio (several GB; this can take a while) ...")
    result = _run([str(lms), "get", model, "--yes"], None)
    if result.returncode != 0 or not model_downloaded(lms, model):
        raise RuntimeError(f"LM Studio could not download {model}: " + (result.stdout + result.stderr).strip()[-300:])
    log(f"AI model {model} is ready.")


def ensure_ai_running(game_root: Path, log: Log, *, oblivion_ini: Optional[Path] = None) -> None:
    """Before play: LM Studio's server is up and the model is loaded (nothing to do for a cloud key)."""
    ai = local_ai(game_root, oblivion_ini=oblivion_ini)
    if ai is None:
        return
    url, model = ai
    target = urlsplit(url)
    if target.hostname not in {"127.0.0.1", "localhost", "::1"}:
        log(f"Using the configured model server at {target.hostname}.")
        return
    models = server_models(url)
    lms = lms_exe()
    if lms is None:
        if models and model.casefold() in {entry.casefold() for entry in models}:
            return
        raise RuntimeError("LM Studio is not installed. Run Install Sentient again and keep 'AI model' ticked.")
    if models is None:
        log("Starting LM Studio's server ...")
        command = [str(lms), "server", "start", "--port", str(target.port or 1234)]
        result = _run(command, 90)
        if result.returncode and server_models(url) is None:
            app = lm_studio_app()
            if app is None:
                raise RuntimeError("LM Studio's app could not be located. Run Install Sentient again.")
            # The CLI normally starts this service itself. Direct startup also handles a stale CLI install record.
            subprocess.Popen([str(app), "--run-as-service"], cwd=app.parent, creationflags=CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(12):
                time.sleep(2)
                result = _run(command, 90)
                if result.returncode == 0 or server_models(url) is not None:
                    break
        for _ in range(45):
            if server_models(url) is not None:
                break
            time.sleep(1)
        else:
            raise RuntimeError("LM Studio's server did not start. " + (result.stderr or result.stdout).strip()[-300:])
    status = _run([str(lms), "ps", "--json"], 30)
    if status.returncode and models and model.casefold() in {entry.casefold() for entry in models}:
        log("The configured model is already served by an existing local server.")
        return
    try:
        loaded = json.loads(status.stdout or "[]")
        if isinstance(loaded, dict):
            loaded = loaded.get("models", [])
        loaded = {str(row.get("identifier") or row.get("id") or "").casefold()
                  for row in loaded if isinstance(row, dict)}
    except (TypeError, ValueError):
        loaded = set()
    if model.casefold() not in loaded:
        selector = model
        if model.casefold() == "google/gemma-4-12b-qat":
            # LM Studio may store this under the repository key published by lmstudio-community.
            inventory = _run([str(lms), "ls", "--json"], 60)
            try:
                rows = json.loads(inventory.stdout or "[]")
                if isinstance(rows, dict):
                    rows = rows.get("models", [])
                compatible = [row for row in rows if isinstance(row, dict) and row.get("modelKey")
                              and "gemma-4-12b" in str(row).casefold() and "qat" in str(row).casefold()]
                if compatible and not any(str(row["modelKey"]).casefold() == model.casefold() for row in compatible):
                    compatible.sort(key=lambda row: "q4_0" not in str(row).casefold())
                    selector = str(compatible[0].get("path") or compatible[0]["modelKey"])
            except (TypeError, ValueError):
                pass
        log(f"Loading {model} in LM Studio ...")
        result = _run([str(lms), "load", selector, "--identifier", model, "--yes"], 600)
        if result.returncode != 0:
            raise RuntimeError(f"LM Studio could not load {model}: " + (result.stdout + result.stderr).strip()[-300:])
    log("AI model is loaded.")


# ----------------------------------------------------------------------------------------------- Mod Organizer 2
def _ini_value(text: str, key: str) -> str:
    m = re.search(r"^" + re.escape(key) + r"=(.*)$", text, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if v.startswith("@ByteArray(") and v.endswith(")"):
        v = v[len("@ByteArray("):-1]
    return v.replace("\\\\", "\\")


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def _nxm_handler_dir() -> Optional[Path]:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\nxm\shell\open\command") as key:
            command = winreg.QueryValue(key, None)
        exe = re.match(r'\s*"?([^"]+?\.exe)', command or "")
        return Path(exe.group(1)).parent if exe else None
    except (OSError, ImportError):
        return None


def _running_mo2() -> Optional[Path]:
    result = _run(["powershell", "-NoProfile", "-Command",
                   "(Get-CimInstance Win32_Process -Filter \"Name='ModOrganizer.exe'\" | Select-Object -First 1).ExecutablePath"],
                  60)
    path = (result.stdout or "").strip()
    return Path(path).parent if path and Path(path).is_file() else None


def find_mo2(game_root: Path, package_root: Optional[Path] = None) -> Optional[dict]:
    """The MO2 instance managing this game folder: ini, ModOrganizer.exe, instance name, profile and mods folders."""
    candidates: list[tuple[Path, str]] = []
    local = os.environ.get("LOCALAPPDATA")
    if local and (Path(local) / "ModOrganizer").is_dir():
        candidates += [(p / "ModOrganizer.ini", p.name) for p in (Path(local) / "ModOrganizer").iterdir() if p.is_dir()]
    for parent in ([package_root, *package_root.parents] if package_root else []):
        candidates.append((parent / "ModOrganizer.ini", ""))
    candidates.append((game_root / "ModOrganizer.ini", ""))
    want = _norm(game_root)
    for ini, instance in candidates:
        try:
            text = ini.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _norm(_ini_value(text, "gamePath")) != want:
            continue
        base = Path(_ini_value(text, "base_directory") or ini.parent)

        def folder(key: str, default: str) -> Path:
            raw = _ini_value(text, key) or f"%BASE_DIR%/{default}"
            return Path(raw.replace("%BASE_DIR%", str(base)))
        exe = None
        for d in (_running_mo2(), ini.parent, _nxm_handler_dir(), *(package_root.parents if package_root else [])):
            if d and (Path(d) / "ModOrganizer.exe").is_file():
                exe = Path(d) / "ModOrganizer.exe"
                break
        profile = _ini_value(text, "selected_profile") or "Default"
        return {"ini": ini, "text": text, "instance": instance, "exe": exe,
                "mods": folder("mod_directory", "mods"), "profile": folder("profiles_directory", "profiles") / profile}
    return None


def install_mo2_startup(game_root: Path, package_root: Path, log: Log) -> bool:
    """Install the global MO2 plugin without changing any profile or executable entry."""
    instance = find_mo2(game_root, package_root)
    exe = instance["exe"] if instance else None
    if exe is None:
        possible = (_running_mo2(), _nxm_handler_dir(), *(package_root.parents))
        exe = next((folder / "ModOrganizer.exe" for folder in possible
                    if folder and (folder / "ModOrganizer.exe").is_file()), None)
    if exe is None:
        return False
    source = package_root / "sentient_mo2.py"
    target = exe.parent / "plugins/sentient_mo2.py"
    if not target.parent.is_dir():
        raise RuntimeError(f"MO2's plugins folder was not found at {target.parent}.")
    content = source.read_bytes()
    if not target.is_file() or target.read_bytes() != content:
        staged = target.with_suffix(".stage")
        staged.write_bytes(content)
        staged.replace(target)
        log("Installed Sentient Startup for MO2. Restart MO2 once to load it.")
    return True


def mo2_title(mo2: dict, loader: str) -> str:
    """The title of the MO2 executable that runs this game's script-extender loader."""
    text = mo2["text"].split("[customExecutables]", 1)[-1].split("\n[", 1)[0]
    binaries = dict(re.findall(r"^(\d+)\\binary=(.*)$", text, re.M))
    titles = dict(re.findall(r"^(\d+)\\title=(.*)$", text, re.M))
    for idx, binary in binaries.items():
        if Path(binary.strip().replace("\\\\", "\\")).name.lower() == loader.lower() and titles.get(idx):
            return titles[idx].strip()
    return ""


def launch_game(cfg: dict, game_root: Path, package_root: Optional[Path] = None) -> str:
    """Start the game the right way and say how it was started."""
    mo2 = find_mo2(game_root, package_root)
    if mo2 and mo2["exe"]:
        title = mo2_title(mo2, cfg.get("loader", cfg["exe"]))
        if title:
            subprocess.Popen([str(mo2["exe"]), f"moshortcut://{mo2['instance']}:{title}"], creationflags=DETACHED,
                             close_fds=True)
            return f"Starting {cfg['game']} through Mod Organizer 2 ({title})."
        subprocess.Popen([str(mo2["exe"])], creationflags=DETACHED, close_fds=True)
        return (f"Mod Organizer 2 is open: pick {cfg.get('loader', cfg['exe'])} in its Run list and press Run "
                f"(add it under Executables once if it is not listed).")
    loader = game_root / cfg.get("loader", cfg["exe"])
    if not loader.is_file():
        raise RuntimeError(f"{cfg['loader']} was not found in {game_root}. Install {cfg['extender']} first.")
    subprocess.Popen([str(loader)], cwd=str(game_root), creationflags=DETACHED, close_fds=True)
    return f"Starting {cfg['game']} through {cfg['extender']}."


# ----------------------------------------------------------------------------------------------- checks + shortcut
def _plugin_enabled(lines: list[str], esp: str) -> bool:
    starred = any(ln.startswith("*") for ln in lines)
    for ln in lines:
        name = ln.strip()
        if name.lstrip("*").lower() == esp.lower():
            return name.startswith("*") or not starred
    return False


def install_checks(cfg: dict, game_root: Path, package_root: Optional[Path] = None) -> list[str]:
    """Plain-words problems that would stop Sentient from working; an empty list means all good."""
    out: list[str] = []
    if not (game_root / cfg["exe"]).is_file():
        out.append(f"{cfg['exe']} is not in {game_root}. Pick the folder that has {cfg['exe']}.")
    if not (game_root / cfg["loader"]).is_file():
        out.append(f"{cfg['extender']} is missing: {cfg['loader']} must be in the game folder.")
    mo2 = find_mo2(game_root, package_root)
    if mo2:
        mod = None
        if package_root and _norm(package_root.parent) == _norm(mo2["mods"]):
            mod = package_root.name
        try:
            modlist = (mo2["profile"] / "modlist.txt").read_text(encoding="utf-8", errors="replace").splitlines()
            plugins = (mo2["profile"] / "plugins.txt").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            modlist, plugins = [], []
        if mod and modlist and f"+{mod}" not in modlist:
            out.append(f"Mod Organizer 2: tick the mod '{mod}' in the left pane.")
        if plugins and not _plugin_enabled(plugins, cfg["esp"]):
            out.append(f"Mod Organizer 2: tick {cfg['esp']} in the Plugins tab on the right.")
        if not mo2["exe"]:
            out.append("Mod Organizer 2 was found but ModOrganizer.exe was not; start the game from MO2 yourself.")
    else:
        for rel in (cfg["dll"], "Data/" + cfg["esp"]):
            if not (game_root / rel).is_file():
                out.append(f"{rel} is not in the game folder. Install the mod with your mod manager and enable it.")
    return out


def desktop() -> Path:
    result = _run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"], 60)
    path = (result.stdout or "").strip()
    return Path(path) if path else Path.home() / "Desktop"


def create_shortcut(name: str, target: Path, arguments: str, workdir: Path, icon: Optional[Path] = None) -> Path:
    link = desktop() / f"{name}.lnk"
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:SC_LINK);$s.TargetPath=$env:SC_TARGET;"
              "$s.Arguments=$env:SC_ARGS;$s.WorkingDirectory=$env:SC_DIR;"
              "if($env:SC_ICON){$s.IconLocation=$env:SC_ICON};$s.Save()")
    env = dict(os.environ, SC_LINK=str(link), SC_TARGET=str(target), SC_ARGS=arguments, SC_DIR=str(workdir),
               SC_ICON=f"{icon},0" if icon and icon.is_file() else "")
    result = subprocess.run(["powershell", "-NoProfile", "-Command", script], env=env,
                            capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=60)
    if result.returncode != 0 or not link.is_file():
        raise RuntimeError("could not create the desktop shortcut: " + (result.stderr or "").strip()[-200:])
    return link


def play_shortcut(cfg: dict, game_root: Path) -> Path:
    pythonw = active_python(windowed=True)
    if pythonw is None:
        raise RuntimeError("Python could not be found; install Python 3.10+ or run Install Sentient again.")
    flags = " ".join(python_flags(pythonw))
    return create_shortcut(f"Play {cfg['title']}", pythonw, f'{flags} "{game_root / cfg["launcher"]}" --play',
                           game_root, game_root / cfg["exe"])
