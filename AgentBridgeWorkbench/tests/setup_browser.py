"""Run python -B tests/setup_browser.py [--screenshots DIR] after building the frontend.

The mock setup endpoint and clipboard reside in a disposable Edge tab. No clients are
launched and no model, proxy, history or client configuration is changed.
"""

import argparse
from base64 import b64decode
from pathlib import Path
import threading

from history_browser import EDGE, ROOT, browser, create_server, disposable_profile
from network_recovery_browser import fill


NAV = '.rail-navigation [title="快速上手 & 案例"]'
OPEN = ".guide-page .page-header button:first-of-type"
NEXT = ".setup-actions .primary-button"
BACK = ".setup-actions .secondary-button"
SYNC = "[name=history_enabled]"
PROXY = "[name=proxy_enabled]"


MOCK = r"""(() => {
  const data = {
    first_run:true, python:'3.12', sqlite:'3.45',
    cli:{codex_cli:{available:true,command:'codex'}, agy_cli:{available:false,command:'agy'}},
    history:{available:true, configured:false, managed:false, enabled:false, memory_enabled:false,
      import_antigravity:false, import_codex:true, gemini_root:'', codex_root:'/sample/.codex',
      codex_since:'2026-12-12T03:04:05Z', interval_s:30},
    proxy:{supported:true,available:false,message:'未检测到 Clash Verge。',enabled:false,wait_s:120},
    mcp:{codex:'[mcp_servers.example]\ncommand = "python"',antigravity:'{"mcpServers":{"example":{"command":"python"}}}'},
    models:[{id:'sample',name:'示例卡片',provider:'codex_cli',model_id:'demo-v1'}]
  }
  const original = window.fetch.bind(window)
  const m = window.setupMock = {data, writes:[]}
  Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{m.copied=text}}})
  window.fetch = async (url,options) => {
    if(url !== '/api/setup') return original(url,options)
    if(m.down) return Response.json({error:'模拟组件不可用'},{status:503})
    if(options.method === 'POST'){
      if(options.headers['Content-Type'] !== 'application/json') throw Error('Missing JSON')
      const body = JSON.parse(options.body)
      m.writes.push(body)
      if(m.fail) return Response.json({error:'模拟保存失败'},{status:400})
      data.first_run = false
      if(body.history) Object.assign(data.history, body.history, {configured:true,managed:true})
      if(body.proxy) Object.assign(data.proxy, body.proxy)
      if(body.models) Object.assign(data.models[0], body.models[0])
    }
    return Response.json(data)
  }
})()"""


def capture(tab, name):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    assert tab.js("""[...document.querySelectorAll('.setup-page, .setup-content, .setup-steps, .setup-card, .setup-footer')]
      .every(e => e.scrollWidth <= e.clientWidth + 1 && e.getBoundingClientRect().right <= innerWidth + 1)""")
    if tab.args.screenshots:
        data = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"setup-{name}.png").write_bytes(b64decode(data["data"]))


def exercise(tab):
    # A fresh, disposable database must expose the wizard and persist an empty completion.
    tab.until("document.querySelector('.setup-runtime')")
    assert tab.js("fetch('/api/setup').then(r => r.json()).then(d => d.first_run && !d.history.enabled && !d.history.memory_enabled && !d.proxy.enabled)")
    tab.click(BACK)
    tab.until("!document.querySelector('.setup-page')")
    assert not tab.js("fetch('/api/setup').then(r => r.json()).then(d => d.first_run)")
    tab.call("Page.enable")
    tab.call("Page.addScriptToEvaluateOnNewDocument", source=MOCK)
    tab.call("Page.reload")
    tab.until("window.setupMock && document.querySelector('.setup-runtime')")
    assert tab.js("setupMock.writes.length") == 0
    capture(tab, "welcome")
    tab.click(BACK)
    tab.until("setupMock.writes.length === 1 && !document.querySelector('.setup-page')")
    assert tab.js("setupMock.writes[0]") == {}
    tab.click(NAV)
    tab.click(OPEN)
    tab.click(".setup-models summary")
    fill(tab, "[name=model_sample]", "demo-v2")
    tab.click(NEXT)
    tab.until("document.querySelector('[name=history_enabled]')")
    assert not tab.js("document.querySelector('[name=history_enabled]').checked || document.querySelector('[name=proxy_enabled]').checked")
    tab.click(SYNC)
    tab.until("document.querySelector('[name=codex_since]')?.value === '2026-12-12T03:04:05'")
    assert not tab.js("document.querySelector('[name=memory_enabled]').checked")
    tab.click("[name=import_codex]")
    tab.until("document.querySelector('.setup-footer [role=alert]')?.textContent.includes('至少选择')")
    tab.click(BACK)
    tab.click(NEXT)
    tab.click("[name=import_antigravity]")
    tab.until("document.querySelector('.setup-footer [role=alert]')?.textContent.includes('根目录')")
    fill(tab, "[name=gemini_root]", "/sample/.gemini")
    tab.click("[name=memory_enabled]")
    fill(tab, "[name=interval_s]", "0")
    tab.until("document.querySelector('.setup-footer [role=alert]')?.textContent.includes('同步间隔')")
    fill(tab, "[name=interval_s]", "60")
    tab.click(PROXY)
    tab.until("document.querySelector('.setup-card .setup-warning')?.textContent.includes('阻止')")
    fill(tab, "[name=wait_s]", "0")
    tab.js("document.querySelector('.setup-scroll').scrollTop = 0")
    capture(tab, "privacy")
    tab.click(NEXT)
    tab.click(".setup-copy")
    tab.until("setupMock.copied === setupMock.data.mcp.codex")
    tab.click(".setup-tabs button:nth-child(2)")
    tab.click(".setup-copy")
    tab.until("setupMock.copied === setupMock.data.mcp.antigravity")
    tab.choose(".theme-toggle select", "dark")
    tab.size(390, 844)
    capture(tab, "mobile-mcp")
    tab.js("setupMock.fail = true")
    tab.click(NEXT)
    tab.until("document.querySelector('.setup-footer [role=alert]')?.textContent === '模拟保存失败'")
    assert tab.js("setupMock.writes.at(-1)") == {
        "models": [{"id": "sample", "model_id": "demo-v2"}],
        "history": {"enabled": True, "memory_enabled": True, "interval_s": 60,
                    "import_codex": False, "import_antigravity": True, "gemini_root": "/sample/.gemini"},
        "proxy": {"enabled": True, "wait_s": 0},
    }
    tab.js("setupMock.fail = false")
    tab.click(NEXT)
    tab.click(OPEN)
    tab.click(NEXT)
    tab.until("document.querySelector('[name=history_enabled]')?.checked")
    capture(tab, "mobile-privacy")
    tab.click(SYNC)
    tab.click(NEXT)
    tab.click(NEXT)
    tab.until("document.querySelector('.guide-page')")
    assert tab.js("setupMock.writes.at(-1)") == {"history": {"enabled": False}}
    tab.js("setupMock.data.history.managed = false; setupMock.data.history.error = '同步配置异常'; setupMock.data.proxy.supported = false")
    tab.click(OPEN)
    tab.click(NEXT)
    tab.until("document.querySelector('.setup-content')?.textContent.includes('原配置管理')")
    assert not tab.js("Boolean(document.querySelector('.setup-content input'))")
    assert tab.js("document.querySelector('.setup-content [role=alert]')?.textContent === '同步配置异常'")
    tab.click(NEXT)
    tab.click(NEXT)
    tab.until("document.querySelector('.guide-page')")
    assert tab.js("setupMock.writes.at(-1)") == {}
    tab.js("setupMock.down = true")
    tab.click(OPEN)
    tab.until("document.querySelector('.setup-content [role=alert]')?.textContent.includes('模拟组件不可用')")
    tab.click(NAV)
    tab.until("document.querySelector('.guide-page')")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60, help="Seconds per browser operation or test condition")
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
                with browser(folder, f"http://127.0.0.1:{server.server_port}/", args) as tab:
                    exercise(tab)
            finally:
                server.shutdown()
                thread.join()
    print("Setup passed: first run, skip, reopen, source consent, model IDs, proxy, MCP, recovery and layouts.")


if __name__ == "__main__":
    main()
