"""Play entry point for Sentient Oblivion."""
import sys
import tkinter as tk
from tkinter import messagebox, ttk

import sentient_oblivion_install as oblivion


def main() -> None:
    window = tk.Tk()
    window.title("Play Sentient Oblivion")
    window.resizable(False, False)
    status = tk.StringVar(value="Ready to start Sentient Oblivion.")
    frame = ttk.Frame(window, padding=16)
    frame.grid(sticky="nsew")
    ttk.Label(frame, textvariable=status, wraplength=450, width=58).grid(sticky="w", pady=(0, 10))

    def start() -> None:
        button.configure(state="disabled")
        status.set("Checking Oblivion setup...")
        oblivion.run_worker(window, oblivion.play, status.set, finished)

    def finished(message: str, failed: bool) -> None:
        if failed:
            status.set("Could not start Sentient Oblivion.")
            messagebox.showerror("Play Sentient Oblivion", message, parent=window)
            button.configure(state="normal")
        else:
            status.set(message)
            if message.startswith("Starting "):
                window.after(1600, window.destroy)

    button = ttk.Button(frame, text="Play Sentient Oblivion", command=start)
    button.grid(sticky="ew")
    if "--play" in sys.argv[1:]:
        window.after(100, start)
    window.mainloop()


if __name__ == "__main__":
    main()
