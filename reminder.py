"""Cleanup reminder. Never touches Downloads or Documents; it only opens a terminal.

  python reminder.py                        what the scheduler runs: silent unless due
  python reminder.py --auto-open            when due, skip the dialog and open the terminal
  python reminder.py --preview              show the dialog now; next_due does not change
  python reminder.py --status
  python reminder.py --reset                a sweep was finished: next one N weeks out
  python reminder.py --set-next 2027-01-11
"""
import argparse
import datetime as dt
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True
import common as c

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
TIMEOUT_SECONDS = 2 * 60 * 60


class StateError(Exception):
    pass


def state_file(cfg):
    return cfg["state_dir"] / "next_due.txt"


def read_due(cfg):
    """Stored date, or None if never set. Anything unreadable is an error, not 'due today'."""
    f = state_file(cfg)
    try:
        text = f.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise StateError(f"Cannot read {f}: {exc}") from exc
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise StateError(f"{f} does not contain a date (YYYY-MM-DD)") from exc


def write_due(cfg, day):
    f = state_file(cfg)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(day.isoformat(), encoding="utf-8")
        os.replace(tmp, f)
    except OSError as exc:
        raise StateError(f"Cannot write {f}: {exc}") from exc


def next_cycle(today, cfg):
    """Target weekday N weeks after the latest target weekday, so snoozing to
    Tuesday does not drag a Monday schedule along with it."""
    cad = cfg["cadence"]
    anchor = today - dt.timedelta(days=(today.weekday() - DAYS.index(cad["weekday"].lower())) % 7)
    return anchor + dt.timedelta(weeks=int(cad["every_weeks"]))


def snooze_day(today):
    return today + dt.timedelta(days={4: 3, 5: 2}.get(today.weekday(), 1))


def snooze_label(today):
    return "Monday" if today.weekday() in (4, 5) else "Tomorrow"


def show_dialog(today, timeout=TIMEOUT_SECONDS):
    """'run', 'snooze', 'skip', or 'timeout'."""
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("Downloads cleanup")
    root.resizable(False, False)
    result = ["timeout"]

    def choose(value):
        result[0] = value
        root.destroy()
    frame = ttk.Frame(root, padding=20)
    frame.pack()
    ttk.Label(frame, text="Time to tidy your inbox folders.", font=("Segoe UI", 12, "bold")).pack(anchor="w")
    ttk.Label(frame, text="Run Now opens a terminal and starts with a read-only scan.\n"
                          "Nothing moves until you approve a plan.").pack(anchor="w", pady=(6, 16))
    row = ttk.Frame(frame)
    row.pack(anchor="e")
    run = ttk.Button(row, text="Run Now", default="active", command=lambda: choose("run"))
    snooze = ttk.Button(row, text=snooze_label(today), command=lambda: choose("snooze"))
    skip = ttk.Button(row, text="Skip", command=lambda: choose("skip"))
    for b in (run, snooze, skip):
        b.pack(side="left", padx=4)
        b.bind("<Return>", lambda e: e.widget.invoke())
    root.bind("<Escape>", lambda e: choose("snooze"))
    root.protocol("WM_DELETE_WINDOW", lambda: choose("snooze"))
    root.after(int(timeout * 1000), root.destroy)
    root.update_idletasks()
    x = (root.winfo_screenwidth() - root.winfo_width()) // 2
    root.geometry(f"+{x}+{root.winfo_screenheight() // 3}")
    root.attributes("-topmost", True)
    run.focus_force()
    root.mainloop()
    return result[0]


def open_terminal():
    script = str(c.HERE / "start_sweep.ps1")
    ps = ["powershell.exe", "-NoLogo", "-ExecutionPolicy", "Bypass", "-File", script]
    wt = shutil.which("wt")
    if wt and ";" not in script:  # Windows Terminal treats ; as a command separator
        subprocess.Popen([wt, "-d", str(c.HERE), *ps])
    else:
        subprocess.Popen(ps, cwd=c.HERE, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def check(cfg, today, dialog=show_dialog, launch=open_terminal, auto_open=False):
    due = read_due(cfg)
    if due and today < due:
        return "not due"
    choice = "run" if auto_open else dialog(today)
    if choice == "run":
        launch()  # if this raises, next_due stays as it was
        write_due(cfg, next_cycle(today, cfg))
    elif choice == "skip":
        write_due(cfg, next_cycle(today, cfg))
    elif choice == "snooze":
        write_due(cfg, snooze_day(today))
    return choice  # 'timeout' changes nothing, so the next weekday asks again


def fail_loudly(message):
    print(message, file=sys.stderr) if sys.stderr else None
    if c.WINDOWS and not (sys.stderr and sys.stderr.isatty()) and "INBOX_SWEEP_NO_POPUP" not in os.environ:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message[:1500], "Downloads cleanup reminder failed", 0x10 | 0x40000)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Cleanup reminder")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--status", action="store_true")
    g.add_argument("--reset", action="store_true")
    g.add_argument("--set-next", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    g.add_argument("--preview", action="store_true")
    g.add_argument("--auto-open", action="store_true")
    ap.add_argument("--config")
    a = ap.parse_args(argv)
    today = dt.date.today()
    try:
        cfg = c.load_config(a.config)
        if a.status:
            due = read_due(cfg)
            print(f"next due: {due or 'never set (will ask at the next check)'}"
                  + (" (due now)" if due is None or due <= today else f" (in {(due - today).days} days)"))
            print(f"state:    {state_file(cfg)}")
        elif a.reset or a.set_next:
            day = a.set_next or next_cycle(today, cfg)
            write_due(cfg, day)
            print(f"next due: {day}")
        elif a.preview:
            print(f"preview choice: {show_dialog(today)} (nothing saved or opened)")
        else:
            check(cfg, today, auto_open=a.auto_open)
        return 0
    except StateError as exc:
        fail_loudly(str(exc))
        return 2
    except Exception:
        fail_loudly(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
