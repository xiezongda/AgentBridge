"""Real UI and local API exercise using temporary history, folders and a human-only flow.

Build frontend/dist first, then run python -B tests/projects_browser.py [--screenshots DIR].
Requires websockets >= 15 and headless Edge. Never starts a CLI, model or background worker.
"""
import argparse
from base64 import b64decode
import json
from pathlib import Path
import threading
from unittest.mock import patch

from history_browser import EDGE, PROJECTS, browser, compile_intent_to_v3, create_server, disposable_profile, make_fixture
from workbench.projects import save_project


def button(tab, text, scope=""):
    selector = json.dumps(scope + " button")
    node = f"[...document.querySelectorAll({selector})].find(el => el.textContent.trim() === {json.dumps(text)} && !el.disabled)"
    tab.until(node)
    tab.js(node + ".click()")


def field(tab, label, value, *, select=False, scope=""):
    labels = json.dumps(scope + " label")
    node = (f"[...document.querySelectorAll({labels})].find(el => el.firstChild.textContent.trim()"
            f".startsWith({json.dumps(label)}))?.querySelector('input,textarea,select')")
    tab.until(node)
    if select:
        tab.js(f"(() => {{const e = {node}; e.value = {json.dumps(value)}; if (e.value !== {json.dumps(value)})"
               " throw Error('Missing option'); e.dispatchEvent(new Event('change',{bubbles:true}))})()")
    else:
        tab.js(node + ".select()")
        tab.call("Input.insertText", text=value)


def capture(tab, name):
    tab.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
    widths = tab.js("""(() => {
        const el = document.querySelector('.pc-viewport') || document.querySelector('.v3-page-body')
        return [el.scrollWidth - el.clientWidth, document.documentElement.scrollWidth - innerWidth]
    })()""")
    assert max(widths) <= 1, (name, widths)
    if tab.args.screenshots:
        png = tab.call("Page.captureScreenshot", format="png", fromSurface=True)
        (tab.args.screenshots / f"projects-{name}.png").write_bytes(b64decode(png["data"]))


def exercise(tab, server, folder, flow):
    root = folder / "first"
    root.mkdir()
    (root / "report.txt").write_text("offline", encoding="utf-8")
    tab.until("document.querySelector('.pc-welcome')")
    assert tab.js("document.querySelector('.pc-welcome').textContent.includes('无需登记项目')")
    tab.js("""(() => {
        window.confirm = text => text.includes('备份以上文件')
        window.submitted = []
        const fetch = window.fetch.bind(window)
        window.fetch = (url, options) => {
            if (url === '/api/sessions' && options.method === 'POST') {
                const body = JSON.parse(options.body)
                if (body.flow_ref !== %s || body.background) throw Error('Only offline gate allowed')
                submitted.push(body)
            }
            return fetch(url, options)
        }
    })()""" % json.dumps(flow))
    button(tab, "登记项目")
    field(tab, "项目名称", "市集排班")
    field(tab, "项目 ID", "market")
    field(tab, "项目根目录", str(root))
    field(tab, "绑定历史项目", PROJECTS[0], select=True)
    field(tab, "默认流程", flow, select=True)
    field(tab, "项目目标", "整理周末志愿者排班表")
    field(tab, "核对与备份", "report.txt")
    button(tab, "保存项目")
    tab.until("document.querySelector('.pc-hero h2')?.textContent === '市集排班'")
    tab.click('.pc-hero details summary')
    tab.until("document.querySelector('.pc-hero details[open]')?.innerText.includes('接续之前在 Antigravity 的工作')")
    capture(tab, "overview")
    tab.click('.pc-hero details summary')
    button(tab, "工作区", ".pc-tabs")
    button(tab, "备份所列文件")
    tab.until("document.querySelector('.pc-box [role=status]')?.textContent.includes('备份已保存')")
    assert next((folder / "lease" / "backups").glob("*/report.txt")).read_text() == "offline"
    button(tab, "项目记忆", ".pc-tabs")
    tab.until("document.querySelector('.pc-context progress')")
    button(tab, "添加记忆")
    field(tab, "记忆内容", "优先检查团队排班日期")
    tab.click(".pc-context .pc-box .pc-check input")
    button(tab, "保存记忆")
    tab.until("document.querySelector('.pc-note[data-selected=true]')?.textContent.includes('团队排班日期')")
    button(tab, "替换", ".pc-note")
    field(tab, "记忆内容", "优先检查团队排班日期和地点")
    button(tab, "确认替换")
    tab.until("document.querySelector('.pc-note[data-selected=true]')?.textContent.includes('日期和地点')")
    tab.click(".pc-context > .pc-row .pc-check input")
    button(tab, "预览上下文")
    tab.until("document.querySelector('.pc-note .pc-link') && document.querySelector('.pc-context').innerText.includes('回读原文')")
    tab.js("[...document.querySelectorAll('.pc-note .pc-link')].find(el => el.textContent.includes('回读原文')).click()")
    tab.until("document.querySelector('.pc-evidence pre')")
    capture(tab, "memory")
    tab.size(390, 840)
    capture(tab, "mobile")
    tab.size(1366, 820)
    button(tab, "接管项目")
    button(tab, "引用最近一次对话")
    button(tab, "预览接管内容")
    tab.until("document.querySelector('[aria-label=接管预览] pre')?.textContent.includes('团队排班日期')")
    assert not server.store.list_threads()
    button(tab, "Antigravity", ".pc-body")
    assert not tab.js("document.querySelector('[aria-label=接管预览]')")
    button(tab, "Codex", ".pc-body")
    button(tab, "预览接管内容")
    button(tab, "仅创建交接记录")
    tab.until("document.querySelector('[aria-label=接管指令]')?.value.includes('get_thread')")
    assert len(server.store.list_threads()) == 1
    other = folder / "second"
    other.mkdir()
    save_project(server.runtime, dict(id="reading", name="阅读室", workdir=str(other), flow_id=flow))
    button(tab, "在工作台接续")
    tab.until("document.querySelector('#run-flow .v3-thread-entries') || document.querySelector('#run-flow .v3-data')")
    field(tab, "用户输入", "不应带入其他项目", scope="#run-flow")
    tab.click("#run-flow .v3-background input[value=independent]")
    field(tab, "使用项目绑定", "reading", select=True, scope="#run-flow")
    assert tab.js("""(() => {
        const f = document.querySelector('#run-flow')
        return !f.querySelector('textarea').value && !f.querySelector('.v3-background input[value=independent]').checked
            && !f.querySelector('.v3-data') && !f.innerText.includes('团队排班日期')
            && f.querySelector('input[readonly]').value === %s
    })()""" % json.dumps(str(other)))
    field(tab, "用户输入", "离线检查", scope="#run-flow")
    button(tab, "运行前预览", "#run-flow")
    tab.until("document.querySelector('#run-flow .pc-inset code')")
    assert not server.store.list_v3_sessions()
    button(tab, "启动会话", "#run-flow")
    tab.until("document.querySelector('#session-detail[data-pending]')")
    [body] = tab.js("submitted")
    assert body["project_id"] == "reading" and body["workdir"] == str(other)
    assert all(key not in body for key in ("thread_id", "context_selection", "memory_project", "background"))
    button(tab, "运行前预览", "#session-detail")
    tab.until("document.querySelector('#session-detail .pc-inset code')")
    field(tab, "工程验收模式", "live", select=True, scope="#tool-settings")
    button(tab, "保存工具配置")
    tab.until("document.querySelector('#tool-settings .pass-text')")
    assert not tab.js("document.querySelector('#session-detail .pc-inset code')")
    settings = server.store.get_tool_settings()
    assert settings["verification_mode"] == "live" and settings["zotero_mode"] == "demo"
    tab.click('.rail-navigation button[title="历史检索"]')
    tab.until("document.querySelector('.history-row')")
    tab.choose('.history-page select[aria-label=项目]', PROJECTS[0])
    tab.until("document.querySelector('.history-reader-head p')?.textContent.includes('周末市集')")
    button(tab, "预览并接管")
    tab.until("document.querySelector('.pc-hero h2')?.textContent === '市集排班'")
    button(tab, "预览接管内容")
    tab.until("document.querySelector('[aria-label=接管预览] pre')?.textContent.includes('antigravity')")
    assert len(server.store.list_threads()) == 1
    tab.click('.rail-navigation button[title="历史检索"]')
    button(tab, "转为共享会话")
    button(tab, "确认转为共享会话")
    tab.until("document.querySelector('#run-flow .v3-thread-entries')")
    assert len(server.store.list_threads()) == 2
    tab.click('.rail-navigation button[title="项目中心"]')
    button(tab, "设置项目角色")
    tab.until("document.querySelector('#project-roles input')?.value === 'market'")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with disposable_profile(args.timeout) as folder, patch("workbench.workspace_guard._home", return_value=folder / "lease"), \
            patch("workbench.project_handoff.launch", side_effect=AssertionError("Unexpected CLI launch")):
        make_fixture(folder)
        with create_server(folder / "workbench.sqlite3", port=0, registry_path=folder / "registry.json") as server:
            workflow = compile_intent_to_v3({"name": "离线核对", "goal": "test",
                                             "steps": [{"kind": "human_gate", "prompt": "继续检查吗？"}]})
            assert not any(n["type"] in ("model", "tool") for n in workflow["nodes"])
            flow = server.store.create_template({"name": "离线核对", "workflow": workflow})["id"]
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with browser(folder, f"http://127.0.0.1:{server.server_port}/#projects", args) as tab:
                    try:
                        exercise(tab, server, folder, flow)
                    except Exception:
                        print(tab.js("document.body.innerText"))
                        raise
            finally:
                server.shutdown()
                worker.join()
    print("Project UI passed: profile, backup, context evidence, handoff, isolation, preview, tools and history.")


if __name__ == "__main__":
    main()
