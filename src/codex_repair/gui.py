from __future__ import annotations

import json
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from .core import (
    Diagnosis,
    RepairError,
    diagnose,
    discover_paths,
    format_diagnosis,
    normalize_provider,
    rebuild_index_and_projects,
)


class RepairApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Codex 对话修复工具")
        self.geometry("920x720")
        self.minsize(760, 580)
        self.paths = None
        self.report: Diagnosis | None = None
        self.last_backup: Path | None = None
        self._build_ui()
        self.after(150, self.scan)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=14)
        outer.pack(fill=tk.BOTH, expand=True)

        ttk.Label(outer, text="Codex 对话修复工具", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor=tk.W)
        ttk.Label(
            outer,
            text="先扫描诊断，所有修复都会自动备份。Provider 修复不改对话正文；高级修复前必须完全退出 Codex。",
            wraplength=860,
        ).pack(anchor=tk.W, pady=(4, 10))

        button_row = ttk.Frame(outer)
        button_row.pack(fill=tk.X)
        self.scan_button = ttk.Button(button_row, text="扫描诊断", command=self.scan)
        self.scan_button.pack(side=tk.LEFT)
        self.open_backup_button = ttk.Button(button_row, text="打开最近备份", command=self.open_last_backup, state=tk.DISABLED)
        self.open_backup_button.pack(side=tk.LEFT, padx=8)
        self.status_var = tk.StringVar(value="准备扫描")
        ttk.Label(button_row, textvariable=self.status_var).pack(side=tk.RIGHT)

        provider_box = ttk.LabelFrame(outer, text="Provider 可见性修复（常规）", padding=10)
        provider_box.pack(fill=tk.X, pady=10)
        ttk.Label(provider_box, text="来源 Provider").grid(row=0, column=0, sticky=tk.W)
        self.source_var = tk.StringVar()
        self.source_combo = ttk.Combobox(provider_box, textvariable=self.source_var, state="readonly", width=24)
        self.source_combo.grid(row=0, column=1, padx=8, sticky=tk.W)
        ttk.Label(provider_box, text="目标 Provider").grid(row=0, column=2, sticky=tk.W)
        self.target_var = tk.StringVar(value="openai")
        self.target_combo = ttk.Combobox(provider_box, textvariable=self.target_var, width=24)
        self.target_combo.grid(row=0, column=3, padx=8, sticky=tk.W)
        self.provider_button = ttk.Button(provider_box, text="备份并修复 Provider", command=self.repair_provider, state=tk.DISABLED)
        self.provider_button.grid(row=0, column=4, padx=(8, 0))
        self.include_archived_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(provider_box, text="包含已归档任务", variable=self.include_archived_var).grid(row=1, column=1, sticky=tk.W, pady=(8, 0))
        ttk.Label(provider_box, text="建议目标使用内置 openai；先确认下方报告中的任务标题。", foreground="#555555").grid(row=1, column=2, columnspan=3, sticky=tk.W, pady=(8, 0))

        advanced_box = ttk.LabelFrame(outer, text="索引与项目修复（高级）", padding=10)
        advanced_box.pack(fill=tk.X)
        self.repair_projects_var = tk.BooleanVar(value=True)
        self.register_cwds_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(advanced_box, text="补齐已登记项目的任务归属", variable=self.repair_projects_var).pack(side=tk.LEFT)
        ttk.Checkbutton(advanced_box, text="把仍存在的任务工作目录登记为项目", variable=self.register_cwds_var).pack(side=tk.LEFT, padx=12)
        self.advanced_button = ttk.Button(advanced_box, text="高级：完整备份并重建", command=self.repair_advanced, state=tk.DISABLED)
        self.advanced_button.pack(side=tk.RIGHT)

        report_box = ttk.LabelFrame(outer, text="诊断报告", padding=6)
        report_box.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        self.text = tk.Text(report_box, wrap=tk.WORD, font=("Consolas", 10), state=tk.DISABLED)
        scroll = ttk.Scrollbar(report_box, orient=tk.VERTICAL, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _set_text(self, value: str) -> None:
        self.text.configure(state=tk.NORMAL)
        self.text.delete("1.0", tk.END)
        self.text.insert(tk.END, value)
        self.text.configure(state=tk.DISABLED)

    def _set_busy(self, busy: bool, status: str) -> None:
        self.status_var.set(status)
        state = tk.DISABLED if busy else tk.NORMAL
        self.scan_button.configure(state=state)
        self.advanced_button.configure(state=state if self.paths else tk.DISABLED)
        self.provider_button.configure(state=state if self.source_var.get() else tk.DISABLED)

    def _background(self, status: str, operation, on_success) -> None:
        self._set_busy(True, status)

        def runner() -> None:
            try:
                result = operation()
            except Exception as exc:  # GUI boundary: surface all errors safely.
                self.after(0, lambda: self._operation_failed(exc))
            else:
                self.after(0, lambda: on_success(result))

        threading.Thread(target=runner, daemon=True).start()

    def _operation_failed(self, exc: Exception) -> None:
        self._set_busy(False, "失败")
        messagebox.showerror("操作未执行", str(exc))

    def scan(self) -> None:
        def operation():
            paths = discover_paths()
            return paths, diagnose(paths)

        self._background("正在只读扫描…", operation, self._scan_complete)

    def _scan_complete(self, value) -> None:
        self.paths, self.report = value
        providers = sorted(self.report.provider_counts)
        sources = [provider for provider in providers if provider != self.report.active_provider]
        self.source_combo.configure(values=sources)
        if sources:
            self.source_var.set(sources[0])
        else:
            self.source_var.set("")
        target_values = sorted(set(providers + [self.report.active_provider, "openai"]))
        self.target_combo.configure(values=target_values)
        self.target_var.set(self.report.active_provider)
        self._set_text(format_diagnosis(self.report))
        self._set_busy(False, "扫描完成")

    def repair_provider(self) -> None:
        if not self.paths or not self.report:
            return
        source = self.source_var.get().strip()
        target = self.target_var.get().strip()
        count = sum(1 for item in self.report.active_provider_mismatches if item["provider"] == source)
        if not source or not target or source == target:
            messagebox.showwarning("选择无效", "请选择不同的来源和目标 Provider。")
            return
        if not messagebox.askyesno(
            "确认 Provider 修复",
            f"将 {source} 的顶层任务元数据改为 {target}。\n当前报告中匹配的活动任务：{count} 条。\n\n工具会先备份，是否继续？",
        ):
            return

        self._background(
            "正在备份并修复 Provider…",
            lambda: normalize_provider(self.paths, source, target, self.include_archived_var.get()),
            self._repair_complete,
        )

    def repair_advanced(self) -> None:
        if not self.paths:
            return
        if not messagebox.askyesno(
            "高级修复确认",
            "请先从托盘或应用菜单完全退出 Codex。\n\n该操作会完整备份会话，再重建索引和所选项目映射。是否继续检查并执行？",
        ):
            return
        self._background(
            "正在完整备份并重建索引…",
            lambda: rebuild_index_and_projects(
                self.paths,
                repair_projects=self.repair_projects_var.get(),
                register_existing_cwds=self.register_cwds_var.get(),
            ),
            self._repair_complete,
        )

    def _repair_complete(self, result) -> None:
        self.last_backup = Path(result.backup_directory)
        self.open_backup_button.configure(state=tk.NORMAL)
        self._set_busy(False, "修复完成")
        messagebox.showinfo(
            "修复完成",
            f"操作：{result.operation}\n修改：{result.changed_count} 条\n备份：{result.backup_directory}",
        )
        self.scan()

    def open_last_backup(self) -> None:
        if self.last_backup and self.last_backup.is_dir():
            os.startfile(self.last_backup)  # type: ignore[attr-defined]


def main() -> None:
    try:
        app = RepairApp()
        app.mainloop()
    except RepairError as exc:
        messagebox.showerror("Codex 对话修复工具", str(exc))


if __name__ == "__main__":
    main()

