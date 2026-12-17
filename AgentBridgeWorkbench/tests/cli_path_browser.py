"""Exercise the built CLI path UI in a disposable workbench, without executing a model."""

import argparse
from base64 import b64decode
from contextlib import ExitStack
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guide_browser import choose, FIRST
from history_browser import EDGE, ROOT, browser, create_server, disposable_profile
from network_recovery_browser import fill
from workbench.adapters import AdapterRegistry


FIELD = '.library-cli-path input'
CHECK = '.library-cli-line button'
NAME = '.library-form .form-pair input'
STATUS = "document.querySelector('.library-cli-line')?.innerText"


def capture(tab, label):
    tab.js("document.querySelector('.library-cli-path').scrollIntoView({block: 'center'})")
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    overflow = tab.js("""[...document.querySelectorAll('.library-cli-path, .library-cli-line, .library-form')]
        .filter(e => e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().right > innerWidth + 1)
        .map(e => [e.className, e.clientWidth, e.scrollWidth, e.getBoundingClientRect().right])""")
    assert not overflow, (label, overflow)
    if tab.args.screenshots:
        clip = tab.js("""(() => {
            const r = document.querySelector('.library-cli-path').getBoundingClientRect()
            return { x: r.x-8+scrollX, y: r.y-10+scrollY, width:r.width+16, height:r.height+20, scale:1.5 }
        })()""")
        image = tab.call("Page.captureScreenshot", format="png", fromSurface=True, clip=clip)
        (tab.args.screenshots / f"cli-{label}.png").write_bytes(b64decode(image["data"]))


def exercise(tab, server, old, new):
    tab.size(1340, 900)
    choose(tab, 'models')
    tab.click(FIRST)
    tab.click('.library-card:has([title="Astra 6.3"])')
    tab.until(STATUS + "?.includes('跟随 Codex 桌面端更新')")
    assert tab.js(f"document.querySelector('{FIELD}').value") == str(old)
    assert tab.js(STATUS + ".includes('已找到')")
    original = server.registry.path.read_bytes()
    record = server.store.get_model_card("fixture")
    fill(tab, NAME, '未保存的名字')
    old.unlink()
    new.parent.mkdir()
    new.write_bytes(b'fixture')
    tab.click(CHECK)
    tab.until(f"document.querySelector('{FIELD}').value === {json.dumps(str(new))}")
    tab.until("document.querySelector('.library-form p[role=status]')?.innerText.includes('未调用模型')")
    assert tab.js("document.querySelector('.library-cli-path').innerText.includes('无需重新保存')")
    assert tab.js(f"document.querySelector('{NAME}').value") == '未保存的名字'
    assert tab.js("document.querySelector('.library-form > label input').value") == 'gpt-6.3-astra'
    assert tab.js("document.querySelector('.library-cli-path code').textContent") == new.parent.name
    capture(tab, 'relocated')
    tab.size(390, 820)
    capture(tab, 'mobile')
    new.unlink()
    tab.click(CHECK)
    tab.until(STATUS + "?.includes('未找到')")
    tab.until("document.querySelector('.library-form p[role=alert]')?.innerText.includes('未找到')")
    assert not tab.js("document.querySelector('.library-cli-path code')")
    capture(tab, 'missing')
    assert server.registry.path.read_bytes() == original
    assert server.store.get_model_card("fixture") == record
    new.write_bytes(b'fixture')
    tab.click(CHECK)
    tab.until(STATUS + "?.includes('已找到')")
    # Clearing and saving must keep automatic selection, even with a concrete detection.
    with patch.dict(os.environ, CODEX_CLI_PATH=str(new)):
        fill(tab, FIELD, '')
        tab.until("!document.querySelector('.library-cli-line')")
        tab.click('.library-actions .primary-button')
        tab.until(STATUS + "?.includes('自动查找')")
        tab.until("document.querySelector('.library-form p[role=status]')?.innerText.includes('已保存')")
        assert tab.js(f"document.querySelector('{FIELD}').value") == ''
        assert tab.js("document.querySelector('.library-cli-path > small').textContent") == str(new)
        assert server.store.get_model_card('fixture')['executable'] == 'codex'
        tab.until(f"[...document.querySelectorAll('.environment-cli-list code')].some(e => "
                  f"e.textContent === {json.dumps(str(new))})")
        capture(tab, 'automatic')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', default=EDGE)
    parser.add_argument('--timeout', type=float, default=60, help='Seconds per browser operation or condition')
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    if not (ROOT / 'frontend/dist/index.html').is_file():
        parser.error('Build frontend/dist before running this test.')
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with disposable_profile(args.timeout) as folder, ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, LOCALAPPDATA=str(folder), CODEX_CLI_PATH=""))
        stack.enter_context(patch("workbench.workspace_guard._home", return_value=folder / 'guard'))
        stack.enter_context(patch("workbench.proxy_route.snapshot", return_value=SimpleNamespace(automatic=False)))
        runner = Mock(side_effect=AssertionError("a path check must not execute a model"))
        server = stack.enter_context(create_server(
            folder / 'workbench.sqlite3', port=0, registry_path=folder / 'registry.json',
            adapter_registry=AdapterRegistry(process_runner=runner)))
        root = folder / 'OpenAI' / 'Codex' / 'bin'
        old, new = (root / (digit * 16) / 'codex.exe' for digit in '12')
        old.parent.mkdir(parents=True)
        old.write_bytes(b'fixture')
        server.create_model_card({"id": "fixture", "name": "Astra 6.3", "provider": "codex_cli",
                                  "model_id": "gpt-6.3-astra", "executable": str(old), "effort": "ultra"})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with browser(folder, f'http://127.0.0.1:{server.server_port}/#guide', args) as tab:
                exercise(tab, server, old, new)
        finally:
            server.shutdown()
            thread.join()
        runner.assert_not_called()
    print("CLI UI passed: relocated, missing, restored, automatic, mobile, preserves draft and no model calls.")


if __name__ == "__main__":
    main()
