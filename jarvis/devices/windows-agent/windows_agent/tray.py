"""Optional native tray and modal confirmation UI (Windows-only dependencies)."""

from __future__ import annotations

import queue
import threading
from typing import Any

from .client import ConfirmationChoice


class TrayConfirmationApp:
    """Tray icon plus a modal, explicit human confirmation dialog.

    The WebSocket client calls ``confirm`` from a worker thread. The dialog always runs
    on the tkinter thread and returns a choice through a bounded queue.
    """

    def __init__(self) -> None:
        self._root: Any = None
        self._tk: Any = None
        self._icon: Any = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._failure: Exception | None = None
        self._status = "Connecting to orchestrator"

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="jarvis-windows-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=10)
        if self._failure is not None:
            raise RuntimeError(
                "tray UI could not start; install the Windows UI extra"
            ) from self._failure
        if self._root is None:
            raise RuntimeError("tray UI did not initialize")

    def set_status(self, status: str) -> None:
        self._status = status[:100]
        if self._root is not None and self._icon is not None:
            self._root.after(0, lambda: self._icon.title(f"JARVIS Windows — {self._status}"))

    def confirm(self, request: dict[str, Any]) -> ConfirmationChoice:
        if self._root is None or self._tk is None:
            return ConfirmationChoice()
        choices: queue.Queue[ConfirmationChoice] = queue.Queue(maxsize=1)

        def show() -> None:
            self._show_dialog(request, choices)

        try:
            self._root.after(0, show)
            return choices.get(timeout=120)
        except (queue.Empty, RuntimeError):
            return ConfirmationChoice()

    def stop(self) -> None:
        if self._root is not None:
            try:
                self._root.after(0, self._root.destroy)
            except RuntimeError:
                pass
        if self._icon is not None:
            self._icon.stop()

    def _run(self) -> None:
        try:
            import tkinter

            import pystray
            from PIL import Image, ImageDraw

            self._tk = tkinter
            self._root = tkinter.Tk()
            self._root.withdraw()
            image = Image.new("RGB", (64, 64), "#172554")
            ImageDraw.Draw(image).text((20, 18), "J", fill="white")
            menu = pystray.Menu(
                pystray.MenuItem("Status", lambda *_: self.set_status(self._status)),
                pystray.MenuItem("Quit", lambda *_: self.stop()),
            )
            self._icon = pystray.Icon("jarvis-windows", image, "JARVIS Windows", menu)
            icon_thread = threading.Thread(
                target=self._icon.run, name="jarvis-tray-icon", daemon=True
            )
            icon_thread.start()
            self._ready.set()
            self._root.mainloop()
        except Exception as exc:  # UI dependencies are optional until service startup.
            self._failure = exc
            self._ready.set()

    def _show_dialog(
        self, request: dict[str, Any], choices: queue.Queue[ConfirmationChoice]
    ) -> None:
        tk = self._tk
        dialog = tk.Toplevel(self._root)
        dialog.title(f"JARVIS confirmation — {request.get('risk', 'MEDIUM')}")
        dialog.transient(self._root)
        dialog.grab_set()
        dialog.resizable(False, False)
        frame = tk.Frame(dialog, padx=16, pady=16)
        frame.pack(fill="both", expand=True)
        risk = str(request.get("risk", "MEDIUM"))
        tool = str(request.get("tool_ref", "Windows action"))
        tk.Label(frame, text=f"{tool} ({risk} risk)", font=("Segoe UI", 11, "bold")).pack(
            anchor="w"
        )
        arguments = str(request.get("arguments", {}))[:800]
        tk.Label(frame, text=arguments, justify="left", wraplength=520).pack(
            anchor="w", pady=(8, 12)
        )
        if risk == "HIGH":
            tk.Label(
                frame,
                text=(
                    "Approve explicitly and provide a PIN or biometric proof "
                    "for orchestrator verification."
                ),
                wraplength=520,
                justify="left",
            ).pack(anchor="w")
            method = tk.StringVar(value="pin")
            tk.OptionMenu(frame, method, "pin", "biometric").pack(anchor="w", pady=(8, 4))
            credential = tk.StringVar()
            entry = tk.Entry(frame, textvariable=credential, show="•", width=40)
            entry.pack(fill="x", pady=(4, 8))
            entry.focus_set()
        else:
            method = None
            credential = None
        error = tk.StringVar()
        tk.Label(frame, textvariable=error, foreground="#b91c1c").pack(anchor="w")

        def finish(approved: bool) -> None:
            if approved and risk == "HIGH":
                if method is None or credential is None or credential.get() == "":
                    error.set("A PIN or biometric proof is required.")
                    return
                choice = ConfirmationChoice(
                    approved=True,
                    auth_method=method.get(),
                    credential=credential.get(),
                )
            else:
                choice = ConfirmationChoice(approved=approved)
            if credential is not None:
                credential.set("")
            try:
                choices.put_nowait(choice)
            except queue.Full:
                pass
            dialog.destroy()

        buttons = tk.Frame(frame)
        buttons.pack(fill="x", pady=(12, 0))
        tk.Button(buttons, text="Deny", command=lambda: finish(False)).pack(side="right")
        tk.Button(buttons, text="Approve", command=lambda: finish(True)).pack(
            side="right", padx=(0, 8)
        )
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        dialog.after(120_000, lambda: finish(False))


__all__ = ["TrayConfirmationApp"]
