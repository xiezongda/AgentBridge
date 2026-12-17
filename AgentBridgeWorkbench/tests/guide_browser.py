"""Run python -B tests/guide_browser.py after building frontend/dist.

Uses an empty store, temporary browser profile, mock proxy and in-tab clipboard.
Only the unchanged bundled offline tutorial is allowed to run.
"""

import argparse
from contextlib import ExitStack
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from history_browser import EDGE, ROOT, browser, create_server, disposable_profile
from network_recovery_browser import fill


NAV = '.rail-navigation [title="快速上手 & 案例"]'
SEARCH = '.guide-search input'
LESSON = '.guide-detail:not([hidden])'
DEMO = '.guide-demo:not([hidden])'
START = DEMO + ' .practice-step .primary-button'
FIRST = '.guide-actions button:first-child'
SECOND = '.guide-actions button:nth-child(2)'


def choose(tab, topic):
    tab.click(f'[data-topic="{topic}"]')
    tab.until(f"document.querySelector('[data-topic={topic}][aria-current]')")


def guide(tab):
    tab.click(NAV)
    tab.until("document.querySelector('.guide-list [aria-current]') && location.hash === '#guide'")


def fits(tab):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    overflow = tab.js("""[...document.querySelectorAll(
        '.guide-page, .guide-layout, .guide-index, .guide-detail, .guide-search, .guide-instructions, .guide-actions, .practice-step'
    )].filter(e => e.clientWidth && (e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().right > innerWidth + 1))
    .map(e => [e.className, e.clientWidth, e.scrollWidth])""")
    assert not overflow, overflow


def discover(tab):
    tab.until("document.querySelector('.guide-actions button:enabled')")
    assert tab.js("document.querySelectorAll('[data-topic]').length >= 15")
    tab.js("""Object.defineProperty(navigator, 'clipboard', {configurable:true, value:{
        writeText:async text=>{if (window.clipboardDenied) throw Error('blocked'); window.copied=text}
    }})""")
    tab.size(1310, 800)
    for query, topic in [("VPN", "safety"), ("换模型", "override"), ("回收站", "memory")]:
        fill(tab, SEARCH, query)
        tab.until(f"document.querySelector('[data-topic={topic}]')")
    fill(tab, SEARCH, "not-a-guide-keyword")
    tab.until("document.querySelector('.guide-empty')")
    tab.click(".guide-empty button")
    tab.until("document.querySelector('.guide-actions button:enabled')")
    choose(tab, 'switch')
    tab.click('.guide-copy')
    tab.until("window.copied?.includes('在 Antigravity') && window.copied.includes('暂时不要修改文件')")
    tab.click('.guide-variants button:last-child')
    tab.click('.guide-copy')
    tab.until("window.copied?.includes('在 Codex')")
    tab.js("window.clipboardDenied = true")
    tab.click('.guide-copy')
    tab.until("document.querySelector('.guide-copy')?.textContent.includes('手动复制')")
    tab.click('.guide-instructions > .guide-next')
    tab.until("document.querySelector('[data-topic=connect][aria-current]')")
    tab.choose('.theme-toggle select', 'dark')
    tab.size(390, 820)
    for topic in tab.js("Array.from(document.querySelectorAll('.guide-select option'), e => e.value)"):
        tab.choose('.guide-select', topic)
        tab.until("document.querySelector('#guide-title')?.innerText===document.querySelector('.guide-select option:checked').textContent")
        fits(tab)
    for w, h in ((320, 710), (768, 700), (926, 675), (1160, 500), (1380, 810)):
        tab.size(w, h)
        fits(tab)
    tab.choose('.theme-toggle select', 'light')


def destinations(tab, server):
    # These are navigation checks. No buttons in the target forms are submitted.
    for topic, button, target in [
        ('connect', FIRST, '.setup-runtime'), ('switch', FIRST, '.history-page'),
        ('memory', FIRST, '.mc-page'), ('project', FIRST, '.pc-page'),
        ('tasks', FIRST, '.task-center'), ('models', FIRST, '.library-page'),
        ('models', SECOND, '.registry-page'), ('usage', FIRST, '.monitor-page'),
        ('create', FIRST, '.intent-dialog'), ('literature', FIRST, '#tool-settings'),
    ]:
        choose(tab, topic)
        tab.click(button)
        tab.until(f"document.querySelector('{target}')")
        if target == '.intent-dialog':
            tab.click('.intent-dialog .dialog-actions .secondary-button')
        guide(tab)
        tab.until(f"document.querySelector('[data-topic={topic}][aria-current]')")
    choose(tab, 'safety')
    tab.click(FIRST)
    tab.until("document.querySelector('.recovery-dialog[open] [name=wait_s]')")
    tab.click('.recovery-dialog .dialog-actions .secondary-button')
    tab.until("!document.querySelector('dialog[open]') && location.hash==='#guide'")
    for topic, template in [('parallel', 'parallel_synth'), ('plugins', 'blank')]:
        choose(tab, topic)
        tab.click(FIRST)
        tab.until(f"document.querySelector('.dialog select')?.value==='{template}'")
        tab.click('.dialog-actions .secondary-button')
    for topic, button, flow in [
        ('library', FIRST, 'engineering_build_flow'), ('research', FIRST, 'research_project_flow'),
        ('literature', SECOND, 'zotero_obsidian_live'),
    ]:
        choose(tab, topic)
        tab.until(f'document.querySelector("{button}")?.disabled === false')
        name = server.store.get_template(flow)['name']
        assert name in tab.js(f'document.querySelector("{button}").textContent')
        tab.click(button)
        tab.until(f"document.querySelector('#run-flow input[aria-label=流程名称]')?.value==='{name}'")
        tab.click('.flow-library-page [title=返回案例]')
        tab.until(f"document.querySelector('[data-topic={topic}][aria-current]')")
    assert not server.store.list_v3_sessions()


def practice(tab, server):
    choose(tab, 'demo')
    tab.until("document.querySelector('.guide-actions button:enabled')")
    tab.click(FIRST)
    tab.until("document.querySelector('.practice-step input')?.value==='城市绿地与夏季气温'")
    assert not server.store.list_v3_sessions()
    tab.click(START)
    tab.until("document.querySelector('.practice-preview')?.innerText.includes('Synthetic PDF')")
    assert len(server.store.list_v3_sessions()) == 1
    tab.click('.practice-footer button:first-child')
    tab.click(FIRST)
    tab.until("document.querySelector('.guide-demo:not([hidden]) .practice-preview')")
    assert len(server.store.list_v3_sessions()) == 1
    tab.click(START)
    tab.until("document.querySelector('.practice-preview')?.innerText.includes('Synthetic excerpt.')")
    tab.size(390, 820)
    tab.click('.practice-step summary')
    fits(tab)
    tab.click(START)
    tab.until("document.querySelector('.practice-step .guide-result')")
    fits(tab)
    tab.size(1300, 800)
    records = server.store.list_v3_sessions()
    assert len(records) == 1 and records[0]['status'] == 'completed'
    assert records[0]['output']['offline_demo'] is True and records[0]['output']['applied'] is False
    tab.click('.practice-footer button:last-child')
    tab.until("document.querySelector('#session-detail')?.textContent.includes('applied')")
    tab.click('.flow-library-page [title=返回案例]')
    tab.until("document.querySelector('.guide-actions button:enabled')")
    tab.click(FIRST)
    tab.click(START)
    tab.until("document.querySelector('.practice-preview')")
    tab.click('.practice-step .guide-actions .secondary-button')
    tab.until("document.querySelector('#practice-step')?.innerText==='已拒绝'")
    assert sorted(row['status'] for row in server.store.list_v3_sessions()) == ['completed', 'rejected']
    tab.click('.practice-step > button')
    tab.until("document.querySelector('.practice-step input')")
    # Change just the reviewer card after entering the exercise. The running
    # practice must still use the bundled original, not the edited template.
    key = 'zotero_v3_gated'
    workflow = server.store.get_template(key)['workflow']
    review = next(n for n in workflow['nodes'] if n['id'] == 'evidence_review')
    review['config']['card_id'] = 'sol'
    server.store.update_template(key, {'workflow': workflow})
    before = server.store.list_templates(include_v3=True)
    tab.click(START)
    tab.until("document.querySelector('.practice-preview')?.innerText.includes('Synthetic PDF')")
    tab.click('.practice-step .guide-actions .secondary-button')
    tab.until("document.querySelector('#practice-step')?.innerText==='已拒绝'")
    assert len(server.store.list_v3_sessions()) == 3
    assert server.store.list_templates(include_v3=True) == before
    tab.click('.guide-page .page-header button:last-child')
    tab.until("document.querySelector('.flow-library-page')")
    name = server.store.get_template(key)['name']
    tab.until(f"Array.from(document.querySelectorAll('.flow-tile-main strong')).some(el=>el.title==={name!r})")
    tab.js(f"Array.from(document.querySelectorAll('.flow-tile-main strong')).find(el=>el.title==={name!r}).click()")
    tab.until("document.querySelector('#run-flow [role=alert]')?.textContent.includes('真实模型')")
    tab.click('#run-flow [role=alert] a')
    tab.until("document.querySelector('.guide-info')?.innerText.includes('内置原版')")
    assert not tab.js("document.querySelector('.guide-actions button').disabled")
    tab.click('.guide-page .page-header button:last-child')
    tab.until("document.querySelector('.flow-library-page')")
    server.store.delete_template(key)
    guide(tab)
    tab.until("document.querySelector('.guide-info')?.innerText.includes('不会新增模板')")
    tab.click(FIRST)
    tab.click(START)
    tab.until("document.querySelector('.practice-preview')?.innerText.includes('Synthetic PDF')")
    tab.click('.practice-step .guide-actions .secondary-button')
    tab.until("document.querySelector('#practice-step')?.innerText==='已拒绝'")
    assert server.store.get_template(key) is None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', default=EDGE)
    parser.add_argument('--timeout', type=float, default=60, help='Seconds per browser operation or condition')
    args = parser.parse_args()
    if not (ROOT / 'frontend/dist/index.html').is_file():
        parser.error('Build frontend/dist before running this test.')
    with disposable_profile(args.timeout) as folder, ExitStack() as stack:
        stack.enter_context(patch("workbench.workspace_guard._home", return_value=folder))
        stack.enter_context(patch("workbench.proxy_route.snapshot", return_value=SimpleNamespace(automatic=False)))
        server = stack.enter_context(create_server(folder / 'workbench.sqlite3', port=0, registry_path=folder / 'registry.json'))
        server.store.update_template("engineering_build_flow", {"name": "我的工程练习"})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with browser(folder, f'http://127.0.0.1:{server.server_port}/#guide', args) as tab:
                discover(tab)
                destinations(tab, server)
                practice(tab, server)
        finally:
            server.shutdown()
            thread.join()
    print("Guide passed: search, mobile, navigation, copy, demo, approve, reject, saved session, edited and missing templates.")


if __name__ == '__main__':
    main()
