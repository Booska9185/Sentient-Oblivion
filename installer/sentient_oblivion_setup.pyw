"""Setup entry point for Sentient Oblivion."""
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import sentient_oblivion_install as oblivion


def main() -> None:
    window = tk.Tk()
    window.title("Install Sentient Oblivion")
    window.resizable(False, False)
    folder = tk.StringVar(value=str(oblivion.default_game_root()))
    audio = tk.BooleanVar(value=True)
    ai = tk.BooleanVar(value=True)
    status = tk.StringVar(value="Choose the folder containing Oblivion.exe.")
    frame = ttk.Frame(window, padding=16)
    frame.grid(sticky="nsew")
    ttk.Label(frame, text="Oblivion folder").grid(row=0, column=0, sticky="w")
    ttk.Entry(frame, textvariable=folder, width=58).grid(row=1, column=0, sticky="ew")

    def browse() -> None:
        picked = filedialog.askdirectory(parent=window, initialdir=folder.get())
        if picked:
            folder.set(picked)

    ttk.Button(frame, text="Browse...", command=browse).grid(row=1, column=1, padx=(8, 0))
    ttk.Checkbutton(frame, text="Install microphone audio support", variable=audio).grid(
        row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
    ttk.Checkbutton(frame, text="Install LM Studio and download the local AI model", variable=ai).grid(
        row=3, column=0, columnspan=2, sticky="w")
    ttk.Label(frame, textvariable=status, wraplength=475).grid(
        row=4, column=0, columnspan=2, sticky="w", pady=(14, 10))

    def start() -> None:
        raw = folder.get().strip().strip('"')
        if not raw or not (Path(raw).expanduser() / "Oblivion.exe").is_file():
            messagebox.showerror("Install Sentient Oblivion", "Choose the folder containing Oblivion.exe.",
                                 parent=window)
            return
        game_root = Path(raw).expanduser().resolve()
        install_audio, install_ai = audio.get(), ai.get()
        button.configure(state="disabled")
        status.set("Preparing Sentient Oblivion...")
        oblivion.run_worker(window, lambda log: oblivion.install(game_root, install_audio, install_ai, log),
                            status.set, finished)

    def finished(message: str, failed: bool) -> None:
        button.configure(state="normal")
        if failed:
            status.set("Setup needs attention. Run it again after correcting the issue.")
            messagebox.showerror("Install Sentient Oblivion", message, parent=window)
        else:
            status.set(message)

    button = ttk.Button(frame, text="Install Sentient Oblivion", command=start)
    button.grid(row=5, column=0, columnspan=2, sticky="ew")
    window.mainloop()


if __name__ == "__main__":
    main()
