"""Optional Coura window for unread metadata. It neither consumes mail nor wakes chats."""

import math
import sys

from courier import Refused


def show_window(read_status, interval=2.0, *, err=None) -> int:
    """Refresh metadata; explain initialization failures and return 2."""
    if err is None:
        err = sys.stderr
    if not callable(read_status):
        raise TypeError("read_status must be callable")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("interval must be finite and positive")
    delay_ms = max(1, round(interval * 1000))
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        print("Coura attention window requires Python with Tk support. "
              "Run attention without --window for terminal status.", file=err, flush=True)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError:
        print("Coura attention window could not initialize Tk on a graphical display. "
              "Run attention without --window for terminal status.", file=err, flush=True)
        return 2

    root.title("Coura - Chick")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=12)
    frame.pack(fill="both", expand=True)
    recipient = tk.StringVar(root)
    count = tk.StringVar(root)
    oldest = tk.StringVar(root)
    for value in (recipient, count, oldest):
        ttk.Label(frame, textvariable=value, wraplength=480, justify="left").pack(anchor="w")

    def refresh():
        try:
            status = read_status()
            recipient_text = status.recipient
            unread = status.count
            age = status.oldest_age_seconds
            if (not isinstance(recipient_text, str) or type(unread) is not int or unread < 0
                    or (age is not None and (type(age) is not int or age < 0))):
                raise ValueError("invalid status metadata")
        except (ValueError, OSError, RuntimeError, Refused):
            recipient.set("Recipient: unavailable")
            count.set("Unread: unavailable")
            oldest.set("Oldest age: unavailable")
        else:
            recipient.set("Recipient: " + recipient_text)
            count.set("Unread: " + str(unread))
            if not unread:
                age_text = "none"
            elif age is None:
                age_text = "unavailable"
            else:
                age_text = str(age) + " s"
            oldest.set("Oldest age: " + age_text)
        root.after(delay_ms, refresh)

    try:
        refresh()
        root.mainloop()
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass  # The normal window-close action already destroys the root.
    return 0
