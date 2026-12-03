"""Two-button entry point for automatic PDF text repair."""

import sys
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, ttk

from automatic import repair_file


class RepairWindow:
    def __init__(self, root):
        self.root = root
        self.path = None
        self.worker = ThreadPoolExecutor(max_workers=1)
        root.title("PDF 텍스트 복구")
        root.geometry("520x180")
        root.minsize(380, 160)
        frame = ttk.Frame(root, padding=18)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        self.open_btn = ttk.Button(frame, text="PDF 선택", command=self.choose)
        self.open_btn.grid(row=0, column=0, sticky="w")
        self.filename = ttk.Label(frame, text="파일을 선택하세요.", wraplength=330)
        self.filename.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.fix_btn = ttk.Button(
            frame, text="수정", command=self.start, state="disabled"
        )
        self.fix_btn.grid(row=1, column=0, sticky="w", pady=12)
        self.status = ttk.Label(frame, wraplength=460)
        self.status.grid(row=2, column=0, columnspan=2, sticky="w")

    def choose(self):
        name = filedialog.askopenfilename(filetypes=[("PDF 문서", "*.pdf")])
        if name:
            self.select(Path(name))

    def select(self, path):
        self.path = path
        self.filename.configure(text=path.name)
        self.status.configure(text="")
        self.fix_btn.configure(state="normal")

    def start(self):
        if self.path is None or self.fix_btn.instate(["disabled"]):
            return
        self.open_btn.configure(state="disabled")
        self.fix_btn.configure(state="disabled")
        self.status.configure(text="자동 판정 및 수정 중…")
        future = self.worker.submit(repair_file, self.path)
        self.root.after(80, self.finish, future)

    def finish(self, future):
        if not future.done():
            self.root.after(80, self.finish, future)
            return
        try:
            dest, details = future.result()
            message = f"저장 완료 · {dest.name}\n{details}"
        except Exception as exc:
            message = f"수정 실패 · {exc}"
        self.status.configure(text=message)
        self.open_btn.configure(state="normal")
        self.fix_btn.configure(state="normal")


if __name__ == "__main__":
    root = tk.Tk()
    app = RepairWindow(root)
    if len(sys.argv) > 1:
        app.select(Path(sys.argv[1]))
    root.mainloop()
