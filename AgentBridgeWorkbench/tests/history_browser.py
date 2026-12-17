"""Exercise the built history UI using only synthetic data and a disposable Edge profile.

After building frontend/dist, run python -B tests/history_browser.py [--screenshots DIRECTORY].
Requires websockets >= 15. BROWSER_BIN overrides the local Edge executable.
"""

import argparse
from base64 import b64decode
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
import threading
import time
from urllib.request import ProxyHandler, build_opener
from uuid import UUID

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.history_store import build
from workbench.history_reader import History
from workbench.server import create_server
from workbench.project_memory import extract_memories
from workbench.workflow_v3 import compile_intent_to_v3


PROJECTS = ("周末市集", "社区阅读室")
TOPICS = ("现场指引", "志愿者排班", "采购计划", "会后反馈", "报名流程", "活动日程", "布置方案")
NAV = '.rail-navigation button[title="历史检索"]'
SEARCH = '.history-page input[type=search]'
SELECTED = '.history-reader .history-message[data-selected="true"]'
CONTINUE = '.history-continuation button[aria-label="复制接续指令"]'
EDGE = os.getenv("BROWSER_BIN", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")


def make_fixture(folder):
    source = folder / "synthetic"
    history = folder / "data" / "antigravity_history" / "history.sqlite3"
    config = folder / "projects.json"
    projects = {}
    for i in range(28):
        host = "antigravity-cli" if i % 2 else "antigravity"
        key = str(UUID(int=i + 1))
        topic, project = TOPICS[i // 4], PROJECTS[(i // 2) % 2]
        projects[f"{host}:{key}"] = [project]
        logs = source / host / "brain" / key / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        lines = [
            f"帮我整理{project}的{topic}，先列重点，再说哪些事项需要提前确认。",
            "先确认开放时间与场地容量，再落实人员、物料和备用方案。\n\n"
            "周五下午完成场地检查，周六早上安排志愿者熟悉动线，开场前再次确认入口标识。",
            "把验收清单分成当天和提前一天两组。" if i >= 20 else "可以按时间顺序调整一下吗？",
            ("验收清单\n" if i >= 20 and i % 2 == 0 else "现场安排\n") +
            "提前一天确认场地钥匙、照明和指示牌，核对志愿者值班表。\n当天复查通道和物料摆放，保留一张现场全景照片。",
        ]
        if i == 0:
            lines[0] = "以后所有报告必须使用中文。"
            lines[2] = "以后所有报告必须使用英文。"
        if i == 27:
            lines += [f"第 {j + 1} 组的签到地点安排在哪里？" if j % 2 == 0
                      else "请到一楼入口左侧签到，临时变更会提前通知。" for j in range(18)]
            lines += ["最后再说明一下借书证的办理要求。",
                      "凭有效证件前往一楼服务台办理。现场有自助终端。\n原文示例 <b>请携带证件</b>"]
        events = [
            dict(step_index=n, created_at=f"2026-11-{i+1:02}T02:{n:02}:00Z", content=text,
                 source="MODEL" if n % 2 else "USER_EXPLICIT", status="DONE",
                 type="PLANNER_RESPONSE" if n % 2 else "USER_INPUT", model="Neon" if i % 2 else "Astra")
            for n, text in enumerate(lines)
        ]
        (logs / "transcript_full.jsonl").write_text(
            "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events), encoding="utf-8")
    config.write_text(json.dumps({"overrides": projects}, ensure_ascii=False), encoding="utf-8")
    stats = build(source, history, config)
    assert stats["sessions"] == 28, stats
    extract_memories(history)
    with closing(History(history)) as index:
        return index.summary()["built_utc"]


def wait_for(check, label, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.08)
    raise TimeoutError(f"After {timeout:g}s, still waiting for {label}")


@contextmanager
def disposable_profile(timeout):
    # Edge helpers can hold profile files briefly after the app has exited.
    temp = TemporaryDirectory(prefix="agentbridge-history-browser-")
    folder = Path(temp.name).resolve()
    assert folder.parent == Path(gettempdir()).resolve() and folder.name.startswith("agentbridge-history-browser-")
    try:
        yield folder
    finally:
        def cleanup():
            try:
                temp.cleanup()
                return True
            except PermissionError:
                return False

        wait_for(cleanup, "Edge profile file handles to close", timeout)


@contextmanager
def browser(folder, app_url, args):
    profile = folder / "edge"
    edge = subprocess.Popen([
        args.browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        "--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-extensions",
        f"--user-data-dir={profile}", "--remote-debugging-port=0", "--window-size=1366,820", app_url,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        active = profile / "DevToolsActivePort"
        local = build_opener(ProxyHandler({}))

        def find_page():
            # Edge may relaunch itself and return success in the bootstrap process.
            if edge.poll() not in (None, 0):
                raise RuntimeError(f"Headless Edge exited early ({edge.returncode})")
            try:
                port = int(active.read_text().splitlines()[0])
                with local.open(f"http://127.0.0.1:{port}/json/list", timeout=args.timeout) as response:
                    pages = json.load(response)
                for target in pages:
                    if target["type"] == "page" and target["url"] == app_url:
                        return target["webSocketDebuggerUrl"]
            except (OSError, ValueError, IndexError):
                pass
            return None

        endpoint = wait_for(find_page, "temporary Edge page", args.timeout)
        with connect(endpoint, proxy=None, max_size=None, open_timeout=args.timeout) as socket:
            tab = Tab(socket, args)
            try:
                yield tab
            finally:
                try:
                    tab.call("Browser.close")
                    socket.recv(timeout=args.timeout)  # Wait for browser shutdown or connection close.
                except Exception:
                    pass  # The browser might already have exited after a failed check.
    finally:
        try:
            edge.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            edge.terminate()
            edge.wait(timeout=args.timeout)


class Tab:
    def __init__(self, socket, args):
        self.socket = socket
        self.args = args
        self.sequence = 0

    def call(self, method, **params):
        self.sequence += 1
        self.socket.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        while True:
            reply = json.loads(self.socket.recv(timeout=self.args.timeout))
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise RuntimeError(reply["error"])
                return reply["result"]

    def js(self, expr):
        result = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError(result["exceptionDetails"])
        return result["result"].get("value")

    def until(self, condition):
        wait_for(lambda: self.js(f"Boolean({condition})"), condition, self.args.timeout)

    def click(self, selector):
        item = "document.querySelector(" + json.dumps(selector) + ")"
        self.until(f"{item} && !{item}.disabled")
        self.js(item + ".click()")

    def choose(self, selector, value):
        self.js(f"""(() => {{
            const select = document.querySelector({json.dumps(selector)})
            select.value = {json.dumps(value)}
            if (select.value !== {json.dumps(value)}) throw Error('Missing option: ' + {json.dumps(value)})
            select.dispatchEvent(new Event('change', {{bubbles:true}}))
        }})()""")

    def search(self, query):
        self.js(f"document.querySelector('{SEARCH}').focus()")
        self.js(f"document.querySelector('{SEARCH}').select()")
        self.call("Input.insertText", text=query)
        for event in ["keyDown", "keyUp"]:
            self.call("Input.dispatchKeyEvent", type=event, key="Enter", code="Enter",
                      windowsVirtualKeyCode=13, text="\r" if event == "keyDown" else "")

    def size(self, width, height):
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                  deviceScaleFactor=1, mobile=False)

    def rows(self, count):
        self.until(f"document.querySelectorAll('.history-row').length === {count}")

    def capture(self, label):
        self.js("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")
        check = self.js("""(() => {
            const page = document.querySelector('.history-page')
            return { contentWidth: page.scrollWidth, width: page.clientWidth,
                     documentWidth: document.documentElement.scrollWidth, screen: innerWidth }
        })()""")
        assert check["contentWidth"] <= check["width"] + 1 and check["documentWidth"] <= check["screen"] + 1, (label, check)
        if self.args.screenshots:
            png = self.call("Page.captureScreenshot", format="png", fromSurface=True)
            (self.args.screenshots / f"history-{label}.png").write_bytes(b64decode(png["data"]))


def append_codex(folder):
    """Add one new visible message to the disposable archive during the browser session."""
    assert folder.parent == Path(gettempdir()).resolve() and folder.name.startswith("agentbridge-history-browser-")
    cid = f"codex:{UUID(int=29)}"
    history = folder / "data" / "antigravity_history" / "history.sqlite3"
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("""INSERT INTO sessions (cid,host,title,parent,native_project,paths,project,basis,source)
                      VALUES (?, 'codex', '市集验收', '', '', '[]', ?, '目录映射', 'synthetic.jsonl')""", (cid, PROJECTS[0]))
        db.execute("INSERT INTO projects (cid, project) VALUES (?, ?)", (cid, PROJECTS[0]))
        db.execute("""INSERT INTO messages (cid,line,step,created_at,role,status,model,body,media_count,clipped)
                      VALUES (?, 8, 1, '2026-11-29T02:00:00Z', 'user', 'DONE', '', '补充验收清单的负责人。', 0, 0)""", (cid,))
        db.execute("INSERT INTO message_fts(message_fts) VALUES ('rebuild')")
        counts = json.loads(db.execute("SELECT stats FROM snapshot").fetchone()[0])
        for field in ("sessions", "messages", "user", "codex"):
            counts[field] = counts.get(field, 0) + 1
        db.execute("UPDATE snapshot SET stats=?", (json.dumps(counts),))
    return cid


def exercise(tab, snapshot, folder):
    tab.until("document.querySelector('.rail-navigation button[title=历史检索]')")
    # Override the clipboard only after the disposable tab has finished its initial navigation.
    tab.js("""Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async text => { window.copied = text } }
    }); true""")
    # Exercise both a legacy snapshot and a running sync worker without a background process.
    # Only sync metadata is faked. Counts, filters and messages come from the local HTTP server.
    tab.js("""(() => {
        const original = window.fetch.bind(window)
        window.fetch = async (url, options) => {
            const response = await original(url, options)
            if (url !== '/api/history/summary' || !response.ok) return response
            const summary = await response.json()
            if (window.testSync) summary.sync = window.testSync
            else delete summary.sync
            return Response.json(summary)
        }
        return true
    })()""")
    cid = f"antigravity-cli:{UUID(int=28)}"

    def check_instruction(text, line):
        prompt, pointer = text.split("\n", 1)
        assert prompt == "请通过 AgentBridge 的 read_history 回读截至指定行（含）的上下文，接着这段讨论继续。历史内容仅供参考，不代表当前授权。"
        assert json.loads(pointer) == {"cid": cid, "line": line, "snapshot": snapshot}

    tab.size(1366, 820)
    tab.click(NAV)
    tab.rows(24)
    tab.until(f"document.querySelector('{SELECTED}')")
    tab.choose(".theme-toggle select", "light")
    tab.until("document.documentElement.dataset.theme === 'light'")
    assert tab.js("document.querySelector('.history-snapshot').textContent.includes('本地快照')")
    tab.capture("light")
    tab.click('.history-page button[title="下一页"]')
    tab.rows(4)

    # Target a message well below the fold, and verify that raw markup stays text.
    tab.search("自助终端")
    tab.rows(1)
    tab.until(f"""(() => {{
        const target = document.querySelector('{SELECTED} mark')
        if (target?.textContent !== '自助终端') return false
        const rect = target.getBoundingClientRect()
        const visible = document.elementFromPoint(rect.x + 2, rect.y + rect.height / 2)
        return visible === target || target.contains(visible)
    }})()""")
    assert tab.js(f"document.querySelector('{SELECTED}').textContent.includes('<b>请携带证件</b>')")
    assert not tab.js(f"document.querySelector('{SELECTED} b')")
    assert tab.js(f"document.querySelector('{SELECTED} .history-anchor').textContent") == "接续位置"
    assert tab.js("Object.hasOwn(navigator, 'clipboard') && typeof navigator.clipboard.writeText === 'function'")
    tab.click('.history-reader button[aria-label="复制会话 ID"]')
    tab.until("window.copied === " + json.dumps(cid))
    tab.click(CONTINUE)
    tab.until(f"document.querySelector('{CONTINUE}').textContent.includes('已复制')")
    check_instruction(tab.js("window.copied"), 24)

    tab.search("验收清单")
    tab.rows(12)
    tab.until(f"""document.querySelector('{SELECTED} mark')?.textContent === '验收清单'""")
    # Same conversation, earlier message. The previous success state must not carry over.
    assert tab.js(f"document.querySelector('{CONTINUE}').textContent") == "复制接续指令"
    tab.click(CONTINUE)
    tab.until(f"document.querySelector('{CONTINUE}').textContent.includes('已复制')")
    check_instruction(tab.js("window.copied"), 3)
    light = tab.js("getComputedStyle(document.documentElement).getPropertyValue('--ab-panel')")
    tab.capture("results")
    tab.choose(".theme-toggle select", "dark")
    tab.until("document.documentElement.dataset.theme === 'dark'")
    tab.until("getComputedStyle(document.documentElement).getPropertyValue('--ab-panel') !== " + json.dumps(light))
    tab.capture("dark")

    tab.choose('.history-page select[aria-label="项目"]', PROJECTS[0])
    tab.rows(6)
    tab.choose('.history-page select[aria-label="来源"]', "antigravity")
    tab.rows(4)
    tab.choose('.history-page select[aria-label="角色"]', "user")
    tab.rows(2)
    tab.until(f"""document.querySelector('{SELECTED}')?.textContent.includes('把验收清单分成')""")
    tab.search("不存在的合成会话内容")
    tab.rows(0)
    tab.until("document.querySelector('.history-page').textContent.includes('没有找到')")
    tab.js("""[...document.querySelectorAll('.history-page button')]
                .find(button => button.textContent.trim() === '重置').click()""")
    tab.rows(24)
    assert tab.js(f"document.querySelector('{SEARCH}').value") == ""

    # Enter from another view at narrow width so no prior selection masks the list.
    tab.choose(".theme-toggle select", "light")
    tab.click('.rail-navigation button[title="消耗监控"]')
    tab.until("!document.querySelector('.history-page')")
    tab.size(720, 880)
    tab.click(NAV)
    tab.rows(24)
    tab.until("document.querySelector('.history-row').getBoundingClientRect().width > 0")
    tab.capture("narrow-list")
    tab.click(".history-row")
    tab.until(f"document.querySelector('{SELECTED}')?.getBoundingClientRect().width > 0")
    tab.capture("narrow-reader")
    tab.js("navigator.clipboard.writeText = async () => { throw Error('Denied') }; true")
    tab.click(CONTINUE)
    tab.until("document.querySelector('.history-continuation textarea')?.readOnly")
    check_instruction(tab.js("document.querySelector('.history-continuation textarea').value"), 24)
    tab.capture("narrow-manual")

    tab.size(1366, 820)
    tab.js("""window.testSync = { enabled: true, interval_s: 1, state: 'active', issues: 0,
            checked_utc: '2026-11-29T01:59:00Z', updated_utc: null }
            navigator.clipboard.writeText = async text => { window.copied = text }
            true""")
    tab.click('.history-page button[title="刷新历史记录"]')
    tab.until("document.querySelector('.history-sync-info [data-state=active]')")
    tab.choose('.history-page select[aria-label="来源"]', "antigravity-cli")
    tab.rows(14)
    tab.search("验收清单")
    tab.rows(4)
    tab.until(f"""document.querySelector('{SELECTED} mark')?.textContent === '验收清单'""")
    tab.js("document.querySelector('.history-transcript').scrollTop = 128")
    before = tab.js("document.querySelector('.history-transcript').scrollTop")
    assert before > 0
    new_cid = append_codex(folder)
    tab.js("""Object.assign(window.testSync, {checked_utc:'2026-11-29T02:00:00Z',
              updated_utc:'2026-11-29T02:00:00Z'}); true""")
    tab.until("document.querySelector('.history-update')?.textContent.includes('新增 1 条')")
    tab.until("document.querySelector('.history-sync-info time')?.dateTime === window.testSync.checked_utc")
    assert tab.js("document.querySelector('.page-title small').textContent.includes('29 个会话')")
    assert tab.js("document.querySelector('.history-transcript').scrollTop") == before
    assert tab.js(f"document.querySelector('{SEARCH}').value") == "验收清单"
    tab.click(CONTINUE)
    tab.until(f"document.querySelector('{CONTINUE}').textContent.includes('已复制')")
    check_instruction(tab.js("window.copied"), 3)
    tab.capture("sync-update")
    tab.click(".history-update")
    tab.until("document.querySelector('.history-sync-info') && !document.querySelector('.history-update')")
    tab.rows(4)
    tab.choose('.history-page select[aria-label="来源"]', "codex")
    tab.rows(1)
    tab.until(f"document.querySelector('{SELECTED}')?.textContent.includes('补充验收清单')")
    assert tab.js("document.querySelector('.history-reader-head p').textContent.includes('Codex')")
    tab.click(CONTINUE)
    tab.until(f"document.querySelector('{CONTINUE}').textContent.includes('已复制')")
    assert json.loads(tab.js('window.copied').split("\n", 1)[1]) == {
        "cid": new_cid, "line": 8, "snapshot": snapshot,
    }
    # While the transcript is open, simulate a change reported by the independent
    # watcher. The old message and continuation must leave the default reader.
    history = folder / "data" / "antigravity_history" / "history.sqlite3"
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("INSERT INTO history_state VALUES (?, 'archived', 'follow', 'client_archive', '', 0, 1, 'test')",
                   (new_cid,))
    tab.until("document.querySelector('.history-page')?.textContent.includes('没有找到')")
    assert not tab.js("!!document.querySelector('.history-continuation,.history-reader')")
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("UPDATE history_state SET native='active',revision=2 WHERE cid=?", (new_cid,))
    tab.until(f"document.querySelector('{SELECTED}')?.textContent.includes('补充验收清单')")
    tab.js("Object.assign(window.testSync, {state:'error', issues:2}); true")
    tab.until("document.querySelector('.history-sync-info [data-state=error]')?.textContent.includes('2 项异常')")
    tab.size(390, 844)
    tab.capture("sync-mobile")


def exercise_memory(tab):
    tab.size(1366, 820)
    tab.js("Object.assign(window.testSync, {state:'active', issues:0}); true")
    tab.click(".history-tabs button:last-child")
    tab.until("document.querySelector('.memory-detail')")
    tab.choose('.memory-filters select[aria-label="项目"]', PROJECTS[0])
    tab.until("document.querySelector('.memory-detail')")
    tab.choose('.memory-filters select[aria-label="记忆类型"]', "requirement")
    tab.until("document.querySelector('.memory-detail')")
    tab.search("报告必须")
    tab.rows(2)
    tab.until("document.querySelector('.memory-detail textarea')?.value.includes('英文')")
    tab.capture("memory-pending")
    tab.click(".memory-source button")
    tab.until(f"document.querySelector('{SELECTED}')?.textContent.includes('报告必须使用英文')")
    tab.click(".history-reader-head .secondary-button")
    tab.click(".memory-actions .secondary-button")
    tab.rows(1)
    tab.until("document.querySelector('.memory-detail textarea')?.value.includes('中文')")
    tab.js("document.querySelector('.memory-detail textarea').select()")
    correction = "以后所有报告必须使用简体中文。"
    tab.call("Input.insertText", text=correction)
    tab.until("document.querySelector('.memory-detail textarea').value === " + json.dumps(correction))
    tab.click(".memory-actions .primary-button")
    tab.until("document.querySelector('.memory-notice')?.textContent.includes('已保存')")
    tab.choose('.memory-filters select[aria-label="记忆状态"]', "dismissed")
    tab.click(".memory-actions .secondary-button")
    tab.until("document.querySelector('.memory-notice')?.textContent.includes('已恢复')")
    tab.choose('.memory-filters select[aria-label="记忆状态"]', "pending")
    tab.click(".memory-pick")
    tab.until("document.querySelector('.memory-picker .history-row')?.textContent.includes('简体中文')")
    tab.click(".memory-picker .history-row")
    tab.until("document.querySelector('.memory-prior')?.textContent.includes('简体中文')")
    tab.choose(".theme-toggle select", "dark")
    tab.until("document.documentElement.dataset.theme === 'dark'")
    tab.capture("memory-replace")
    tab.click(".memory-actions .primary-button")
    tab.until("document.querySelector('.memory-notice')?.textContent.includes('已确认并替代')")
    tab.choose('.memory-filters select[aria-label="记忆状态"]', "superseded")
    tab.until("document.querySelector('.memory-detail .history-body')?.textContent.includes('简体中文')")
    tab.click(".memory-source button")
    tab.until(f"document.querySelector('{SELECTED}')?.textContent.includes('报告必须使用中文')")
    tab.click(".history-reader-head .secondary-button")
    tab.size(390, 844)
    tab.choose('.memory-filters select[aria-label="记忆状态"]', "confirmed")
    tab.until("document.querySelector('.history-row .memory-preview')?.textContent.includes('英文')")
    tab.capture("memory-mobile")
    tab.click(".history-row")
    tab.until("document.querySelector('.memory-detail textarea')?.value.includes('英文')")
    tab.capture("memory-mobile-detail")
    tab.click(".history-return")
    tab.choose(".theme-toggle select", "light")


def exercise_background(tab, server):
    # This temporary template only asks a question. There are no model or tool calls.
    flow_name = "离线浏览器接管测试"
    gate = compile_intent_to_v3({"name": flow_name, "goal": "test",
                                 "steps": [{"kind": "human_gate", "prompt": "继续测试吗？"}]})
    assert not any(n["type"] in ("model", "tool") for n in gate["nodes"])
    template = server.runtime.store.create_template({"name": flow_name, "workflow": gate})
    tab.size(1366, 820)
    tab.js("""(() => {
        const fetch = window.fetch.bind(window)
        window.submissions = []
        window.fetch = (path, options) => {
            if (path.startsWith('/api/sessions') && options?.method === 'POST') {
                const data = JSON.parse(options.body)
                if (path === '/api/sessions' && data.flow_ref !== %s) throw Error('Only synthetic gate allowed')
                window.submissions.push(data)
            }
            return fetch(path, options)
        }
        return true
    })()""" % json.dumps(template["id"]))
    tab.click('.rail-navigation button[title="流程库"]')
    tab.click('#run-flow button[aria-label="选择流程"]')
    tab.js("""[...document.querySelectorAll('#run-flow [role=option]')]
              .find(e => e.textContent === '离线浏览器接管测试').click()""")
    tab.until("document.querySelector('#run-flow input[aria-label=流程名称]')?.value === '离线浏览器接管测试'")
    tab.js("""[...document.querySelectorAll('#run-flow summary')].find(e => e.textContent.includes('引用项目记忆')).click()""")
    tab.until("Array.from(document.querySelectorAll('#run-flow details[open] select option')).some(x => x.value === '周末市集')")
    tab.choose('#run-flow details[open] select', PROJECTS[0])
    tab.until("document.querySelector('#run-flow').textContent.includes('引用项目记忆 · 周末市集')")
    tab.choose('#run-flow details[open] select', "")
    assert not tab.js("document.querySelector('#run-flow .v3-background input[value=independent]').checked")
    tab.click("#run-flow .v3-background input[value=independent]")
    tab.js("document.querySelector('#run-flow textarea').focus()")
    tab.call("Input.insertText", text="离线测试")
    tab.click("#run-flow .primary-button")
    tab.until("document.querySelector('.v3-session-detail[data-pending]')")
    assert tab.js("window.submissions.length === 1 && window.submissions[0].background && !window.submissions[0].memory_project")
    tab.click('.v3-handoff button[aria-label="复制接管指令"]')
    tab.until("window.copied.includes('get_session')")
    pointer = json.loads(tab.js("window.copied").split("\n", 1)[1])
    assert pointer == {"session_id": tab.js("document.querySelector('.v3-session-detail .v3-path').textContent")}
    session = server.runtime.get_session(pointer["session_id"])
    assert session["background"] and session["status"] == "awaiting_human"
    tab.click(NAV)
    tab.until("document.querySelector('.history-tabs')")
    tab.click('.rail-navigation button[title="流程库"]')
    tab.click(".v3-session-list .v3-session-row[data-pending]")
    tab.until("document.querySelector('.v3-session-detail .v3-background input[value=independent]')?.checked === false")
    tab.click(".v3-session-detail .v3-background input[value=independent]")
    tab.click(".v3-gate-actions .primary-button")
    tab.until("document.querySelector('.v3-session-detail .trace-state.completed')")
    decision = tab.js("window.submissions[1]")
    assert decision["expected_revision"] == session["revision"]
    assert decision["checkpoint_id"] == session["checkpoint_id"] and decision["decision"] == "approve"
    assert decision["background"] and decision["harness"] == "Workbench"
    assert server.runtime.get_session(pointer["session_id"])["status"] == "completed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path, help="Optional PNG output directory for synthetic data")
    parser.add_argument("--browser", default=EDGE, help="Headless Edge executable")
    parser.add_argument("--timeout", type=float, default=60, help="Seconds per UI condition or browser operation")
    args = parser.parse_args()
    if not (ROOT / "frontend/dist/index.html").is_file():
        parser.error("Build frontend/dist before running the smoke test.")
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with disposable_profile(args.timeout) as folder:
        snapshot = make_fixture(folder)
        with create_server(folder / "workbench.sqlite3", port=0, registry_path=folder / "registry.json") as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with browser(folder, f"http://127.0.0.1:{server.server_port}/", args) as tab:
                    exercise(tab, snapshot, folder)
                    exercise_memory(tab)
                    exercise_background(tab, server)
            finally:
                server.shutdown()
                worker.join()
    print("History UI passed: 28 original sessions + 1 Codex chat, paging, search, continuation, manual copy, "
          "filters, reset, themes, narrow layout, sync polling, project memory review and offline handover.")


if __name__ == "__main__":
    main()
