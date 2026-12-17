"""Run python -B tests/network_recovery_browser.py after building the frontend.

Use a temporary Edge profile and a disposable workbench. Mock the local proxy.
This never contacts a proxy, calls a model, or writes real settings.
"""

import argparse
from base64 import b64decode
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from history_browser import EDGE, ROOT, browser, create_server, disposable_profile
from workbench.network_recovery import load_settings, save_settings


OPEN = ".library-page .recovery-open"
WAIT = ".recovery-dialog input[name=wait_s]"
SWITCH = ".recovery-dialog input[name=enabled]"
SAVE = ".recovery-dialog .primary-button"
CLOSE = ".recovery-dialog .dialog-actions .secondary-button"
REFRESH = ".recovery-route button"


def fill(tab, selector, text):
    field = "document.querySelector(" + json.dumps(selector) + ")"
    tab.js(f"{field}.focus(); {field}.select()")
    tab.call("Input.insertText", text=text)
    tab.until(f"{field}.value === {json.dumps(text)}")


def capture(tab, name):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    assert tab.js("""[...document.querySelectorAll('.recovery-dialog, .safety-content, .task-safety, .page-header, .v3-background, .mode-options')]
                  .every(e => e.scrollWidth <= e.clientWidth + 1 && e.getBoundingClientRect().right <= innerWidth + 1)"""), name
    if tab.args.screenshots:
        image = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"recovery-{name}.png").write_bytes(b64decode(image["data"]))


def safety_entry(tab, server):
    # A direct link and the permanent navigation item open the same dialog.
    tab.size(1280, 830)
    tab.until("document.querySelector('.recovery-dialog[open] input[name=wait_s]')?.value === '120'")
    tab.until("document.querySelector('.rail-safety')?.textContent === '安全模式与网络'")
    assert tab.js("document.querySelector('.safety-explain').innerText.includes('安全模式')")
    assert tab.js("document.querySelector('.safety-explain').innerText.includes('独立后台')")
    assert str(server.clients.timeout) + " 秒" in tab.js("document.querySelector('.safety-explain').innerText")
    assert tab.js("document.querySelector('.recovery-enable input').checked")
    tab.click(CLOSE)
    tab.until("!location.hash && !document.querySelector('dialog[open]')")
    tab.click('.rail-navigation [title="后台任务中心"]')
    tab.until("document.querySelector('.task-safety .safety-network')?.innerText.includes('120 秒')")
    assert not tab.js("!!document.querySelector('.independent-alert')")
    capture(tab, 'safety-entry')
    tab.click(".rail-safety")
    tab.until("document.querySelector('.recovery-dialog input[name=enabled]')?.checked")
    capture(tab, 'safety-panel')
    tab.click(".mode-link")
    tab.until("document.querySelector('#run-mode input[value=safe]')?.checked && document.activeElement.name === 'run-mode'")
    tab.until("document.querySelector('#run-mode .safety-network').innerText.includes('120 秒')")
    assert tab.js("document.querySelector('#run-mode input[value=independent]').checked === false")
    tab.click(".mode-jump")
    tab.until("document.querySelector('#run-mode').getBoundingClientRect().bottom < innerHeight")
    capture(tab, 'run-safe')
    tab.click("#run-mode label:last-child")
    tab.until("document.querySelector('#run-mode input[value=independent]').checked")
    assert tab.js("document.querySelector('#run-mode .mode-hint').innerText.includes('仅本次')")
    tab.click("#run-mode .safety-network")
    tab.until("document.querySelector('.recovery-dialog input[name=wait_s]')?.value === '120'")
    fill(tab, WAIT, "0")
    assert tab.js("document.querySelector('.recovery-dialog .mode-link').disabled")
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog .pass-text')")
    tab.click(CLOSE)
    tab.until("document.querySelector('#run-mode .safety-network').innerText.includes('断线即停')")
    assert tab.js("document.querySelector('#run-mode input[value=independent]').checked")
    assert load_settings(server.store) == {"enabled": True, "wait_s": 0}
    tab.click("#run-mode .safety-network")
    tab.until("document.querySelector('.recovery-dialog input[name=wait_s]')?.value === '0'")
    fill(tab, WAIT, "120")
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog .pass-text')")
    tab.click(".mode-link")
    tab.until("document.activeElement.value === 'independent'")
    assert not server.store.list_v3_sessions()
    tab.size(390, 844)
    tab.click(".mode-jump")
    capture(tab, 'run-independent-mobile')
    tab.click("#run-mode label:first-child")
    tab.until("document.querySelector('#run-mode input[value=safe]').checked")
    tab.size(1024, 480)
    tab.click(".rail-safety")
    tab.until("document.querySelector('.recovery-dialog input[name=wait_s]')?.value === '120'")
    tab.click(".safety-content summary")
    capture(tab, "safety-short")
    assert tab.js("document.querySelector('.recovery-dialog .primary-button').getBoundingClientRect().bottom <= innerHeight")
    tab.click(CLOSE)
    tab.size(1280, 830)
    assert load_settings(server.store) == {"enabled": True, "wait_s": 120}
    assert not server.store.list_v3_sessions()


def exercise(tab):
    tab.until("document.querySelector('.rail-navigation button')")
    tab.js("""(() => {
      const original = window.fetch.bind(window)
      window.networkWrites = []
      let config = { enabled:false, wait_s:120 }
      window.route = { available:true, automatic:false, message:'已检测到本地代理。' }
      window.fetch = async (url, options) => {
        if (url !== '/api/network-recovery') return original(url, options)
        if (options.method === 'PUT') {
          const update = JSON.parse(options.body)
          window.networkWrites.push(update)
          if (window.failSave) return Response.json({error:'模拟保存失败'}, {status:400})
          config = update
        }
        return Response.json({...config, route:window.route})
      }
      document.querySelector('.rail-navigation button').click()
    })()""")
    tab.until("document.querySelector('.library-form input')")
    fill(tab, ".library-form input", "未提交的模型名称")
    tab.click(OPEN)
    tab.until(f"document.querySelector('{WAIT}')?.value === '120'")
    assert not tab.js(f"document.querySelector('{SWITCH}').checked")
    assert tab.js(f"document.querySelector('{SAVE}').disabled")
    tab.click(SWITCH)
    for value in ("-1", "1.5", "2147483648"):
        fill(tab, WAIT, value)
        tab.until(f"document.querySelector('{SAVE}').disabled")
    fill(tab, WAIT, "90")
    tab.js("window.route = { available:true, automatic:true, message:'本机采用自动选路。' }")
    tab.click(REFRESH)
    tab.until("document.querySelector('.recovery-route').textContent.includes('切换节点')")
    assert tab.js(f"document.querySelector('{WAIT}').value === '90'")
    capture(tab, "desktop")
    tab.js("window.failSave = true")
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog [role=alert]')?.textContent === '模拟保存失败'")
    tab.js("window.failSave = false")
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog .pass-text')")
    assert tab.js("window.networkWrites.at(-1)") == {"enabled": True, "wait_s": 90}
    tab.click(CLOSE)
    assert tab.js("document.querySelector('.library-form input').value === '未提交的模型名称'")
    tab.choose(".theme-toggle select", "dark")
    tab.size(390, 844)
    tab.js("window.route = { available:false, automatic:false, message:'系统代理已关闭。' }")
    tab.click(OPEN)
    tab.until(f"document.querySelector('{WAIT}')?.value === '90'")
    assert tab.js(f"document.querySelector('{SWITCH}').checked")
    assert tab.js("document.querySelector('.recovery-route').textContent.includes('系统代理已关闭')")
    fill(tab, WAIT, "0")
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog .pass-text')")
    assert tab.js("window.networkWrites.at(-1)") == {"enabled": True, "wait_s": 0}
    capture(tab, "mobile")
    tab.click(SWITCH)
    tab.click(CLOSE)
    tab.click(OPEN)
    tab.until(f"document.querySelector('{WAIT}')?.value === '0'")
    assert tab.js(f"document.querySelector('{SWITCH}').checked")
    tab.click(SWITCH)
    tab.click(SAVE)
    tab.until("document.querySelector('.recovery-dialog .pass-text')")
    assert tab.js("window.networkWrites.at(-1)") == {"enabled": False, "wait_s": 0}
    tab.click(CLOSE)
    assert tab.js("document.querySelector('.library-form input').value === '未提交的模型名称'")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60, help="Seconds per test UI condition or browser operation")
    args = parser.parse_args()
    if not (ROOT / "frontend/dist/index.html").is_file():
        parser.error("Build frontend/dist before running this test.")
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with disposable_profile(args.timeout) as folder:
        with create_server(folder / "workbench.sqlite3", port=0, registry_path=folder / "registry.json") as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                save_settings(server.store, {"enabled": True, "wait_s": 120})
                with patch("workbench.proxy_route.snapshot", return_value=SimpleNamespace(automatic=False)), \
                        browser(folder, f"http://127.0.0.1:{server.server_port}/#safety", args) as tab:
                    safety_entry(tab, server)
                    exercise(tab)
            finally:
                server.shutdown()
                thread.join()
    print("Safety UI passed: sidebar, direct link, tasks, per-run choices, 120s, 0s, validation, failure, cancel, drafts and layouts.")


if __name__ == "__main__":
    main()
