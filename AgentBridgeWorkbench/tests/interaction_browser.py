"""Offline checks for interaction, motion preferences and committing a graph drag."""

import argparse
import threading
import time

from history_browser import EDGE, ROOT, browser, create_server, disposable_profile


def check_appearance(tab):
    tab.click(".brand button")
    tab.until("document.querySelector('.rail').dataset.compact === 'true'")
    tab.click(".theme-toggle button")
    tab.click(".accent-options [data-accent=jade]")
    tab.click(".appearance-sheet fieldset:last-of-type button:last-child")
    tab.until("document.documentElement.dataset.motion === 'off'")
    assert tab.js("localStorage.getItem('agentbridge.accent')") == "jade"
    transition = "getComputedStyle(document.querySelector('.rail-navigation'),'::before').transitionDuration"
    assert tab.js(transition) == "0s"
    tab.click(".appearance-sheet fieldset:last-of-type button:first-child")
    tab.click("[aria-label=关闭外观设置]")
    tab.click(".brand button")
    tab.until("document.documentElement.dataset.motion === 'slide'")
    tab.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
    tab.until(transition + " === '0s'")
    tab.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "no-preference"}])
    tab.until(transition + " !== '0s'")


def check_drafts(tab):
    tab.click(".new-chat")
    tab.click(".dialog .primary-button")
    tab.until("document.querySelector('.composer textarea')")
    tab.js("document.querySelector('.composer textarea').focus()")
    tab.call("Input.insertText", text="未发出的草稿")
    tab.click(".rail-navigation [title=模型库]")
    tab.click(".library-page [title=返回]")
    tab.until("document.querySelector('.composer textarea')?.value === '未发出的草稿'")
    tab.click(".new-chat")
    tab.click(".dialog .primary-button")
    tab.until("document.querySelectorAll('.room-list button').length === 2")
    assert tab.js("document.querySelector('.composer textarea').value") == ""
    tab.click(".room-list button:not(.active)")
    tab.until("document.querySelector('.composer textarea')?.value === '未发出的草稿'")


def check_canvas(tab):
    tab.size(390, 820)
    tab.click(".mobile-bar button")
    tab.click(".rail-drawer[open] [title=流程库]")
    tab.until("document.querySelector('.flow-tile') && !document.querySelector('.rail-drawer[open]')")
    assert tab.js("document.documentElement.scrollWidth <= innerWidth")
    tab.js("""{
        const original = window.fetch
        window.validations = []
        window.fetch = (url, options) => {
            if (url === '/api/v3/validate') window.validations.push(JSON.parse(options.body).workflow)
            return original(url, options)
        }
    }""")
    tab.size(1340, 820)
    tab.click("#run-flow .v3-actions button:first-child")
    tab.until("document.querySelector('.flow-node') && validations.length")
    tab.click("[aria-controls=editor-settings]")
    tab.until("!document.querySelector('#editor-settings').hidden")
    tab.click("[aria-controls=editor-monitor]")
    tab.until("document.querySelector('#editor-monitor .flow-monitor-card')")
    tab.click(".focus-graph")
    tab.until("document.querySelector('.focus-graph[aria-pressed=true]') && !document.querySelector('#editor-monitor .flow-monitor-card')")
    tab.click(".focus-graph")
    tab.size(390, 820)
    tab.click(".node-index [data-node-kind=model]")
    tab.until("document.querySelector('.flow-node.selected')")
    centered = """(() => {
        const node = document.querySelector('.flow-node.selected').getBoundingClientRect()
        const canvas = document.querySelector('.canvas').getBoundingClientRect()
        return Math.abs(node.x + node.width / 2 - canvas.x - canvas.width / 2) < 4
            && Math.abs(node.y + node.height / 2 - canvas.y - canvas.height / 2) < 4
    })()"""
    tab.until(centered)
    # Finish the animated fit before testing an independent viewport resize.
    tab.js("""new Promise(resolve => {
        const viewport = document.querySelector('.react-flow__viewport')
        let last, frames = 0
        function check() {
            const transform = viewport.style.transform
            frames = transform === last ? frames + 1 : 0
            last = transform
            if (frames >= 3) resolve(true)
            else requestAnimationFrame(check)
        }
        check()
    })""")
    for width in [1340, 390, 1340]:
        tab.size(width, 820)
        tab.until(centered)
    x, y, node_id = tab.js("""(() => {
        const node = document.querySelector('.flow-node.selected')
        const rect = node.getBoundingClientRect()
        return [rect.left + rect.width / 2, rect.top + rect.height / 2, node.dataset.flowNode]
    })()""")

    count = tab.js("validations.length")
    tab.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    tab.call("Input.dispatchMouseEvent", type="mousePressed", button="left", buttons=1, clickCount=1, x=x, y=y)
    for i in range(1, 9):
        tab.call("Input.dispatchMouseEvent", type="mouseMoved", button="left", buttons=1, x=x + i * 6, y=y + i * 5)
    tab.until("document.querySelector('.react-flow__node.dragging')")
    time.sleep(.4)  # Hold longer than the 250 ms validation debounce.
    assert tab.js("validations.length") == count
    # React Flow starts dragging only after crossing its pointer threshold, and
    # stores world coordinates. Compare the visible position before release.
    visual = tab.js("""(() => {
        const node = document.querySelector('.react-flow__node.dragging')
        const matrix = new DOMMatrix(getComputedStyle(node).transform)
        return {x: matrix.e, y: matrix.f}
    })()""")
    tab.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", buttons=0, clickCount=1, x=x + 48, y=y + 40)
    tab.until(f"validations.length > {count}")
    before, after = tab.js("validations.slice(-2)")
    positions = [next(n['position'] for n in flow['nodes'] if n['id'] == node_id) for flow in (before, after)]
    for axis in ("x", "y"):
        assert positions[1][axis] - positions[0][axis] > 20, positions
        assert abs(positions[1][axis] - visual[axis]) < 1, (positions, visual)
    tab.click(".react-flow__controls-fitview")
    tab.until("""Array.from(document.querySelectorAll('.flow-node')).every(node => {
        const rect = node.getBoundingClientRect()
        const canvas = document.querySelector('.canvas').getBoundingClientRect()
        return rect.left >= canvas.left && rect.right <= canvas.right
          && rect.top >= canvas.top && rect.bottom <= canvas.bottom
    })""")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", default=EDGE)
    parser.add_argument("--timeout", type=float, default=60, help="Seconds per browser operation")
    args = parser.parse_args()
    if not (ROOT / "frontend/dist/index.html").is_file():
        parser.error("Build frontend/dist before running the smoke test.")
    with disposable_profile(args.timeout) as folder:
        with create_server(folder / "workbench.sqlite3", port=0, registry_path=folder / "registry.json") as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with browser(folder, f"http://127.0.0.1:{server.server_port}/#guide", args) as tab:
                    tab.size(1340, 820)
                    tab.until("document.querySelector('.guide-actions button:enabled')")
                    check_appearance(tab)
                    check_drafts(tab)
                    check_canvas(tab)
            finally:
                server.shutdown()
                worker.join()
    print("Interaction passed: motion settings, draft isolation, mobile drawer, node focus, resize, drag and fit.")


if __name__ == "__main__":
    main()
