"""Offline AgentBridge history reader. All data access goes through the read-only store."""

import argparse
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import font, messagebox, ttk


PAPER, MIST, BORDER = "#ffffff", "#f1f5f9", "#dce4ee"
INK, SLATE, BLUE, TEAL = "#0f172a", "#475569", "#1d4ed8", "#0f766e"
HOSTS = {"": "全部来源", "antigravity": "Antigravity 桌面端", "antigravity-cli": "Antigravity CLI", "codex": "Codex"}
ROLES = {"": "全部角色", "user": "用户", "assistant": "模型"}
PAGE_SIZE = 50


def local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, TypeError, ValueError):
        return "时间未知"


def single_line(value):
    return " ".join((value or "").split())


class HistoryView:
    def __init__(self, root, store):
        self.root, self.store = root, store
        self.rows, self.total, self.offset, self.index = [], 0, 0, -1
        self.filters = {}
        self.query = tk.StringVar(root)
        self.current_body = ""
        root.title("AgentBridge  ·  历史检索")
        root.configure(bg=MIST)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        scale = max(0.8, min(root.winfo_fpixels("1i") / 96, sw / 940, sh / 630))
        self.px = px = lambda n: round(n * scale)
        width, height = min(px(1260), int(sw * .95)), min(px(820), int(sh * .88))
        root.geometry(f"{width}x{height}+{(sw-width)//2}+{(sh-height)//3}")
        root.minsize(min(px(850), width), min(px(490), height))

        def face(size, bold=False):
            return font.Font(root=root, family="Microsoft YaHei UI", size=-px(size),
                             weight="bold" if bold else "normal")

        self.base, self.small, self.heading = face(14), face(13), face(16, True)
        self.strong, self.body, self.brand = face(14, True), face(16), face(20, True)
        root.option_add("*TCombobox*Listbox.font", self.base)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TButton", background=PAPER, foreground=INK, font=self.base,
                        bordercolor=BORDER, lightcolor=PAPER, darkcolor=PAPER, padding=(px(11), px(5)))
        style.map("TButton", background=[("active", "#eef4ff")], foreground=[("disabled", "#94a3b8")])
        style.configure("Search.TButton", foreground=PAPER, background=BLUE,
                        bordercolor=BLUE, lightcolor=BLUE, darkcolor=BLUE, font=self.strong)
        style.map("Search.TButton", background=[("active", "#1e40af")])
        style.configure("TCombobox", padding=(px(6), px(4)), bordercolor=BORDER, arrowsize=px(13))
        style.map("TCombobox", fieldbackground=[("readonly", PAPER)], foreground=[("readonly", INK)])
        style.configure("Treeview", font=self.base, rowheight=self.base.metrics("linespace")*3+px(16),
                        background=PAPER, fieldbackground=PAPER, foreground=SLATE, borderwidth=0)
        style.map("Treeview", background=[("selected", "#e5efff")], foreground=[("selected", BLUE)])
        style.configure("Vertical.TScrollbar", arrowsize=px(12), borderwidth=0, background=BORDER,
                        troughcolor=PAPER, lightcolor=BORDER, darkcolor=BORDER)

        toolbar = tk.Frame(root, bg=PAPER, padx=px(18), pady=px(13))
        toolbar.pack(fill="x")
        toolbar.grid_columnconfigure(1, weight=1)
        self.label(toolbar, "历史检索", self.brand, INK).grid(row=0, column=0, padx=(0, px(22)))
        self.entry = tk.Entry(toolbar, font=self.body, bg="#f8fafc", fg=INK, relief="flat",
                              highlightthickness=1, highlightbackground=BORDER, highlightcolor=BLUE,
                              insertbackground=BLUE, width=15)
        self.entry.configure(textvariable=self.query)
        self.entry.grid(row=0, column=1, sticky="ew", ipady=px(6))
        self.entry.bind("<Return>", lambda e: self.search())
        ttk.Button(toolbar, text="搜索", style="Search.TButton", command=self.search, width=6).grid(
            row=0, column=2, padx=px(8))
        ttk.Button(toolbar, text="重置", command=self.reset, width=5).grid(row=0, column=3)
        filters = tk.Frame(toolbar, bg=PAPER)
        filters.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(px(11), 0))

        def choice(title, options, width):
            self.label(filters, title, self.small).pack(side="left", padx=(0, px(6)))
            box = ttk.Combobox(filters, values=options, font=self.base, width=width, state="readonly")
            box.current(0)
            box.pack(side="left", padx=(0, px(16)))
            box.bind("<<ComboboxSelected>>", lambda e: self.search())
            return box

        self.project = choice("项目", ["全部项目", *store.projects()], 22)
        self.host = choice("来源", list(HOSTS.values()), 18)
        self.role = choice("角色", list(ROLES.values()), 9)
        self.label(filters, "本机只读  ·  Ctrl+F 搜索", self.small, TEAL).pack(side="right")

        panels = tk.PanedWindow(root, orient="horizontal", borderwidth=0, bg=MIST,
                                sashwidth=px(10), sashrelief="flat", showhandle=False)
        panels.pack(expand=True, fill="both", padx=px(14), pady=px(12))
        left = tk.Frame(panels, bg=PAPER)
        right = tk.Frame(panels, bg=PAPER)
        panels.add(left, width=min(px(375), round(width*.35)), minsize=px(230), stretch="never")
        panels.add(right, minsize=px(430), stretch="always")

        self.count = self.label(left, "", self.heading, INK)
        self.count.pack(anchor="w", padx=px(14), pady=px(10))
        pages = tk.Frame(left, bg=PAPER, pady=px(8))
        pages.pack(side="bottom", fill="x", padx=px(8))
        self.prev_page = ttk.Button(pages, text="上一页", width=5, command=lambda: self.page(-1))
        self.prev_page.pack(side="left")
        self.next_page = ttk.Button(pages, text="下一页", width=5, command=lambda: self.page(1))
        self.next_page.pack(side="right")
        self.page_count = self.label(pages, "", self.small)
        self.page_count.pack(expand=True)
        self.results = ttk.Treeview(left, columns=("item",), show="", selectmode="browse", height=1)
        self.results.column("item", width=px(200), anchor="w", stretch=True)
        self.scrolled(left, self.results)
        self.results.bind("<<TreeviewSelect>>", self.on_selection)
        self.results.bind("<Configure>", self.resize_results)

        head = tk.Frame(right, bg=PAPER, padx=px(16), pady=px(10))
        head.pack(fill="x")
        caption = tk.Frame(head, bg=PAPER)
        caption.pack(fill="x")
        self.copy_id = ttk.Button(caption, text="复制会话 ID", width=10, command=self.copy_cid)
        self.copy_id.pack(side="right", padx=(px(6), 0))
        self.title = self.label(caption, "", self.heading, INK)
        self.title.pack(side="left", fill="x", expand=True)
        self.detail = self.label(head, "", self.small)
        self.detail.pack(fill="x", pady=(px(3), 0))
        self.classification = self.label(head, "", self.small, TEAL)
        self.classification.pack(fill="x")
        tk.Frame(right, bg=BORDER, height=1).pack(fill="x")
        actions = tk.Frame(right, bg=PAPER, padx=px(10), pady=px(9))
        actions.pack(side="bottom", fill="x")
        self.prev_item = ttk.Button(actions, text="上一条", width=5, command=lambda: self.move(-1))
        self.prev_item.pack(side="left")
        self.next_item = ttk.Button(actions, text="下一条", width=5, command=lambda: self.move(1))
        self.next_item.pack(side="left", padx=px(6))
        self.jump = ttk.Button(actions, text="定位原文", width=8, command=self.locate)
        self.jump.pack(side="left")
        self.copy_button = ttk.Button(actions, text="复制当前消息", width=10, command=self.copy)
        self.copy_button.pack(side="right")
        self.notice = self.label(actions, "", self.small, TEAL)
        self.notice.pack(side="right", padx=px(6))
        tk.Frame(right, bg=BORDER, height=1).pack(side="bottom", fill="x")
        self.reader = tk.Text(right, bg=PAPER, fg=INK, font=self.body, borderwidth=0, padx=px(18),
                              pady=px(8), wrap="char", spacing2=px(3), spacing3=px(3),
                              width=1, height=1, state="disabled", exportselection=False)
        self.scrolled(right, self.reader)
        for role, color in (("user", TEAL), ("assistant", BLUE)):
            self.reader.tag_configure(role, font=self.strong, foreground=color, spacing1=px(12))
        self.reader.tag_configure("current", background="#e9f1ff")
        self.reader.tag_configure("meta", font=self.small, foreground=SLATE)
        self.reader.tag_configure("hit", background="#fde68a", foreground=INK)
        self.reader.tag_raise("sel")
        root.bind("<Control-f>", self.focus_query)
        root.bind("<Control-Down>", lambda e: self.move(1))
        root.bind("<Control-Up>", lambda e: self.move(-1))
        self.search()
        self.focus_query()
        root.after_idle(self.locate)

    def label(self, parent, text, face, color=SLATE):
        return tk.Label(parent, text=text, bg=PAPER, fg=color, font=face, anchor="w", padx=0, pady=0)

    @staticmethod
    def scrolled(parent, view):
        bar = ttk.Scrollbar(parent, orient="vertical", command=view.yview)
        bar.pack(side="right", fill="y")
        view.configure(yscrollcommand=bar.set)
        view.pack(fill="both", expand=True)

    def focus_query(self, _event=None):
        self.entry.focus_set()
        self.entry.selection_range(0, "end")
        return "break"

    def reset(self):
        self.query.set("")
        for widget in (self.project, self.host, self.role):
            widget.current(0)
        self.search()
        self.focus_query()

    def search(self):
        selected_project = self.project.get()
        choices = ["全部项目", *self.store.projects()]
        self.project.configure(values=choices)
        self.project.current(choices.index(selected_project) if selected_project in choices else 0)
        self.filters = dict(query=self.query.get().strip(),
                            project=self.project.get() if self.project.current() else "",
                            host=list(HOSTS)[self.host.current()], role=list(ROLES)[self.role.current()])
        self.load_page(0)

    def page(self, delta):
        target = self.offset + PAGE_SIZE * delta
        if 0 <= target < self.total:
            self.load_page(target)

    def load_page(self, offset, last=False):
        self.offset, self.index = offset, -1
        self.results.delete(*self.results.get_children())
        try:
            self.total, self.rows = self.store.search(**self.filters, limit=PAGE_SIZE, offset=offset)
        except (sqlite3.Error, OSError, ValueError):
            self.total, self.rows = 0, []
            self.clear("检索未完成，请检查历史库是否可用。")
        else:
            if not self.rows:
                self.clear("没有符合条件的消息。可以更换关键词或重置筛选。")
        self.count.config(text=(f"消息命中   {self.total:,} 条" if self.filters["query"]
                                else f"会话   {self.total:,} 个"))
        pages = (self.total + PAGE_SIZE - 1) // PAGE_SIZE
        self.page_count.config(text=f"{offset // PAGE_SIZE + 1 if pages else 0} / {pages}")
        self.prev_page.config(state="normal" if offset else "disabled")
        self.next_page.config(state="normal" if offset + len(self.rows) < self.total else "disabled")
        for i, row in enumerate(self.rows):
            self.results.insert("", "end", iid=str(i), values=(self.card(row),))
        if self.rows:
            self.select(len(self.rows) - 1 if last else 0)
        self.navigation()

    def card(self, row):
        width = max(self.results.winfo_width(), self.px(180)) - self.px(20)

        def shorten(value):
            text = single_line(value)
            if self.base.measure(text) <= width:
                return text
            low, high = 0, len(text)
            while high - low > 1:
                mid = (low + high) // 2
                if self.base.measure(text[:mid] + "…") <= width:
                    low = mid
                else:
                    high = mid
            return text[:low] + "…"

        header = f"{HOSTS[row['host']]}  ·  {ROLES[row['role']]}   {local_time(row['created_at'])}"
        return "\n".join(shorten(value) for value in (
            header, row.get("title") or row["cid"], row.get("snippet") or "（无文字）"))

    def resize_results(self, _event):
        for i, row in enumerate(self.rows):
            self.results.item(str(i), values=(self.card(row),))

    def navigation(self):
        for btn, enabled in ((self.prev_item, self.index >= 0 and self.offset + self.index > 0),
                             (self.next_item, self.index >= 0 and self.offset + self.index + 1 < self.total),
                             (self.copy_id, self.index >= 0), (self.copy_button, bool(self.current_body)),
                             (self.jump, self.index >= 0 and bool(self.title["text"]))):
            btn.config(state="normal" if enabled else "disabled")

    def move(self, delta):
        i = self.index + delta
        if 0 <= i < len(self.rows):
            self.select(i)
        elif 0 <= self.offset + i < self.total:
            self.load_page(self.offset + delta * PAGE_SIZE, last=delta < 0)
        return "break"

    def select(self, index):
        key = str(index)
        self.results.selection_set(key)
        self.results.focus(key)
        self.results.see(key)
        self.on_selection()

    def on_selection(self, _event=None):
        selected = self.results.selection()
        if not selected or int(selected[0]) == self.index:
            return
        self.index = int(selected[0])
        row = self.rows[self.index]
        try:
            messages = self.store.messages(row["cid"])
        except (sqlite3.Error, OSError, ValueError):
            self.clear("无法读取此会话。请重新检索。")
            return
        self.notice.config(text="")
        self.title.config(text=single_line(row.get("title")) or row["cid"])
        self.detail.config(text=f"{HOSTS[row['host']]}  ·  {row['cid']}  ·  共 {len(messages)} 条可见消息")
        self.classification.config(text=f"{row['project']}   ·   {single_line(row.get('basis'))}")
        self.render(row["mid"], messages)
        self.navigation()

    def clear(self, reason):
        self.current_body = ""
        for label in (self.title, self.detail, self.classification, self.notice):
            label.config(text="")
        self.reader.config(state="normal")
        self.reader.delete("1.0", "end")
        self.reader.insert("end", reason, "meta")
        self.reader.config(state="disabled")
        self.navigation()

    def render(self, mid, messages):
        view, query = self.reader, self.filters["query"]
        view.config(state="normal")
        view.delete("1.0", "end")
        self.current_body = ""
        anchor = "1.0"
        for msg in messages:
            selected = msg["mid"] == mid
            role = msg["role"]
            title = "  ·  ".join(filter(None, (ROLES[role], msg.get("model"), local_time(msg["created_at"]),
                                                 f"原文第 {msg['line']} 行")))
            if selected:
                anchor = view.index("end-1c")
                self.current_body = msg.get("body") or ""
                title = "当前   " + title
            view.insert("end", title + "\n", (role, "current") if selected else (role,))
            notes = []
            if msg.get("media_count"):
                notes.append(f"{msg['media_count']} 个附件引用")
            if msg.get("clipped"):
                notes.append("源日志标记了截断")
            if msg.get("status") not in (None, "", "DONE"):
                notes.append(f"状态 {msg['status']}")
            if notes:
                view.insert("end", "  ·  ".join(notes) + "\n", "meta")
            start = view.index("end-1c")
            view.insert("end", msg.get("body") or "（无文字）", ())
            if selected and query:
                length = tk.IntVar(self.root)
                pos = view.search(query, start, stopindex="end-1c", exact=True, nocase=True, count=length)
                if pos:
                    view.tag_add("hit", pos, f"{pos}+{length.get()}c")
                    anchor = pos
            view.insert("end", "\n\n", ())
        view.mark_set("target", anchor)
        view.config(state="disabled")
        self.locate()

    def locate(self):
        if "target" in self.reader.mark_names():
            self.reader.see("target")

    def copy_cid(self):
        if self.index >= 0:
            self.copy_text(self.rows[self.index]["cid"])

    def copy(self):
        if self.current_body:
            self.copy_text(self.current_body)

    def copy_text(self, value):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.notice.config(text="已复制")


def build_ui(root, store):
    return HistoryView(root, store)


def main():
    if __package__:
        from .history_store import DEFAULT_DB, History
    else:
        from history_store import DEFAULT_DB, History
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    store = None
    try:
        store = History(args.db)
        build_ui(root, store)
        root.mainloop()
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        messagebox.showerror("历史检索", "无法打开历史库，请确认已经生成可用的本地历史库。", parent=root)
        return 1
    finally:
        if store is not None:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
