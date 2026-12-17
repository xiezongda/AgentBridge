"""Exercise the built cross-flow UI with an isolated local store and a mock adapter."""

import argparse
from base64 import b64decode
from contextlib import ExitStack
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from guide_browser import EDGE, FIRST, ROOT, browser, choose, create_server, disposable_profile
from projects_browser import button, field
from test_shared_threads import CaptureAdapter, flow, model
from workbench.projects import save_project

SELECT = '#run-flow [aria-label="复用上次任务"]'
PREVIEW = '#run-flow .v3-reuse-receipt'
RECEIPT = '#session-detail .v3-reuse-receipt'


def inspect(tab, selector, name):
    tab.js(f"""document.querySelector('{selector}').scrollIntoView({{block:'center'}})""")
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    overflow = tab.js("""[...document.querySelectorAll('.v3-reuse, .v3-reuse select, .v3-reuse details')]
        .filter(e => e.clientWidth && (e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().right > innerWidth + 1))
        .map(e => [e.className, e.clientWidth, e.scrollWidth])""")
    assert not overflow, overflow
    if tab.args.screenshots:
        shot = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"reuse-{name}.png").write_bytes(b64decode(shot["data"]))


def exercise(tab, server, adapter, source):
    tab.size(1340, 900)
    choose(tab, "reuse")
    tab.click(FIRST)
    template = "[...document.querySelectorAll('.flow-tile-main strong')].find(e => e.innerText === '复查图例')"
    tab.until(template)
    tab.js(template + ".click()")
    tab.until("document.querySelector('#run-flow [aria-label=使用项目绑定] option[value=plot]')")
    field(tab, "使用项目绑定", "plot", select=True, scope="#run-flow")
    tab.until(f"document.querySelector('{SELECT}')?.options.length === 2")
    assert not tab.js(f"document.querySelector('{SELECT}').value")
    field(tab, "用户输入", "只读复查图例遮挡和边距。", scope="#run-flow")
    tab.choose(SELECT, source["session_id"])
    button(tab, "运行前预览", "#run-flow")
    tab.until(f"document.querySelector('{PREVIEW}')?.innerText.includes('Antigravity')")
    tab.click(PREVIEW + ' summary')
    tab.until(f"document.querySelector('{PREVIEW}').innerText.includes('上次完成后变动')")
    tab.click('#run-flow .pc-inset details.pc-details:last-child summary')
    tab.until("document.querySelector('#run-flow .pc-inset').innerText.includes('待核对图例')")
    assert len(adapter.prompts) == 1
    inspect(tab, SELECT, 'selection')
    inspect(tab, PREVIEW, 'preview')
    tab.size(390, 820)
    inspect(tab, PREVIEW, 'mobile')
    tab.size(1340, 900)
    adapter.output = '复查已完成。'
    button(tab, '启动会话', '#run-flow')
    tab.until(f"document.querySelector('{RECEIPT}')?.innerText.includes('收到 2/2 条')")
    tab.until(f"document.querySelector('{SELECT}').value === ''")
    assert len(adapter.prompts) == 2 and '待核对图例' in adapter.prompts[-1][1]
    assert '不应复用' not in adapter.prompts[-1][1]
    assert len(server.store.list_v3_sessions()) == 2
    tab.click(RECEIPT + ' summary')
    inspect(tab, RECEIPT, 'result')
    tab.choose(SELECT, source["session_id"])
    field(tab, "使用项目绑定", "", select=True, scope="#run-flow")
    tab.until(f"document.querySelector('{SELECT}')?.disabled && document.querySelector('{SELECT}').value === ''")
    assert len(adapter.prompts) == 2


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
        stack.enter_context(patch("workbench.workspace_guard._home", return_value=folder / 'guard'))
        stack.enter_context(patch("workbench.proxy_route.snapshot", return_value=SimpleNamespace(automatic=False)))
        adapter = CaptureAdapter('已调整 legend.py 的边距。下一步待核对图例是否还会遮挡坐标。')
        server = stack.enter_context(create_server(folder / 'workbench.sqlite3', port=0, adapter_registry=adapter,
                                                   registry_path=folder / 'registry.json'))
        root = folder / 'plot'
        root.mkdir()
        script = root / 'legend.py'
        script.write_text('before', encoding='utf-8')
        server.store.create_template({'id': 'review_plot', 'name': '复查图例',
                                      'workflow': {**flow(model('review')), 'name': '复查图例'}})
        save_project(server.runtime, dict(id='plot', name='绘图练习', workdir=str(root), flow_id='review_plot'))
        source = server.runtime.start_session({**flow(model('fix')), 'name': '修复图例'}, '原请求不应复用',
                                              project_id='plot', workdir=str(root), harness='Antigravity')
        script.write_text('after fix', encoding='utf-8')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with browser(folder, f'http://127.0.0.1:{server.server_port}/#guide', args) as tab:
                exercise(tab, server, adapter, source)
        finally:
            server.shutdown()
            thread.join()
    print('Delegation UI passed: fresh default, linked preview, file change, prompt, delivery, reset, mobile layout.')


if __name__ == '__main__':
    main()
