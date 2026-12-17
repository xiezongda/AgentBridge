"""After building the frontend, run python -B tests/task_center_browser.py [--screenshots DIR].

Use disposable local data and synthetic requests for task control and session execution.
No proxy, model, tool or live workbench session is used.
"""

import argparse
from base64 import b64decode
import json
from pathlib import Path
import threading
from uuid import UUID

from history_browser import EDGE, ROOT, browser, compile_intent_to_v3, create_server, disposable_profile


NAV = '.rail-navigation button[title="后台任务中心"]'
DETAIL = ".task-detail"
GATE_BUTTON = "#session-detail .v3-gate-actions .primary-button"
START = "#run-flow .primary-button"


def fixture(tab, server):
    workflow = compile_intent_to_v3({"name": "离线任务测试", "goal": "test",
                                    "steps": [{"kind": "human_gate", "prompt": "确认继续吗？"}]})
    template = server.runtime.store.create_template({"name": "离线任务测试", "workflow": workflow})
    tab.until("document.querySelector('.rail-navigation button[title=后台任务中心]')")
    tab.js("""(() => {
      const common = {revision:3, flow_id:%s, model:'演示模型', harness:'Workbench', mode:'safe',
                      updated_at:'2026-12-12T02:03:04Z', background:false}
      const tasks = [
        {...common, session_id:'run-1', flow_name:'巡检任务', state:'running', status:'running', can_pause:true, can_stop:true},
        {...common, session_id:'run-2', flow_name:'检查摘要', state:'network_wait', status:'running', harness:'Codex',
          mode:'independent', background:true, can_stop:true},
        {...common, session_id:'gate', flow_name:'核对列表', status:'awaiting_human', checkpoint_id:'one-time',
          prompt_summary:'确认继续吗？', mode:'independent', background:true},
        {...common, session_id:'revise', flow_name:'修改任务', status:'revision_requested'},
        {...common, session_id:'ended', flow_name:'中断的任务', status:'interrupted', error_message:'发起页面已关闭',
          can_retry:true, failed_node:{node_id:'check'}}
      ]
      window.mock = {tasks, controls:[], confirmations:[], requests:[], pulses:[], disconnects:[], allow:false}
      Object.defineProperty(navigator, 'clipboard', {value:{writeText:async text => {mock.copied=text}}})
      window.confirm = text => { mock.confirmations.push(text); return mock.allow }
      const original = window.fetch.bind(window)
      window.fetch = async (url, options) => {
        if (url === '/api/tasks') return Response.json({tasks, heartbeat_timeout_s:45})
        if (!url.startsWith('/api/tasks/') && !url.startsWith('/api/sessions')) return original(url, options)
        if (options.method === 'GET') return Response.json(url === '/api/sessions' ? {sessions:tasks}
          : tasks.find(t => url === '/api/sessions/' + t.session_id))
        if (options.method !== 'POST' || options.headers['Content-Type'] !== 'application/json') throw Error('Invalid request')
        const body = JSON.parse(options.body)
        if (url === '/api/tasks/control') {
          mock.controls.push(body)
          if (mock.conflict) return Response.json({error:'版本已变化'}, {status:409})
          const targets = tasks.filter(t => body.action === 'stop_all' ? t.can_stop : t.session_id === body.session_id)
          for (const t of targets) {
            if (body.action === 'pause') Object.assign(t, {state:'paused', can_resume:true, can_pause:false})
            else if (body.action === 'resume') Object.assign(t, {state:'running', can_resume:false, can_pause:true})
            else Object.assign(t, {state:'stopping', can_stop:false, can_pause:false, can_resume:false})
          }
          return Response.json({count:targets.length})
        }
        if (url === '/api/tasks/heartbeat') {
          mock.pulses.push(body)
          return Response.json({ok:true})
        }
        if (url === '/api/tasks/disconnect') {
          mock.disconnects.push({body, keepalive:options.keepalive})
          return Response.json({ok:true})
        }
        if (!url.startsWith('/api/sessions')) throw Error('Unexpected control')
        mock.requests.push({url, body})
        return new Promise(resolve => {
          mock.finish = (ok=true) => resolve(ok ? Response.json({...common, session_id:'done', status:'completed'})
            : Response.json({error:'模拟中断'}, {status:409}))
        })
      }
    })()""" % json.dumps(template["id"]))


def capture(tab, name):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    assert tab.js("""[...document.querySelectorAll('.task-center, .task-body, .task-list, .task-detail, .task-filters, .page-header')]
        .every(e => e.scrollWidth <= e.clientWidth + 1 && e.getBoundingClientRect().right <= innerWidth + 1)""")
    if tab.args.screenshots:
        data = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"tasks-{name}.png").write_bytes(b64decode(data["data"]))


def control_test(tab):
    tab.click(NAV)
    tab.until("location.hash === '#tasks' && document.querySelector('.task-detail .trace-state.running')")
    assert tab.js("Array.from(document.querySelectorAll('.task-filters strong'), e => e.textContent)") == ["2", "2", "1"]
    assert tab.js("document.querySelector('.task-detail').textContent.includes('45 秒')")
    assert tab.js("document.querySelector('.independent-alert').innerText.includes('1 个独立后台任务')")
    tab.click('.independent-alert')
    tab.until("document.querySelector('.task-detail').textContent.includes('run-2')")
    assert not tab.js('mock.controls.length || mock.requests.length')
    tab.click('.task-row:first-child')
    tab.until("document.querySelector('.task-detail').textContent.includes('run-1')")
    tab.click('.task-links [aria-label="复制接管指令"]')
    tab.until("mock.copied?.includes('get_session')")
    assert json.loads(tab.js("mock.copied").split("\n", 1)[1]) == {"session_id": "run-1"}
    tab.click("[data-action=stop_all]")
    tab.click("[data-action=stop]")
    assert tab.js("mock.controls.length === 0 && mock.confirmations[0].includes('待审批') && mock.confirmations[1].includes('无法撤回')")
    tab.js("mock.allow = true; mock.conflict = true")
    tab.click("[data-action=pause]")
    tab.until("document.querySelector('.task-center [role=alert]')?.textContent.includes('版本已变化')")
    tab.js("mock.conflict = false")
    tab.click("[data-action=pause]")
    tab.until("document.querySelector('.task-detail .trace-state.paused')")
    assert tab.js("mock.controls.at(-1)") == {"action": "pause", "session_id": "run-1", "revision": 3}
    capture(tab, "desktop")
    tab.click("[data-action=resume]")
    tab.until("document.querySelector('.task-detail .trace-state.running')")
    tab.click("[data-action=stop]")
    tab.until("document.querySelector('.task-detail .trace-state.stopping')")
    tab.choose(".theme-toggle select", "dark")
    tab.size(390, 844)
    tab.click(".task-row:nth-child(2)")
    tab.until("document.querySelector('.task-detail .trace-state.network_wait')?.offsetWidth > 0")
    assert tab.js("document.querySelector('.task-detail').textContent.includes('独立后台')")
    assert not tab.js("Boolean(document.querySelector('[data-action=pause]'))")
    assert tab.js("document.querySelector('.task-detail .trace-state.network_wait').textContent") == "网络重连中"
    capture(tab, "mobile")
    tab.js("mock.tasks[1].state = 'model_wait'")
    tab.click('[aria-label="刷新任务"]')
    tab.until("document.querySelector('.task-detail .trace-state.model_wait')?.textContent === '等待模型响应'")
    assert tab.js("document.querySelector('.task-detail [role=status]').textContent.includes('没有重发请求')")
    assert tab.js("document.querySelector('.task-detail [data-action=stop]') && mock.requests.length === 0")
    capture(tab, "model-wait")
    tab.click("[data-action=stop_all]")
    tab.until("document.querySelector('[data-action=stop_all]').disabled && mock.controls.at(-1).action === 'stop_all'")
    assert tab.js("mock.controls.at(-1)") == {"action": "stop_all"}
    tab.click(".task-back")
    tab.click("[data-filter=human]")
    tab.until("document.querySelector('.task-row .trace-state.awaiting_human')")
    capture(tab, "mobile-list")
    tab.click(".task-row:nth-child(2)")
    tab.until("document.querySelector('.task-detail .trace-state.revision_requested')")
    assert tab.js("document.querySelector('.task-detail .task-links').textContent.includes('补充要求')")
    tab.size(1366, 820)
    tab.click("[data-filter=ended]")
    tab.until("document.querySelector('.task-detail .task-failure')?.textContent.includes('发起页面已关闭')")
    tab.click(".task-links .primary-button")
    tab.until("document.querySelector('#session-detail [aria-label=从中断节点重试]')")
    assert tab.js("document.querySelector('#session-detail .v3-path').textContent") == "ended"


def safe_request(tab, button, path, index):
    tab.click(button)
    tab.until(f"mock.requests.length === {index} && mock.pulses.at(-1)?.client_token === mock.requests.at(-1).body.client_token")
    req = tab.js("mock.requests.at(-1)")
    assert req["url"] == path and not req["body"].get("background")
    assert "expected_revision" not in req["body"]
    token = req["body"]["client_token"]
    assert UUID(token).version == 4 and tab.js("mock.pulses.at(-1)") == {"client_token": token}
    return token


def session_test(tab):
    first = safe_request(tab, "#session-detail .v3-gate .primary-button", "/api/sessions/ended/retry", 1)
    tab.js("mock.finish(false)")
    tab.until("document.querySelector('.v3-page [role=alert]')?.textContent === '模拟中断'")
    tab.click(NAV)
    tab.click("[data-filter=human]")
    tab.until("document.querySelector('.task-detail .trace-state.awaiting_human')")
    assert not tab.js("Boolean(document.querySelector('.task-detail [data-action]'))")
    tab.click(".task-links .primary-button")
    tab.until("document.querySelector('#session-detail .v3-gate-actions')")
    assert tab.js("document.querySelector('#session-detail .v3-path').textContent") == "gate"
    assert tab.js("document.querySelector('#session-mode input[value=safe]').checked")
    tab.click("#session-mode input[value=independent]")
    assert tab.js("document.querySelector('#run-mode input[value=safe]').checked")
    tab.click("#session-mode input[value=safe]")
    second = safe_request(tab, GATE_BUTTON, "/api/sessions/gate/resume", 2)
    tab.js("mock.finish()")
    tab.until("document.querySelector('#session-detail .v3-next-turn textarea:enabled')")
    tab.js("document.querySelector('.v3-next-turn textarea').focus()")
    tab.call("Input.insertText", text="模拟输入")
    tab.until("document.querySelector('.v3-next-turn textarea')?.value === '模拟输入'")
    third = safe_request(tab, ".v3-next-turn .primary-button", "/api/sessions/done/continue", 3)
    tab.js("mock.finish()")
    tab.until("document.querySelector('.v3-next-turn textarea')?.value === ''")
    assert not tab.js("document.querySelector('#run-flow .v3-background input[value=independent]').checked")
    tab.click("#run-flow .v3-background input[value=independent]")
    assert tab.js("document.querySelector('#session-mode input[value=safe]').checked")
    tab.until("document.querySelector('#run-flow .v3-background').textContent.includes('仍会运行')")
    tab.click(START)
    tab.until("mock.requests.length === 4")
    req = tab.js("mock.requests.at(-1).body")
    assert req["background"] and "client_token" not in req
    tab.js("mock.finish()")
    tab.until("!document.querySelector('#run-flow .primary-button').disabled")
    assert not tab.js("document.querySelector('#run-flow .v3-background input[value=independent]').checked")
    fourth = safe_request(tab, START, "/api/sessions", 5)
    assert len({first, second, third, fourth}) == 4
    tab.click(NAV)
    tab.until("document.querySelector('.task-detail')")
    tab.until("mock.pulses.filter(p => p.client_token === mock.requests.at(-1).body.client_token).length >= 2")
    tab.js("window.dispatchEvent(new Event('pagehide'))")
    assert tab.js("mock.disconnects") == [{"body": {"client_token": fourth}, "keepalive": True}]
    count = tab.js("mock.pulses.length")
    tab.js("new Promise(done => setTimeout(() => done(true), 5200))")
    assert tab.js("mock.pulses.length") == count
    tab.js("mock.finish(false)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60, help="Seconds per test condition or browser operation")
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
                    fixture(tab, server)
                    control_test(tab)
                    session_test(tab)
            finally:
                server.shutdown()
                thread.join()
    print("Task center passed: controls, handoff, approvals, interrupted retry, default safety, heartbeat and disconnect.")


if __name__ == "__main__":
    main()
