"""Headless memory-center smoke test with disposable, fully synthetic conversations."""

import argparse
from base64 import b64decode
from pathlib import Path
import threading
from unittest.mock import patch

from history_browser import EDGE, PROJECTS, browser, create_server, disposable_profile, make_fixture
from projects_browser import button, save_project


def capture(tab, name):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    sizes = tab.js("""[...document.querySelectorAll('.mc-page,.mc-meta,.mc-confirm,.mc-states,.mc-note-filter,.mc-filters,.mc-detail,.mc-notes,.mc-evidence,.memory-filters')].map(e => [e.className,e.scrollWidth-e.clientWidth]).concat([['page',document.documentElement.scrollWidth-innerWidth]])""")
    if tab.args.screenshots:
        png = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"center-{name}.png").write_bytes(b64decode(png["data"]))
    assert all(width <= 1 for _, width in sizes), (name, sizes)


def status(tab, key, count):
    node = f"""document.querySelector('.mc-states [data-state="{key}"] strong')"""
    tab.until(f"{node}?.textContent === '{count}' && document.querySelector('.mc-page .history-panes,.mc-page .history-state strong')")


def choose_state(tab, key):
    tab.click(f'.mc-states button[data-state="{key}"]')
    tab.until(f"""document.querySelector('.mc-states button[data-state="{key}"][aria-pressed=true]')""")


def exercise(tab):
    tab.size(1366, 820)
    status(tab, "active", 28)
    tab.until("document.querySelector('.mc-detail')?.innerText.includes('份共享')")
    assert tab.js("!!document.querySelector('.rail-navigation button[title=记忆管理中心]')")
    capture(tab, "all")
    tab.choose('.mc-filters select[aria-label="项目"]', PROJECTS[0])
    tab.rows(14)
    tab.choose('.mc-filters select[aria-label="来源"]', 'antigravity')
    tab.rows(7)
    tab.search("报告必须")
    tab.rows(1)
    button(tab, "查看原文", ".mc-detail")
    tab.until("document.querySelector('.history-transcript')?.textContent.includes('使用英文')")
    assert not tab.js("!!document.querySelector('.history-continuation')")
    button(tab, "返回会话详情")
    button(tab, "本地归档")
    status(tab, "archived", 1)
    tab.rows(0)
    choose_state(tab, "archived")
    tab.rows(1)
    button(tab, "查看关联记忆")
    tab.rows(2)
    tab.until("document.querySelector('.mc-evidence')?.innerText.includes('不参与引用')")
    assert not tab.js("!!document.querySelector('.memory-detail textarea')")
    capture(tab, "held")
    tab.click(".mc-evidence button")
    tab.until("document.querySelector('.history-message[data-selected=true]')?.textContent.includes('报告必须')")
    button(tab, "返回记忆")
    tab.click('.mc-note-filter input')
    tab.until("document.querySelector('.mc-page .history-state strong') && !document.querySelector('.mc-page [role=alert]')")
    tab.rows(0)
    tab.click('.mc-note-filter input')
    tab.rows(2)
    button(tab, "会话管理", ".history-tabs")
    choose_state(tab, "archived")
    tab.rows(1)
    button(tab, "恢复会话")
    status(tab, "active", 28)
    choose_state(tab, "active")
    tab.search("报告必须")
    tab.rows(1)
    button(tab, "移入回收站")
    button(tab, "取消", ".mc-confirm")
    button(tab, "移入回收站")
    button(tab, "确认移入回收站")
    status(tab, "trash", 1)
    choose_state(tab, "trash")
    tab.rows(1)
    button(tab, "恢复会话")
    status(tab, "trash", 0)
    choose_state(tab, "active")
    tab.rows(1)
    button(tab, "移入回收站")
    button(tab, "确认移入回收站")
    status(tab, "trash", 1)
    choose_state(tab, "trash")
    tab.rows(1)
    tab.choose(".theme-toggle select", "dark")
    # A desktop preview is implicit. Explicitly select this row before changing
    # viewports so the narrow layout keeps the user's intended conversation open.
    tab.click(".history-row")
    button(tab, "永久删除…")
    tab.until("document.querySelector('.mc-confirm')?.textContent.includes('2 条仅来自')")
    tab.js("document.querySelector('.mc-confirm input').focus()")
    tab.call("Input.insertText", text="删除")
    tab.until("document.querySelector('.mc-confirm input')?.value === '删除'")
    assert tab.js("document.querySelector('.mc-confirm .mc-danger').disabled")
    capture(tab, "trash-dark")
    tab.size(390, 844)
    tab.until("matchMedia('(max-width: 900px)').matches && document.querySelector('.mc-detail')")
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    tab.until("document.querySelector('.mc-confirm input')?.value === '删除'")
    assert tab.js("document.querySelector('.mc-confirm .mc-danger').disabled")
    tab.js("document.querySelector('.mc-confirm input').select()")
    tab.call("Input.insertText", text="永久删除")
    tab.until("document.querySelector('.mc-confirm button.mc-danger:enabled')")
    capture(tab, "confirm-phone")
    button(tab, "确认永久删除")
    status(tab, "trash", 0)
    tab.until("document.querySelector('.memory-notice')?.textContent.includes('不会再次导入')")
    choose_state(tab, "active")
    tab.rows(0)
    button(tab, "重置")
    tab.rows(24)
    capture(tab, "phone")
    tab.click(".history-row")
    tab.until("document.querySelector('.mc-detail')")
    capture(tab, "detail-phone")
    button(tab, "手工记忆", ".history-tabs")
    tab.until("document.querySelector('.mc-notes')?.innerText.includes('排班日期')")
    capture(tab, "notes-phone")
    tab.size(1366, 820)
    button(tab, "管理记录", ".mc-notes")
    tab.until("document.querySelector('.pc-context progress')")
    tab.click('.rail-navigation button[title="记忆管理中心"]')
    status(tab, "active", 27)
    button(tab, "提取的记忆", ".history-tabs")
    tab.until("document.querySelector('.mc-page .history-state strong') && !document.querySelector('.mc-page [role=alert]')")
    tab.click('.mc-note-filter input')
    tab.until("document.querySelector('.mc-page .history-state strong') && !document.querySelector('.mc-page [role=alert]')")
    tab.rows(0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with disposable_profile(args.timeout) as folder, patch("workbench.workspace_guard._home", return_value=folder / "lease"):
        make_fixture(folder)
        root = folder / "project"
        root.mkdir()
        with create_server(folder / "workbench.sqlite3", port=0, registry_path=folder / "registry.json") as server:
            save_project(server.runtime, dict(id="market", name="市集", workdir=str(root), goal="核对排班日期"))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with browser(folder, f"http://127.0.0.1:{server.server_port}/#memory", args) as tab:
                    try:
                        exercise(tab)
                    except Exception:
                        print(tab.js("document.body.innerText").replace("\n", " ")[-900:])
                        raise
            finally:
                server.shutdown()
                worker.join()
    print("Memory center passed: archive, restore, review scope, source read, trash, purge, projects, phone and dark mode.")


if __name__ == "__main__":
    main()
