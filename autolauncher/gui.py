"""Tkinter GUI for ubuntu-auto-launcher."""

from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from . import __version__, core
from .core import Job, JobError

REFRESH_MS = 3000


class JobDialog(tk.Toplevel):
    """Modal add/edit dialog. Result is stored in self.result (Job or None)."""

    def __init__(self, parent: tk.Tk, job: Job | None = None):
        super().__init__(parent)
        self.result: Job | None = None
        self._editing = job is not None
        self.title("Edit job" if self._editing else "Add job")
        self.transient(parent)
        self.resizable(False, False)

        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")

        self.v_name = tk.StringVar(value=job.name if job else "")
        self.v_script = tk.StringVar(value=job.script if job else "")
        self.v_python = tk.StringVar(value=job.python if job else core.default_python())
        self.v_args = tk.StringVar(value=job.args if job else "")
        self.v_workdir = tk.StringVar(value=job.workdir if job else "")
        self.v_restart = tk.BooleanVar(value=job.auto_restart if job else True)
        self.v_restart_delay = tk.IntVar(value=job.restart_delay if job else 5)
        self.v_wait_net = tk.BooleanVar(value=job.wait_for_network if job else False)
        self.v_net_timeout = tk.IntVar(value=job.network_timeout if job else 90)
        self.v_delay = tk.IntVar(value=job.start_delay if job else 0)
        self.v_log_file = tk.BooleanVar(value=job.log_to_file if job else True)
        self.v_env = tk.StringVar(
            value=" ".join(f"{k}={v}" for k, v in job.env.items()) if job else ""
        )

        row = 0

        def entry(label, var, browse=None, width=48):
            nonlocal row
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            e = ttk.Entry(body, textvariable=var, width=width)
            e.grid(row=row, column=1, sticky="we", pady=3, padx=(8, 0))
            if browse:
                ttk.Button(body, text="...", width=3, command=browse).grid(
                    row=row, column=2, padx=(4, 0)
                )
            row += 1
            return e

        name_entry = entry("Name", self.v_name)
        if self._editing:
            name_entry.configure(state="disabled")
        entry("Python script", self.v_script, browse=self._pick_script)
        entry("Interpreter", self.v_python, browse=self._pick_python)
        entry("Script arguments", self.v_args)
        entry("Working directory", self.v_workdir, browse=self._pick_workdir)
        entry("Environment (K=V K=V ...)", self.v_env)

        opts = ttk.LabelFrame(body, text="Startup options", padding=8)
        opts.grid(row=row, column=0, columnspan=3, sticky="we", pady=(10, 4))
        row += 1

        ttk.Checkbutton(
            opts, text="Auto-restart if the script exits or crashes",
            variable=self.v_restart,
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(opts, text="Restart delay (s)").grid(row=1, column=0, sticky="w", padx=(20, 0))
        ttk.Spinbox(opts, from_=0, to=3600, textvariable=self.v_restart_delay, width=6).grid(
            row=1, column=1, sticky="w", padx=6
        )
        ttk.Checkbutton(
            opts, text="Wait for wifi / network before starting",
            variable=self.v_wait_net,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(opts, text="Network timeout (s)").grid(row=3, column=0, sticky="w", padx=(20, 0))
        ttk.Spinbox(opts, from_=5, to=3600, textvariable=self.v_net_timeout, width=6).grid(
            row=3, column=1, sticky="w", padx=6
        )
        ttk.Label(opts, text="Extra start delay (s)").grid(row=4, column=0, sticky="w", pady=(6, 0))
        ttk.Spinbox(opts, from_=0, to=3600, textvariable=self.v_delay, width=6).grid(
            row=4, column=1, sticky="w", padx=6, pady=(6, 0)
        )
        ttk.Checkbutton(
            opts, text="Write output to a log file (also viewable via the Logs button)",
            variable=self.v_log_file,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        btns = ttk.Frame(body)
        btns.grid(row=row, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Save", command=self._save).pack(side="right")

        self.bind("<Return>", lambda e: self._save())
        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()
        name_entry.focus_set() if not self._editing else None

    def _pick_script(self):
        path = filedialog.askopenfilename(
            parent=self, title="Choose a Python script",
            filetypes=[("Python files", "*.py"), ("All files", "*")],
        )
        if path:
            self.v_script.set(path)
            if not self.v_name.get() and not self._editing:
                self.v_name.set(Path(path).stem.replace(".", "-"))

    def _pick_python(self):
        path = filedialog.askopenfilename(parent=self, title="Choose a Python interpreter")
        if path:
            self.v_python.set(path)

    def _pick_workdir(self):
        path = filedialog.askdirectory(parent=self, title="Choose the working directory")
        if path:
            self.v_workdir.set(path)

    def _save(self):
        env = {}
        for token in self.v_env.get().split():
            if "=" not in token:
                messagebox.showerror(
                    "Invalid environment", f"{token!r} is not KEY=VALUE", parent=self
                )
                return
            key, value = token.split("=", 1)
            env[key] = value
        job = Job(
            name=self.v_name.get().strip(),
            script=self.v_script.get().strip(),
            python=self.v_python.get().strip() or core.default_python(),
            args=self.v_args.get().strip(),
            workdir=self.v_workdir.get().strip(),
            auto_restart=self.v_restart.get(),
            restart_delay=max(0, self.v_restart_delay.get()),
            wait_for_network=self.v_wait_net.get(),
            network_timeout=max(5, self.v_net_timeout.get()),
            start_delay=max(0, self.v_delay.get()),
            env=env,
            log_to_file=self.v_log_file.get(),
        )
        try:
            job.validate()
        except JobError as exc:
            messagebox.showerror("Invalid job", str(exc), parent=self)
            return
        self.result = job
        self.destroy()


class LogWindow(tk.Toplevel):
    def __init__(self, parent: tk.Tk, job: Job):
        super().__init__(parent)
        self.job = job
        self.title(f"Logs - {job.name}")
        self.geometry("820x440")
        bar = ttk.Frame(self, padding=(6, 4))
        bar.pack(fill="x")
        self.v_journal = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            bar, text="systemd events (journal)", variable=self.v_journal,
            command=self._refresh_now,
        ).pack(side="left")
        ttk.Button(bar, text="Clear file", command=self._clear).pack(side="right")
        ttk.Label(
            bar,
            text=str(job.log_path) if job.log_to_file else "(journald only)",
        ).pack(side="right", padx=8)
        self.text = scrolledtext.ScrolledText(self, wrap="word", font=("monospace", 9))
        self.text.pack(fill="both", expand=True)
        self._alive = True
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._refresh()

    def _close(self):
        self._alive = False
        self.destroy()

    def _clear(self):
        core.clear_logs(self.job)
        self._refresh_now()

    def _refresh_now(self):
        lines = core.job_logs(self.job, lines=200, journal=self.v_journal.get())
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", "\n".join(lines) or "(no output yet)")
        self.text.configure(state="disabled")
        self.text.see("end")

    def _refresh(self):
        if not self._alive:
            return
        lines = core.job_logs(self.job, lines=200, journal=self.v_journal.get())
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", "\n".join(lines) or "(no output yet)")
        self.text.configure(state="disabled")
        self.text.see("end")
        self.after(2000, self._refresh)


class App(tk.Tk):
    COLS = ("status", "boot", "restart", "network", "script")

    def __init__(self):
        super().__init__()
        self.title(f"AutoLaunch - Python scripts on boot (v{__version__})")
        self.geometry("900x460")
        self.minsize(700, 320)

        toolbar = ttk.Frame(self, padding=(8, 8, 8, 0))
        toolbar.pack(fill="x")
        for label, cmd in (
            ("Add...", self.add_job),
            ("Edit...", self.edit_job),
            ("Rename...", self.rename_job),
            ("Remove", self.remove_job),
        ):
            ttk.Button(toolbar, text=label, command=cmd).pack(side="left", padx=(0, 4))
        ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=6)
        for label, cmd in (
            ("Start", lambda: self._act(core.start_job)),
            ("Stop", lambda: self._act(core.stop_job)),
            ("Restart", lambda: self._act(core.restart_job)),
            ("Enable on boot", lambda: self._act(core.enable_job)),
            ("Disable", lambda: self._act(core.disable_job)),
        ):
            ttk.Button(toolbar, text=label, command=cmd).pack(side="left", padx=(0, 4))
        ttk.Button(toolbar, text="Logs...", command=self.show_logs).pack(side="left", padx=(10, 0))

        wrap = ttk.Frame(self, padding=8)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=self.COLS, show="tree headings", selectmode="browse")
        self.tree.heading("#0", text="Job")
        self.tree.column("#0", width=140, anchor="w")
        for col, title, width in (
            ("status", "Status", 110),
            ("boot", "On boot", 70),
            ("restart", "Auto-restart", 90),
            ("network", "Wait for network", 110),
            ("script", "Script", 340),
        ):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w")
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self.edit_job())
        self.tree.tag_configure("running", foreground="#1a7f37")
        self.tree.tag_configure("failed", foreground="#c62828")

        self.statusbar = ttk.Label(self, anchor="w", padding=(8, 4))
        self.statusbar.pack(fill="x")

        self.refresh()
        self.after(REFRESH_MS, self._auto_refresh)

    # ---- helpers -------------------------------------------------------

    def _selected(self) -> Job | None:
        sel = self.tree.selection()
        if not sel:
            self._status("Select a job first.")
            return None
        return core.load_jobs().get(sel[0])

    def _status(self, msg: str):
        self.statusbar.configure(text=msg)

    def _act(self, action):
        job = self._selected()
        if not job:
            return
        try:
            action(job)
        except JobError as exc:
            messagebox.showerror("systemd error", str(exc), parent=self)
            return
        if action is core.enable_job:
            warning = core.ensure_linger()
            if warning:
                messagebox.showwarning("Boot start", warning, parent=self)
        self._status(f"{action.__name__.split('_')[0]} -> {job.name}")
        self.refresh(keep=job.name)

    # ---- actions -------------------------------------------------------

    def add_job(self):
        dialog = JobDialog(self)
        self.wait_window(dialog)
        job = dialog.result
        if not job:
            return
        jobs = core.load_jobs()
        if job.name in jobs:
            messagebox.showerror("Duplicate", f"A job named {job.name!r} already exists.", parent=self)
            return
        jobs[job.name] = job
        core.save_jobs(jobs)
        try:
            core.enable_job(job)
        except JobError as exc:
            messagebox.showerror("systemd error", str(exc), parent=self)
        warning = core.ensure_linger()
        if warning:
            messagebox.showwarning("Boot start", warning, parent=self)
        if messagebox.askyesno("Start now?", f"Job '{job.name}' will run on boot.\nStart it now as well?", parent=self):
            try:
                core.start_job(job)
            except JobError as exc:
                messagebox.showerror("systemd error", str(exc), parent=self)
        self.refresh(keep=job.name)

    def edit_job(self):
        job = self._selected()
        if not job:
            return
        dialog = JobDialog(self, job)
        self.wait_window(dialog)
        updated = dialog.result
        if not updated:
            return
        jobs = core.load_jobs()
        jobs[updated.name] = updated
        core.save_jobs(jobs)
        try:
            core.write_unit(updated)
            if core.job_status(updated)["active"] == "active":
                core.restart_job(updated)
        except JobError as exc:
            messagebox.showerror("systemd error", str(exc), parent=self)
        self.refresh(keep=updated.name)

    def rename_job(self):
        job = self._selected()
        if not job:
            return
        new_name = simpledialog.askstring(
            "Rename job",
            f"New name for '{job.name}':\n(letters, digits, '-' and '_' only)",
            initialvalue=job.name,
            parent=self,
        )
        if new_name is None or new_name.strip() in ("", job.name):
            return
        try:
            new_job = core.rename_job(job, new_name)
        except JobError as exc:
            messagebox.showerror("Rename failed", str(exc), parent=self)
            self.refresh(keep=job.name)
            return
        self._status(f"renamed {job.name} -> {new_job.name}")
        self.refresh(keep=new_job.name)

    def remove_job(self):
        job = self._selected()
        if not job:
            return
        if not messagebox.askyesno(
            "Remove job",
            f"Stop '{job.name}' and remove it from boot?\n(The script file itself is not deleted.)",
            parent=self,
        ):
            return
        try:
            core.remove_unit(job)
        except JobError as exc:
            messagebox.showerror("systemd error", str(exc), parent=self)
        jobs = core.load_jobs()
        jobs.pop(job.name, None)
        core.save_jobs(jobs)
        self.refresh()

    def show_logs(self):
        job = self._selected()
        if job:
            LogWindow(self, job)

    # ---- refresh -------------------------------------------------------

    def refresh(self, keep: str | None = None):
        selected = keep or (self.tree.selection()[0] if self.tree.selection() else None)
        self.tree.delete(*self.tree.get_children())
        jobs = core.load_jobs()
        for name in sorted(jobs):
            job = jobs[name]
            st = core.job_status(job)
            tag = ()
            if st["active"] == "active":
                tag = ("running",)
            elif st["active"] == "failed":
                tag = ("failed",)
            self.tree.insert(
                "", "end", iid=name, text=name, tags=tag,
                values=(
                    st["active"],
                    "yes" if st["enabled"] else "no",
                    "yes" if job.auto_restart else "no",
                    "yes" if job.wait_for_network else "no",
                    job.script,
                ),
            )
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        self._status(f"{len(jobs)} job(s) - config: {core.JOBS_FILE}")

    def _auto_refresh(self):
        self.refresh()
        self.after(REFRESH_MS, self._auto_refresh)


def main() -> int:
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
