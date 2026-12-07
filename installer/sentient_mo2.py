"""Start Sentient when MO2 launches one of its supported games."""

import json
import os
from pathlib import Path
import subprocess
import uuid

import mobase
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QMessageBox


GAMES = {
    "morrowind": {"morrowind.exe", "openmw.exe", "openmw-launcher.exe"},
    "oblivion": {"oblivion.exe", "obse_loader.exe", "obse_steam_loader.exe"},
    "fallout3": {"fallout3.exe", "fose_loader.exe"},
    "falloutnv": {"falloutnv.exe", "nvse_loader.exe"},
    "skyrim_le": {"tesv.exe", "skse_loader.exe"},
    "skyrim_se": {"skyrimse.exe", "skse64_loader.exe"},
    "fallout4": {"fallout4.exe", "f4se_loader.exe"},
}
GAME_BY_BINARY = dict(zip(("morrowind.exe", "oblivion.exe", "fallout3.exe", "falloutnv.exe", "tesv.exe",
                            "skyrimse.exe", "fallout4.exe"), GAMES))


class SentientStartup(mobase.IPluginTool):
    def __init__(self):
        super().__init__()

    def init(self, organizer):
        self.organizer = organizer
        self.sessions = {}
        return organizer.onAboutToRun(self.about_to_run) and organizer.onFinishedRun(self.finished_run)

    def name(self):
        return "Sentient Startup"

    def displayName(self):
        return "Sentient startup log"

    def tooltip(self):
        return "Open the Sentient startup log for the current game."

    def icon(self):
        return QIcon()

    def display(self):
        game = self.organizer.managedGame()
        if game is not None:
            log = Path(game.gameDirectory().absolutePath()) / "sentient_mo2.log"
            if log.is_file():
                os.startfile(str(log))
                return
        QMessageBox.information(None, "Sentient Startup", "No Sentient startup log exists for this game yet.")

    def author(self):
        return "Sentient"

    def description(self):
        return "Starts Sentient services for supported game launches."

    def version(self):
        return mobase.VersionInfo(1, 0, 0, mobase.ReleaseType.FINAL)

    def isActive(self):
        return True

    def requirements(self):
        return []

    def settings(self):
        return []

    def about_to_run(self, application):
        game = self.organizer.managedGame()
        if game is None:
            return True
        key = GAME_BY_BINARY.get(Path(game.binaryName()).name.casefold())
        if not key or Path(application).name.casefold() not in GAMES[key]:
            return True
        root = Path(game.gameDirectory().absolutePath())
        bootstrap = root / "sentient_mo2_start.py"
        if not bootstrap.is_file():
            return True

        previous = self.sessions.get(key)
        if previous and previous[0].poll() is None:
            previous[2].add(os.path.normcase(application))
            return True

        stop = root / f".sentient-mo2-{uuid.uuid4().hex}.stop"
        log_path = root / "sentient_mo2.log"
        try:
            settings = json.loads((root / ".sentient_mo2.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        private = local_app_data / "Sentient/python-3.12.10/python.exe"
        interpreter = str(private) if private.is_file() else str(settings.get("python") or "")
        if not interpreter or not Path(interpreter).is_file():
            print(f"Sentient: run Install Sentient.cmd or sentient_oblivion_setup.pyw to prepare Python for {root}.")
            return True
        try:
            is_private = private.is_file() and Path(interpreter).resolve() == private.resolve()
        except OSError:
            is_private = False
        flags = ["-E", "-s", "-B"] if is_private else ["-E", "-B"]
        argv = [interpreter, *flags, str(bootstrap), key, str(stop), str(os.getpid())]
        if key == "oblivion":
            ini = self.organizer.resolvePath("OBSE/Plugins/OblivionAIChat.ini")
            if ini and Path(ini).is_file():
                argv.extend(("--oblivion-ini", ini))
        try:
            with log_path.open("a", encoding="utf-8") as log:
                proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            print(f"Sentient startup failed for {root}: {exc}")
        else:
            self.sessions[key] = proc, stop, {os.path.normcase(application)}
        return True

    def finished_run(self, application, _exit_code):
        executable = os.path.normcase(application)
        for key, (_, stop, executables) in list(self.sessions.items()):
            if executable in executables:
                executables.discard(executable)
                if not executables:
                    try:
                        stop.touch()
                    except OSError as exc:
                        print(f"Sentient: could not notify the startup process that the game exited: {exc}")
                    del self.sessions[key]


def createPlugin():
    return SentientStartup()
