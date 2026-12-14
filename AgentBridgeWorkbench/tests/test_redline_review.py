"""Offline review, MCP and paper workflow contract tests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
from shutil import which
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import APP_MIME, APP_URI, GlobalMCPServer, MANUSCRIPT_APP_URI, REDLINE_APP_URI
from redline_review.diff_engine import diff_segments
from redline_review.formatter import format_feedback, resolve_review
from redline_review.parser import parse_review
from redline_review.store import ReviewStore
from scripts import paper_revision_tx as tx
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore
from workbench.workflow_v3 import WorkflowV3Executor


MARKED = (
    '#1\r\n网格为 ~~$200 \\times 200$~~【$250 \\times 250$】。\r\n理由：使用实际参数。\r\n'
    '#2\r\n~~甲旧~~【甲新】、~~乙旧~~【乙新，附句】；【新增甲】与【新增乙】。\r\n'
    '#3\r\n性能~~较低~~【更强】。'
)


class RedlineCoreTests(unittest.TestCase):
    def test_marked_boundaries_and_mixed_feedback(self):
        review = parse_review(MARKED)
        cards = review["cards"]
        edits = [[p for p in card["segments"] if p["kind"] != "equal"] for card in cards]
        self.assertEqual([len(parts) for parts in edits], [1, 4, 1])
        self.assertEqual(cards[0]["reason"], "使用实际参数。")
        self.assertEqual(edits[0][0]["after"], r"$250 \times 250$")
        self.assertEqual(edits[1][1]["after"], "乙新，附句")

        def edit(text, note=""):
            return {"status": "edit", "edited_text": text, "note": note}

        decisions = [
            [edit(r"$300 \times 300$")],
            [edit("甲定稿"), edit("乙定稿", "删去附句"), {"status": "reject"}, {"status": "reject"}],
            [{"status": "reject"}],
        ]
        state = {"cards": {card["id"]: {"segments": {segment["id"]: choice for segment, choice in zip(parts, choices)}}
                           for card, parts, choices in zip(cards, edits, decisions)}}
        self.assertEqual(resolve_review(review, state), "网格为 $300 \\times 300$。\n\n甲定稿、乙定稿；与。\n\n性能较低。")
        incremental = format_feedback(review, state)
        self.assertTrue(incremental.startswith("修改意见：没有意见的默认同意修改。"))
        for fragment in ("甲定稿", "乙定稿", "删去附句", "新增甲", "新增乙", "不添加", "保留“较低”"):
            self.assertIn(fragment, incremental)
        self.assertIn("(4)", incremental)
        self.assertEqual(format_feedback(review), "修改意见：没有意见的默认同意修改。")
        self.assertIn("#3", format_feedback(review, mode="full"))

    def test_criticmarkup_and_explicit_replace_preserve_subitem_boundaries(self):
        review = parse_review("{==事实==}{~~同一个原文~>同一个建议~~}{--移除--}、{++新增++}{>>核实<<}")
        card = review["cards"][0]
        self.assertEqual((card["before"], card["after"]), ("事实同一个原文移除、", "事实同一个建议、新增"))
        self.assertEqual(card["review_notes"], ["核实"])
        self.assertIn(("replace", "同一个原文", "同一个建议"),
                      [(p["kind"], p["before"], p["after"]) for p in card["segments"]])

    def test_structured_lcs_keeps_each_formula_and_code_whole(self):
        before = '$200 \\times 200$。\r\n价格 \\$5。 $D=\\begin{cases}1&x>0\\\\0&x=0\\end{cases}$。\r\n$$\r\nx_0\r\n$$ 与 `a=1`'
        after = before.replace('200', '250').replace('1&', '2&').replace('x_0', 'x_1').replace('a=1', 'a=2')
        segments = diff_segments(before, after)
        self.assertEqual("".join(row["before"] for row in segments), before)
        self.assertEqual("".join(row["after"] for row in segments), after)
        for atom in (r"$250 \times 250$", r"$D=\begin{cases}2&x>0\\0&x=0\end{cases}$", "$$\r\nx_1\r\n$$", "`a=2`"):
            self.assertEqual(sum(atom in row["after"] for row in segments), 1)
        self.assertTrue(any(r"\$5" in row["after"] for row in segments if row["kind"] == "equal"))
        standalone = r"\begin{equation}x_0\end{equation}"
        self.assertEqual(diff_segments(standalone, standalone.replace("_0", "_1"))[0]["before"], standalone)
        nearby = diff_segments("Old cats.\nFirst row.", "New dogs.\nSecond row.")
        self.assertEqual([part["before"] for part in nearby if part["kind"] == "replace"], ["Old cats", "First"])

    def test_card_default_and_child_choice_are_composable(self):
        review = parse_review("#1\n~~甲~~【乙】、~~丙~~【丁】")
        card, = review["cards"]
        first = next(p["id"] for p in card["segments"] if p["kind"] == "replace")
        state = {"cards": {card["id"]: {"status": "reject", "segments": {first: {"status": "accept"}}}}}
        self.assertEqual(resolve_review(review, state), "乙、丙")
        state["cards"][card["id"]] = {"status": "edit", "edited_text": ""}
        self.assertEqual(resolve_review(review, state), "")

    def test_persistence_is_utf8_and_cross_instance_writes_check_revision(self):
        with TemporaryDirectory() as directory:
            store = ReviewStore(directory)
            identifier = store.create(parse_review(MARKED))["session_id"]

            def save(note):
                try:
                    return ReviewStore(directory).save(identifier, {"overall": {"note": note}}, 0)
                except ValueError:
                    return None

            with ThreadPoolExecutor(max_workers=2) as workers:
                outcomes = list(workers.map(save, ("一条意见", "另一条意见")))
            winner, = [outcome for outcome in outcomes if outcome is not None]
            self.assertEqual(winner["revision"], 1)
            self.assertEqual(ReviewStore(directory).get(identifier), winner)
            self.assertEqual(store.save(identifier, winner["state"], 0), winner)  # retry after a dropped reply
            self.assertIn(winner["state"]["overall"]["note"], next(Path(directory).glob("*.json")).read_text("utf-8"))
            with self.assertRaises(ValueError):
                store.get("../workbench")

    def test_card_resume_status_preserves_legacy_decisions_and_remains_optional(self):
        review = parse_review("#1\n~~甲~~【乙】、~~丙~~【丁】")
        card, = review["cards"]
        card_id = card["id"]
        segment_id = next(segment["id"] for segment in card["segments"] if segment["id"])
        with TemporaryDirectory() as directory:
            store = ReviewStore(directory)
            identifier = store.create(review)["session_id"]
            legacy = store.save(identifier, {"cards": {card_id: {
                "status": "reject", "note": "整段批注", "segments": {
                    segment_id: {"status": "accept", "note": "保留子项决定"},
                },
            }}}, 0)
            legacy_choice = legacy["state"]["cards"][card_id]
            self.assertNotIn("resume_status", legacy_choice)
            self.assertEqual(resolve_review(review, legacy["state"]), "乙、丙")

            whole_text = "作者自写。\r\n"
            editing = {**legacy_choice, "status": "edit", "edited_text": whole_text, "resume_status": "reject"}
            store.save(identifier, {"cards": {card_id: editing}}, legacy["revision"])
            reopened = ReviewStore(directory).get(identifier)
            self.assertEqual(reopened["state"]["cards"][card_id], editing)
            self.assertEqual(resolve_review(review, reopened["state"]), whole_text)

            with self.assertRaises(ValueError):
                store.save(identifier, {"cards": {card_id: {**editing, "resume_status": "edit"}}}, reopened["revision"])
            restored = store.save(identifier, legacy["state"], reopened["revision"])
            self.assertEqual(restored["state"], legacy["state"])
            self.assertEqual(resolve_review(review, restored["state"]), "乙、丙")


class RedlineMCPTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = self.root / "测试 workbench.sqlite3"
        self.workbench = WorkbenchStore(self.database)
        self.addCleanup(self.workbench.close)
        self.registry = SharedRegistryBridge(self.root / "registry.json")
        self.runtime = SessionRuntime(self.workbench, self.registry)
        self.server = self.new_server()

    def new_server(self):
        return GlobalMCPServer(self.runtime, self.registry, redline_db_path=self.database)

    def rpc(self, method, params=None):
        response = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        self.assertIn("result", response, response)
        return response["result"]

    def call(self, name, *, error=False, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(result["isError"], error, result)
        return result["structuredContent"]

    def redline_app(self):
        self.rpc("initialize", {"protocolVersion": "2025-11-25"})
        app, = self.rpc("resources/read", {"uri": REDLINE_APP_URI})["contents"]
        return app

    def run_redline_javascript(self, exercise):
        node = which("node")
        if node is None:
            self.skipTest("Node.js is required to exercise the inline MCP App script")
        script, = re.findall(r"<script>(.*?)</script>", self.redline_app()["text"], re.DOTALL)
        source = self.root / "redline.js"
        source.write_text(script, encoding="utf-8")
        checked = subprocess.run([node, "--check", str(source)], capture_output=True, encoding="utf-8")
        self.assertEqual(checked.returncode, 0, checked.stderr)

        # The browser entry point needs a host. Retain the actual script and replace its startup with the probe.
        self.assertEqual(script.count("void boot();"), 1)
        browser = """
class TestElement {
  constructor(tag, namespaceURI = '') {
    Object.assign(this, {tag, namespaceURI, children: [], className: '', attrs: {}});
    this.classList = {add: name => { this.className = `${this.className} ${name}`.trim(); }};
  }
  addEventListener() {}
  setAttribute(name, value) { this.attrs[name] = String(value); }
  set textContent(text) { this.children = [String(text)]; }
  get textContent() { return this.children.map(child => child.textContent ?? child).join(''); }
  replaceChildren(...children) { this.children = children; }
  append(...children) {
    for (const child of children) this.children.push(...(child.tag === '#fragment' ? child.children : [child]));
  }
}
const MathMLElement = TestElement;
const document = {
  getElementById: id => new TestElement('div'),
  querySelectorAll: () => [],
  addEventListener() {},
  createDocumentFragment: () => new TestElement('#fragment'),
  createElement: tag => new TestElement(tag),
  createElementNS: (uri, tag) => new TestElement(tag, uri),
};
const window = {addEventListener() {}};
"""
        source.write_text(browser + script.replace("void boot();", exercise), encoding="utf-8")
        result = subprocess.run([node, str(source)], capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_manual_launch_lists_reviews_without_opening_the_latest_draft(self):
        result = self.run_redline_javascript("""
          const opened = [], listed = [];
          const latest = {session_id: 'recent'};
          post = reportSize = syncResponsiveLayout = () => {};
          rpc = async (method, params) => {
            if (method === 'ui/initialize') return {hostCapabilities: {}};
            if (method !== 'tools/call' || params.name !== 'app_read_redline_review') throw Error(method);
            const session = params.arguments.session_id ? {session_id: params.arguments.session_id} : latest;
            return {structuredContent: {session, sessions: [latest]}};
          };
          setSessions = items => listed.push(...items.map(item => item.session_id));
          openPayload = async payload => opened.push(payload.session.session_id);
          void (async () => {
            await boot();
            requestedId = 'selected';
            await boot();
            console.log(JSON.stringify({opened, listed}));
          })();
        """)
        self.assertEqual(result, {"opened": ["selected"], "listed": ["recent"]})

    def test_tool_discovery_reopen_and_export(self):
        self.rpc("initialize", {"protocolVersion": "2025-11-25"})
        tools = {tool["name"]: tool for tool in self.rpc("tools/list")["tools"]}
        opener = tools["open_redline_review"]
        self.assertEqual(opener["inputSchema"]["required"], [])
        self.assertEqual(opener["_meta"]["ui"]["resourceUri"], REDLINE_APP_URI)
        self.assertEqual([entry["type"] for entry in opener["_meta"]["com.google.antigravity/ui"]["entrypoints"]],
                         ["aux_pane", "global"])
        self.assertEqual(tools["app_save_redline_state"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertEqual({item["uri"] for item in self.rpc("resources/list")["resources"]},
                         {APP_URI, REDLINE_APP_URI, MANUSCRIPT_APP_URI})
        app, = self.rpc("resources/read", {"uri": REDLINE_APP_URI})["contents"]
        self.assertEqual(app["mimeType"], APP_MIME)
        self.assertEqual(app["_meta"]["ui"]["csp"], {"connectDomains": [], "resourceDomains": []})
        self.assertNotRegex(app["text"], r"<(?:script|link)[^>]+(?:src|href)\s*=")
        self.assertIsNone(self.call("open_redline_review")["session"])
        pushed = self.call("open_redline_review", comparisons=[{"id": "C1", "before": "甲\r\n", "after": "乙\r\n"}])
        self.assertEqual(pushed["session"]["final_text"], "乙\r\n")
        session = self.call("app_import_redline_review", source=MARKED, title="测试草稿")["session"]
        identifier = session["session_id"]
        draft = "请使用最终草稿。"
        saved = self.call("app_save_redline_state", session_id=identifier, revision=0,
                          state={"overall": {"note": "批注"}, "feedback_draft": draft})
        self.assertEqual((saved["revision"], saved["feedback"]), (1, draft))
        self.server = self.new_server()
        self.assertEqual(self.call("app_read_redline_review")["session"]["session_id"], identifier)
        loaded = self.call("open_redline_review", session_id=identifier)["session"]
        self.assertEqual((loaded["state"]["feedback_draft"], loaded["state"]["overall"]["note"]), (draft, "批注"))
        exported = self.call("export_redline_feedback", session_id=identifier)
        self.assertEqual(exported["feedback"], draft)
        self.assertIn("批注", exported["generated_feedback"])

    def test_legacy_catalog_and_app_aware_discovery(self):
        legacy = {"protocolVersion": "2024-11-05"}
        self.rpc("initialize", legacy)
        self.assertEqual(len(self.rpc("tools/list")["tools"]), 19)
        self.assertEqual([row["uri"] for row in self.rpc("resources/list")["resources"]], [APP_URI])
        for details in ({"clientInfo": {"name": "Antigravity"}},
                        {"capabilities": {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [APP_MIME]}}}}):
            with self.subTest(details=details):
                self.rpc("initialize", {**legacy, **details})
                self.assertIn("open_redline_review", {tool["name"] for tool in self.rpc("tools/list")["tools"]})
                self.assertIn(REDLINE_APP_URI, {row["uri"] for row in self.rpc("resources/list")["resources"]})

    def test_fenced_paper_import_keeps_the_reference_and_notes(self):
        proposal = {"operation_type": "section_merge", "section_id": "intro", "reference_section": "完整参考稿\r\n",
                    "review_notes": ["保留公式"]}
        source = "```json\r\n" + json.dumps({"preview": proposal}, ensure_ascii=False) + "\r\n```"
        session = self.call("app_import_redline_review", source=source)["session"]
        self.assertEqual(session["final_text"], proposal["reference_section"])
        self.assertEqual(session["review"]["review_notes"], proposal["review_notes"])
        self.assertEqual(session["review"]["paper"]["final_text_scope"], "reference_only")

    def paper_fixture(self):
        baseline = "开头。\r\n原甲；保留间隔；原乙；原丙。\r\n结尾。"
        rel = "parts/intro.md"
        changes = [{"id": f"c{i}", "before": before, "after": after} for i, (before, after) in enumerate(
            [("原甲", "改甲"), ("原乙", "改乙"), ("原丙", "改丙")], 1)]
        comparisons = [{**change, "evidence": ["表 1"], "protected_item_ids": ["fact1"], "review_notes": ["条目批注"]}
                       for change in changes]
        proposal = {"status": "ready", "operation_type": "author_polish", "section_id": "intro", "sequence": 1,
                    "comparisons": comparisons, "changes": changes, "review_notes": ["待审注释"],
                    "reference_section": baseline, "workdir": str(self.root), "evidence": {},
                    "baselines": {path: None for path in (tx.MANIFEST, tx.CHANGELOG)}}
        proposal["baselines"][rel] = {"text": baseline, "sha256": sha256(baseline.encode()).hexdigest()}
        proposal["source"] = {"path": "原稿.md", "sha256": sha256(baseline.encode()).hexdigest()}
        (self.root / rel).parent.mkdir()
        (self.root / rel).write_bytes(baseline.encode())
        (self.root / "原稿.md").write_bytes(baseline.encode())
        gate_id = "gate_author_decision"
        workflow = {"workdir": str(self.root), "nodes": [{"id": gate_id, "config": {
            "paper_local_rework": {"router": "route_handoff", "target": "neon_local_rework"},
        }}]}
        checkpoint = {"awaiting_gate": {"node_id": gate_id, "checkpoint_id": "check1", "preview": proposal},
                      "route_targets": {"route_handoff": gate_id}, "outputs": {}, "workdir": str(self.root)}
        with closing(sqlite3.connect(self.database)) as conn, conn:
            for session_id, flow_id, status, checkpoint_id, state in (
                ("pending", "paper_iterative_revision_flow", "awaiting_human", "check1", checkpoint),
                ("history", "paper_iterative_revision_flow", "completed", None, {"outputs": {"route_handoff": proposal}}),
                ("other", "unrelated", "completed", None, {"outputs": {"route_handoff": proposal}}),
            ):
                conn.execute("INSERT INTO v3_sessions VALUES (?, 1, 0, ?, ?, ?, ?, ?, '[]', '{}', '{}', '{}', '2026-12-02')",
                             (session_id, flow_id, json.dumps(workflow), status, checkpoint_id, json.dumps(state)))
        return proposal, workflow, checkpoint

    def test_paper_gates_export_exact_payloads_and_preserve_frozen_state(self):
        proposal, workflow, checkpoint = self.paper_fixture()
        with closing(sqlite3.connect(self.database)) as conn:
            snapshot = conn.execute("SELECT * FROM v3_sessions ORDER BY session_id").fetchall()
        sessions = self.call("app_list_redline_paper_sessions")["sessions"]
        self.assertEqual([row["session_id"] for row in sessions], ["pending", "history"])
        self.assertTrue(sessions[0]["can_export_local_rework"])
        self.assertFalse(sessions[1]["can_export_local_rework"])
        self.call("app_import_redline_paper_session", session_id="pending", checkpoint_id="stale", error=True)
        session = self.call("app_import_redline_paper_session", session_id="pending", checkpoint_id="check1")["session"]
        review = session["review"]
        self.assertEqual(review["cards"][0]["evidence"], ["表 1"])
        self.assertEqual(review["cards"][0]["protected_item_ids"], ["fact1"])
        self.assertEqual(review["cards"][0]["review_notes"], ["条目批注"])
        self.assertEqual(review["review_notes"], ["待审注释"])
        identifier = session["session_id"]
        self.call("app_save_redline_state", session_id=identifier, revision=0, state={"cards": {
            "#3": {"status": "reject"},
        }})
        missing_reason = self.call("export_redline_feedback", session_id=identifier)
        self.assertIsNone(missing_reason["decisions"])
        self.assertIn("填写理由", missing_reason["decisions_error"])
        self.assertIn("保留", missing_reason["feedback"])
        author_text = "作者改写\r\n" + r"$$x_0 \parallel x_1$$" + " \t"
        second_card = review["cards"][1]
        second_segment = next(segment["id"] for segment in second_card["segments"] if segment["id"])
        self.call("app_save_redline_state", session_id=identifier, revision=1, state={"cards": {
            "#2": {"status": "edit", "edited_text": author_text, "resume_status": "accept", "segments": {
                second_segment: {"status": "reject", "note": "逐段决定暂存"},
            }},
            "#3": {"status": "reject", "note": "保留限定"},
        }, "rework_items": ["#2"], "rework_instruction": "只调整措辞"})
        reopened = self.call("app_import_redline_paper_session", session_id="pending", checkpoint_id="check1")
        self.assertEqual((reopened["session"]["session_id"], reopened["session"]["revision"]), (identifier, 2))
        via_open = self.call("open_redline_review", paper_session_id="pending", checkpoint_id="check1")
        self.assertEqual((via_open["session"]["session_id"], via_open["session"]["revision"]), (identifier, 2))
        self.call("open_redline_review", checkpoint_id="check1", error=True)
        exported = self.call("export_redline_feedback", session_id=identifier)
        exact_text = f"开头。\r\n改甲；保留间隔；{author_text}；原丙。\r\n结尾。"
        self.assertEqual(exported["final_text"], exact_text)
        self.assertEqual(exported["decisions"], [
            {"id": "c1", "decision": "ACCEPT"},
            {"id": "c2", "decision": "MERGE", "text": author_text},
            {"id": "c3", "decision": "WAIVE", "reason": "保留限定"},
        ])
        self.assertEqual(tx.preflight(self.root, proposal, author_input={"decisions": exported["decisions"]})["status"], "ready")
        validated = WorkflowV3Executor.validate_paper_gate(workflow, checkpoint, decision="revise",
                                                           user_input=json.dumps(exported["local_rework"]))
        self.assertEqual((validated["rework_items"], validated["locked_items"], validated["instruction"]),
                         (["c2"], ["c1", "c3"], "只调整措辞"))
        with closing(sqlite3.connect(self.database)) as conn, conn:
            self.assertEqual(conn.execute("SELECT * FROM v3_sessions ORDER BY session_id").fetchall(), snapshot)
            trace = [{"node_id": "gate_author_decision", "event": "decision", "checkpoint_id": "check1"}]
            conn.execute("UPDATE v3_sessions SET status='completed', checkpoint_id=NULL, checkpoint_json=?, trace_json=? "
                         "WHERE session_id='pending'", (json.dumps({"outputs": {"route_handoff": proposal}}), json.dumps(trace)))
        stale = self.call("export_redline_feedback", session_id=identifier)
        self.assertIsNone(stale["local_rework"])
        self.assertIn("已更新", stale["local_rework_error"])
        historical = self.call("app_import_redline_paper_session", session_id="pending")["session"]
        self.assertEqual(historical["session_id"], identifier)
        self.assertEqual(historical["revision"], 3)
        self.assertFalse(historical["review"]["paper"]["pending"])
        self.assertEqual(historical["final_text"], exported["final_text"])

    def test_section_merge_prefers_frozen_final_text_for_preflight(self):
        baseline = "The original value."
        rel = "parts/intro.md"
        (self.root / rel).parent.mkdir(exist_ok=True)
        (self.root / rel).write_bytes(baseline.encode())
        (self.root / "原稿.md").write_bytes(baseline.encode())
        proposal = {
            "status": "ready", "operation_type": "revise", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "reference_section": "The proposed value.", "final_text": "The frozen value.",
            "comparisons": [{"id": "1", "before": baseline, "after": "The proposed value."}],
            "evidence": {}, "source": {"path": "原稿.md", "sha256": sha256(baseline.encode()).hexdigest()},
            "baselines": {
                tx.MANIFEST: None, tx.CHANGELOG: None,
                rel: {"text": baseline, "sha256": sha256(baseline.encode()).hexdigest()},
            },
        }
        self.assertEqual(tx.preflight(self.root, proposal)["status"], "ready")
        session = self.call("app_import_redline_review", source=json.dumps({"preview": proposal}))["session"]
        exported = self.call("export_redline_feedback", session_id=session["session_id"])
        self.assertEqual(exported["final_text"], "The frozen value.")
        self.assertEqual(exported["revision"], 0)
        self.assertEqual(
            tx.preflight(self.root, proposal, author_input={"mode": "section_merge", "final_text": exported["final_text"]})["status"],
            "ready",
        )

    def test_global_reject_restores_author_draft_verbatim_even_with_unlisted_edits(self):
        author_draft = "首句原话。\r\n\r\n第二句原话。\r\n"
        reference_section = "首句未列出的改写。\r\n\r\n\r\n第二句润色后。"
        proposal = {
            "status": "ready", "operation_type": "author_polish", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "author_draft_verbatim": author_draft, "reference_section": reference_section,
            "final_text": reference_section,
            "comparisons": [{"id": "1", "before": "第二句原话。", "after": "第二句润色后。"}],
        }
        session = self.call("app_import_redline_review", source=json.dumps({"preview": proposal}))["session"]
        identifier = session["session_id"]
        self.call("app_save_redline_state", session_id=identifier, revision=0, state={"overall": {"status": "reject"}})
        rejected = self.call("export_redline_feedback", session_id=identifier)
        self.assertEqual(rejected["final_text"], author_draft)
        self.assertEqual(rejected["revision"], 1)
        self.call("app_save_redline_state", session_id=identifier, revision=1, state={
            "overall": {"status": "reject"},
            "cards": {"#1": {"status": "edit", "edited_text": "第二句手打定稿。"}},
        })
        partial = self.call("export_redline_feedback", session_id=identifier)
        self.assertEqual(partial["final_text"], "首句原话。\r\n\r\n第二句手打定稿。\r\n")

    def test_formula_whitespace_pairing_merges_single_replace_and_keeps_exact_bytes(self):
        from redline_review.diff_engine import diff_segments

        before = "甲$\\alpha\\in\\{\\parallel,z\\}$ 乙\r\n旧句。"
        after = "甲 $\\alpha \\in \\{\\parallel, z\\}$乙\r\n新句。"
        segments = diff_segments(before, after, "#1")
        self.assertEqual("".join(seg["before"] for seg in segments).encode("utf-8"), before.encode("utf-8"))
        self.assertEqual("".join(seg["after"] for seg in segments).encode("utf-8"), after.encode("utf-8"))
        changed = [seg for seg in segments if seg["kind"] != "equal"]
        formula_segs = [seg for seg in changed if "\\parallel" in seg["before"] or "\\parallel" in seg["after"]]
        self.assertEqual(len(formula_segs), 1)
        self.assertEqual(formula_segs[0]["kind"], "replace")
        # Independent prose change remains separately approvable.
        prose_segs = [seg for seg in changed if "旧" in seg["before"] or "新" in seg["after"]]
        self.assertEqual(len(prose_segs), 1)
        self.assertEqual((prose_segs[0]["before"], prose_segs[0]["after"]), ("旧", "新"))

        # Duplicate formulas with ambiguous pairing are not merged across gaps.
        dup_before = "A$x+1$ B$x+1$ C"
        dup_after = "A $x + 1$B $x + 1$C"
        dup_segments = diff_segments(dup_before, dup_after, "#1")
        self.assertEqual("".join(seg["before"] for seg in dup_segments), dup_before)
        self.assertEqual("".join(seg["after"] for seg in dup_segments), dup_after)
        self.assertGreaterEqual(sum(seg["kind"] != "equal" for seg in dup_segments), 2)

        # Code spans are never treated as math formulas.
        code_before = "用 `$x$` 结束"
        code_after = "用 `$x $`结束"
        code_segments = diff_segments(code_before, code_after, "#1")
        self.assertEqual("".join(seg["before"] for seg in code_segments), code_before)
        self.assertEqual("".join(seg["after"] for seg in code_segments), code_after)

    def test_reloading_unchanged_checkpoint_reuses_legacy_segments_and_decisions(self):
        from redline_review.store import ReviewStore

        store = ReviewStore(self.root / "legacy_store")
        before = "甲$\\alpha\\in\\{\\parallel,z\\}$ 乙"
        after = "甲 $\\alpha \\in \\{\\parallel, z\\}$乙"
        legacy_segments = [
            {"id": "", "kind": "equal", "before": "甲", "after": "甲"},
            {"id": "#1.1", "kind": "delete", "before": "$\\alpha\\in\\{\\parallel,z\\}$", "after": ""},
            {"id": "", "kind": "equal", "before": " ", "after": " "},
            {"id": "#1.2", "kind": "insert", "before": "", "after": "$\\alpha \\in \\{\\parallel, z\\}$"},
            {"id": "", "kind": "equal", "before": "乙", "after": "乙"},
        ]
        legacy_review = {
            "cards": [{"id": "#1", "source_id": "c1", "title": "", "before": before, "after": after,
                       "reason": "", "evidence": [], "protected_item_ids": [], "review_notes": [],
                       "segments": legacy_segments}],
            "paper": {"pending": True, "checkpoint_id": "cp1"},
        }
        paper_key = ["sess1", "revision:1", 1]
        created = store.create(legacy_review, "旧草稿", paper_key=paper_key)
        saved = store.save(created["session_id"], {
            "cards": {
                "#1": {
                    "status": "pending",
                    "segments": {
                        "#1.1": {"status": "reject", "note": "保留原式"},
                        "#1.2": {"status": "reject", "note": "不重复插入"},
                    },
                },
            },
        }, created["revision"])

        # Reloading the same unchanged checkpoint with upgraded (merged) segments must keep
        # session_id, legacy segment IDs, and saved decisions intact.
        upgraded_review = {
            **legacy_review,
            "cards": [{
                **legacy_review["cards"][0],
                "segments": [
                    {"id": "", "kind": "equal", "before": "甲", "after": "甲"},
                    {"id": "#1.1", "kind": "replace",
                     "before": "$\\alpha\\in\\{\\parallel,z\\}$ ",
                     "after": " $\\alpha \\in \\{\\parallel, z\\}$"},
                    {"id": "", "kind": "equal", "before": "乙", "after": "乙"},
                ],
            }],
        }
        reloaded = store.create(upgraded_review, "旧草稿", paper_key=paper_key)
        self.assertEqual(reloaded["session_id"], created["session_id"])
        self.assertEqual(reloaded["review"]["cards"][0]["segments"], legacy_segments)
        self.assertEqual(reloaded["state"], saved["state"])

    def test_redline_app_html_has_split_layout_math_commands_and_strict_csp(self):
        app = self.redline_app()
        html = app["text"]
        self.assertEqual(app["_meta"]["ui"]["csp"], {"connectDomains": [], "resourceDomains": []})
        self.assertNotRegex(html, r"<(?:script|link)[^>]+(?:src|href)\s*=")
        for token in (
            "review-split", "split-resizer", "renderFullSideWithSegments", "renderInlineDiffWithSegments",
            "parallel:", "mathbf", "mathcal", "mathbb", "displaystyle", "aligned", "formula-ctx",
            "行内对照", "原文/建议并排", "改后成稿", "通读整节", "恢复逐段编辑",
            "编辑整卡", "编辑分段", "当前整卡自写定稿", "section-anchor",
        ):
            with self.subTest(token=token):
                self.assertTrue(token in html, f"App HTML is missing {token!r}")

    def test_redline_app_inline_script_renders_gathered_and_tags_as_mathml(self):
        gathered = "\\begin{gathered}\r\n" + r"a_1=\frac{1}{2}\\" + "\r\n" + r"b_2=\sqrt{3}" + "\r\n\\end{gathered}"
        tagged = "\\[\r\n" + gathered + r"\tag{4}" + "\r\n\\]"
        tagged_standalone = gathered + "\r\n" + r"\tag{5}"
        starred = r"$$c^2=9\tag*{★}$$"
        manuscript = (
            r"$$\begin{gathered}\Delta E_\alpha(r) = E_\alpha(r; P = 1) - E_\alpha(r; P = 0.01)"
            r"\\\Delta\Delta E_z(1) = \Delta E_{z,\mathrm{II}}(1) - \Delta E_{z,\mathrm{I}}(1)"
            r"\end{gathered}\tag{6}$$"
        )
        unsupported = r"$\unknownCommand{x}$"
        sources = [gathered, tagged, tagged_standalone, starred, manuscript, unsupported]
        rendered = self.run_redline_javascript("""
          function descendants(element) {
            return [element, ...element.children.filter(child => child instanceof TestElement).flatMap(descendants)];
          }
          const results = SOURCES.map(source => {
            const parent = new TestElement('div');
            renderRich(parent, source);
            const elements = descendants(parent);
            const math = elements.find(element => element.tag === 'math');
            return {
              math: math ? {namespace: math.namespaceURI, attrs: math.attrs} : null,
              mathTags: math ? descendants(math).map(element => element.tag) : [],
              alignment: elements.find(element => element.tag === 'mtable')?.attrs.columnalign ?? null,
              columns: elements.filter(element => element.tag === 'mtr').map(row =>
                row.children.filter(cell => cell.tag === 'mtd').length),
              label: elements.find(element => element.className === 'math-tag')?.textContent ?? null,
              fallback: elements.find(element => element.className === 'math-fallback')?.textContent ?? null,
            };
          });
          console.log(JSON.stringify(results));
        """.replace("SOURCES", json.dumps(sources)))
        for source, result, label in zip(sources[:-1], rendered[:-1], [None, "(4)", "(5)", "★", "(6)"], strict=True):
            with self.subTest(source=source):
                self.assertIsNone(result["fallback"])
                self.assertEqual(result["math"]["namespace"], "http://www.w3.org/1998/Math/MathML")
                self.assertEqual(result["math"]["attrs"]["display"], "block")
                self.assertEqual(result["math"]["attrs"]["title"], source)
                self.assertEqual(result["label"], label)
        for result in rendered[:3]:
            self.assertEqual(result["columns"], [1, 1])
            self.assertTrue({"mtable", "msub", "mfrac", "msqrt"} <= set(result["mathTags"]))
        self.assertEqual((rendered[4]["columns"], rendered[4]["alignment"]), ([1, 1], "center"))
        self.assertEqual((rendered[-1]["math"], rendered[-1]["fallback"]), (None, unsupported))

    def test_redline_app_section_composition_matches_exact_server_exports(self):
        self.paper_fixture()
        initial = self.call("app_import_redline_paper_session", session_id="pending", checkpoint_id="check1")["session"]
        identifier = initial["session_id"]
        initial_text = self.call("export_redline_feedback", session_id=identifier)["final_text"]
        segment_id = next(seg["id"] for seg in initial["review"]["cards"][1]["segments"] if seg["id"])
        self.call("app_save_redline_state", session_id=identifier, revision=initial["revision"], state={"cards": {
            "#1": {"status": "reject", "note": "保留原句"},
            "#2": {"status": "edit", "edited_text": "", "resume_status": "reject", "segments": {
                segment_id: {"status": "edit", "edited_text": "手写", "note": "逐段批注"},
            }},
        }})
        edited = self.call("open_redline_review", session_id=identifier)["session"]
        edited_text = self.call("export_redline_feedback", session_id=identifier)["final_text"]

        browser = self.run_redline_javascript("""
          function section(record) {
            const {source, anchors} = composeSection(record);
            return {source, choices: anchors.map(({cardId, start, end}) => [cardId, source.slice(start, end)])};
          }
          const records = SESSIONS.map(session => ({session, reviewState: normalizeState(session.state)}));
          const sections = records.map(section);
          const edited = records[1];
          const card = edited.session.review.cards[1];
          const choice = cardDecision(edited, card.id);
          resumeSegmentReview(choice);
          const resumed = section(edited);
          const resumedState = structuredClone(edited.reviewState);
          startCardEdit(choice, composeCard(edited, card).source);
          const legacy = {status: 'edit', edited_text: 'Legacy edit'};
          resumeSegmentReview(legacy);
          const source = PAPER_SOURCE;
          const noChange = applyTextareaEdit(source, textareaValue(source));
          const textEdit = applyTextareaEdit(source, textareaValue(source).replace('0.01', '0.02'));
          console.log(JSON.stringify({sections, resumed, resumedState, editing: choice, legacyStatus: legacy.status,
            noChange, textEdit}));
        """.replace("SESSIONS", json.dumps([initial, edited])).replace("PAPER_SOURCE", json.dumps(
            "起首\r\n$$a = 0.01$$\r\n正文\n末行\r"
        )))
        self.assertEqual(browser["sections"], [
            {"source": initial_text, "choices": [["#1", "改甲"], ["#2", "改乙"], ["#3", "改丙"]]},
            {"source": edited_text, "choices": [["#1", "原甲"], ["#2", ""], ["#3", "改丙"]]},
        ])
        resumed_state = browser["resumedState"]
        resumed_choice = resumed_state["cards"]["#2"]
        self.assertEqual(resumed_choice["status"], "reject")
        self.assertNotIn("resume_status", resumed_choice)
        self.assertEqual(resumed_choice["segments"], edited["state"]["cards"]["#2"]["segments"])
        self.assertEqual(browser["editing"], {**resumed_choice, "status": "edit", "resume_status": "reject", "edited_text": "手写乙"})
        self.assertEqual(browser["legacyStatus"], "pending")
        self.assertEqual(browser["noChange"], "起首\r\n$$a = 0.01$$\r\n正文\n末行\r")
        self.assertEqual(browser["textEdit"], "起首\r\n$$a = 0.02$$\r\n正文\n末行\r")
        self.call("app_save_redline_state", session_id=identifier, revision=edited["revision"], state=resumed_state)
        resumed = self.call("export_redline_feedback", session_id=identifier)
        self.assertEqual(browser["resumed"], {
            "source": resumed["final_text"], "choices": [["#1", "原甲"], ["#2", "手写乙"], ["#3", "改丙"]],
        })

    def test_whole_card_edit_export_covers_accept_waive_empty_and_crlf_merge(self):
        baseline = "前置：old。后置"
        rel = "parts/intro.md"
        (self.root / rel).parent.mkdir(exist_ok=True)
        (self.root / rel).write_bytes(baseline.encode())
        (self.root / "原稿.md").write_bytes(baseline.encode())
        proposal = {
            "status": "ready", "operation_type": "author_polish", "section_id": "intro",
            "sequence": 1, "reference_section": "前置：new。后置",
            "changes": [{"id": "c1", "before": "old", "after": "new"}],
            "comparisons": [{"id": "c1", "before": "old", "after": "new", "reason": "替换"}],
            "evidence": {}, "source": {"path": "原稿.md", "sha256": sha256(baseline.encode()).hexdigest()},
            "baselines": {
                tx.MANIFEST: None, tx.CHANGELOG: None,
                rel: {"text": baseline, "sha256": sha256(baseline.encode()).hexdigest()},
            },
        }
        session = self.call("app_import_redline_review", source=json.dumps({"preview": proposal}))["session"]
        sid = session["session_id"]
        rev = session["revision"]
        cases = [
            ({"status": "edit", "edited_text": "new"}, {"id": "c1", "decision": "ACCEPT"}, "前置：new。后置"),
            ({"status": "edit", "edited_text": "old", "note": "保留原表达"}, {"id": "c1", "decision": "WAIVE", "reason": "保留原表达"}, "前置：old。后置"),
            ({"status": "edit", "edited_text": ""}, {"id": "c1", "decision": "MERGE", "text": ""}, "前置：。后置"),
            ({"status": "edit", "edited_text": "自写\r\n第二行\t"}, {"id": "c1", "decision": "MERGE", "text": "自写\r\n第二行\t"}, "前置：自写\r\n第二行\t。后置"),
        ]
        for card_state, expected_decision, expected_final in cases:
            with self.subTest(expected=expected_decision):
                saved = self.call("app_save_redline_state", session_id=sid, revision=rev, state={"cards": {"#1": card_state}})
                rev = saved["revision"]
                exported = self.call("export_redline_feedback", session_id=sid)
                self.assertEqual(exported["decisions"], [expected_decision])
                self.assertEqual(exported["final_text"], expected_final)

    def test_section_merge_identical_ends_reject_and_dynamic_scope(self):
        same_proposal = {
            "status": "ready", "operation_type": "author_polish", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "author_draft_verbatim": "original | same", "reference_section": "rewritten | same",
            "final_text": "rewritten | same",
            "comparisons": [{"id": "1", "before": "same", "after": "same"}],
        }
        s1 = self.call("app_import_redline_review", source=json.dumps({"preview": same_proposal}))["session"]
        sid1 = s1["session_id"]
        self.assertEqual(self.call("export_redline_feedback", session_id=sid1)["final_text"], "rewritten | same")
        saved_global = self.call("app_save_redline_state", session_id=sid1, revision=0, state={"overall": {"status": "reject"}})
        self.assertEqual(self.call("export_redline_feedback", session_id=sid1)["final_text"], "original | same")
        saved_card = self.call("app_save_redline_state", session_id=sid1, revision=saved_global["revision"],
                               state={"overall": {"status": "pending"}, "cards": {"#1": {"status": "reject"}}})
        self.assertEqual(self.call("export_redline_feedback", session_id=sid1)["final_text"], "original | same")
        s1_rejected = self.call("open_redline_review", session_id=sid1)["session"]

        dup_proposal = {
            "status": "ready", "operation_type": "author_polish", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "author_draft_verbatim": "a a", "reference_section": "b b",
            "final_text": "b b",
            "comparisons": [{"id": "1", "before": "a", "after": "b"}],
        }
        s2 = self.call("app_import_redline_review", source=json.dumps({"preview": dup_proposal}))["session"]
        sid2 = s2["session_id"]
        exp_full = self.call("export_redline_feedback", session_id=sid2)
        self.assertEqual(exp_full["final_text"], "b b")
        self.assertEqual(exp_full["paper"]["final_text_scope"], "section")
        self.call("app_save_redline_state", session_id=sid2, revision=0, state={"cards": {"#1": {"status": "edit", "edited_text": "c"}}})
        exp_frag = self.call("export_redline_feedback", session_id=sid2)
        self.assertEqual(exp_frag["final_text"], "c")
        self.assertEqual(exp_frag["paper"]["final_text_scope"], "fragments")

        js_check = self.run_redline_javascript("""
          const recRejected = {session: S1_REJECTED, reviewState: normalizeState(S1_REJECTED.state)};
          const recGlobal = {session: S1_REJECTED, reviewState: normalizeState({overall: {status: 'reject'}})};
          const recAccept = {session: S1_REJECTED, reviewState: normalizeState({})};
          const recDup = {session: S2_DUP, reviewState: normalizeState(S2_DUP.state)};
          console.log(JSON.stringify({
            cardReject: composeSection(recRejected),
            globalReject: composeSection(recGlobal),
            defaultAccept: composeSection(recAccept),
            dupAccept: composeSection(recDup),
          }));
        """.replace("S1_REJECTED", json.dumps(s1_rejected)).replace("S2_DUP", json.dumps(s2)))
        self.assertEqual(js_check["cardReject"]["source"], "original | same")
        self.assertEqual(js_check["globalReject"]["source"], "original | same")
        self.assertEqual(js_check["defaultAccept"]["source"], "rewritten | same")
        self.assertEqual((js_check["dupAccept"]["source"], js_check["dupAccept"]["scope"]), ("b b", "section"))

    def test_redline_app_conflict_recovery_anchors_inline_tag_card_choice_and_selection(self):
        frozen_false = {
            "status": "ready", "operation_type": "author_polish", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "author_draft_verbatim": "NEW context | OLD", "reference_section": "NEW context | FINAL",
            "final_text": "NEW context | FINAL",
            "comparisons": [{"id": "1", "before": "OLD", "after": "NEW"}],
        }
        frozen_ok = {
            "status": "ready", "operation_type": "author_polish", "mode": "section_merge", "section_id": "intro",
            "sequence": 1, "author_draft_verbatim": "alpha | OLD", "reference_section": "alpha' | NEW",
            "final_text": "alpha' | NEW",
            "comparisons": [{"id": "1", "before": "OLD", "after": "NEW"}],
        }
        s_false = self.call("app_import_redline_review", source=json.dumps({"preview": frozen_false}))["session"]
        s_ok = self.call("app_import_redline_review", source=json.dumps({"preview": frozen_ok}))["session"]
        s_tag_del = self.call("app_import_redline_review", source=r"\begin{gathered}x\end{gathered}~~\tag{5}~~")["session"]
        s_tag_ins = self.call("app_import_redline_review", source=r"\begin{gathered}x\end{gathered}{++\tag{5}++}")["session"]
        s_two_segs = self.call("app_import_redline_review", source="{--a--}{++A++}|{--b--}{++B++}")["session"]

        result = self.run_redline_javascript("""
          globalThis.CSS = { escape: s => String(s) };
          document.querySelector = sel => sel === '[data-export="decisions"]' ? document.getElementById('decisions-btn') : null;
          TestElement.prototype.hasChildNodes = function() { return (this.children || []).length > 0; };
          TestElement.prototype.cloneNode = function() {
            const copy = document.createElement(this.tag);
            copy.className = this.className;
            copy.children = [...this.children];
            return copy;
          };
          const storeMap = new Map();
          globalThis.localStorage = {
            getItem: k => storeMap.has(k) ? storeMap.get(k) : null,
            setItem: (k, v) => storeMap.set(k, String(v)),
            removeItem: k => storeMap.delete(k),
          };
          const elCache = new Map();
          const origGetById = document.getElementById;
          document.getElementById = id => {
            if (!elCache.has(id)) {
              const el = new TestElement('div');
              el.dataset = {};
              el.style = { setProperty() {} };
              el.classList.toggle = () => {};
              el.classList.remove = () => {};
              el.querySelector = () => null;
              el.querySelectorAll = () => [];
              el.scrollIntoView = () => {};
              el.focus = () => {};
              elCache.set(id, el);
            }
            return elCache.get(id);
          };
          const origCreate = document.createElement;
          document.createElement = tag => {
            const el = origCreate(tag);
            el.dataset = {};
            el.style = { setProperty() {} };
            el.listeners = {};
            el.addEventListener = (evt, fn) => { (el.listeners[evt] ||= []).push(fn); };
            el.classList.toggle = () => {};
            el.classList.remove = () => {};
            el.querySelector = () => null;
            el.querySelectorAll = sel => {
              const out = [];
              const walk = n => {
                for (const c of n.children || []) {
                  if (!(c instanceof TestElement)) continue;
                  if (sel === '.draft-run' && (c.className || '').split(' ').includes('draft-run')) out.push(c);
                  if (sel === '.seg-link' && (c.className || '').split(' ').includes('seg-link')) out.push(c);
                  walk(c);
                }
              };
              walk(el);
              return out;
            };
            el.hasChildNodes = () => (el.children || []).length > 0;
            el.focus = () => {};
            return el;
          };
          globalThis.requestAnimationFrame = () => {};
          function descendants(el) {
            return [el, ...(el.children || []).filter(c => c instanceof TestElement).flatMap(descendants)];
          }

          // 1) Conflict reload preserves local unsaved draft in recovery & journal
          const localRec = {
            session: {...S_TWO, revision: 4},
            revision: 4,
            reviewState: normalizeState({overall: {status: 'pending', note: 'LOCAL'}}),
          };
          setJournal(localRec);
          const remotePayload = {session: {...S_TWO, revision: 5, state: normalizeState({overall: {status: 'pending', note: 'REMOTE'}})}};
          openPayload(remotePayload, true, true);
          const afterReload = {
            loadedNote: state.active.reviewState.overall.note,
            recoveryNote: state.active.recovery?.overall?.note ?? null,
            journalStillPresent: getJournal(state.active) !== null,
            recoverHidden: document.getElementById('recover-draft').hidden,
          };

          // 2) Frozen anchor guard
          const falseAnchors = composeSection({session: S_FALSE, reviewState: normalizeState(S_FALSE.state)}).anchors;
          const okAnchors = composeSection({session: S_OK, reviewState: normalizeState(S_OK.state)}).anchors;

          // 3) Inline diff preserves post-edit formula on tag delete & insert
          const delBox = document.createElement('div');
          renderInlineDiffWithSegments(delBox, {session: S_TAG_DEL, reviewState: normalizeState(S_TAG_DEL.state)}, S_TAG_DEL.review.cards[0], () => {});
          const delNodes = descendants(delBox);
          const insBox = document.createElement('div');
          renderInlineDiffWithSegments(insBox, {session: S_TAG_INS, reviewState: normalizeState(S_TAG_INS.state)}, S_TAG_INS.review.cards[0], () => {});
          const insNodes = descendants(insBox);

          // 4) Ordinary card-level choice preserves per-segment custom edit
          const twoRec = {
            session: S_TWO,
            revision: 0,
            reviewState: normalizeState({cards: {'#1': {status: 'pending', segments: {'#1.1': {status: 'edit', edited_text: 'CUSTOM'}}}}}),
          };
          state.active = twoRec;
          const ws = renderActiveCardWorkspace(twoRec, S_TWO.review.cards[0]);
          const allBtns = descendants(ws).filter(el => el.tag === 'button');
          const ordinaryAccept = allBtns.find(b => b.textContent.includes('接受') && !b.textContent.includes('整卡'));
          ordinaryAccept.listeners.click[0]({stopPropagation() {}});
          const afterOrdinary = {
            seg1Status: twoRec.reviewState.cards['#1'].segments['#1.1'].status,
            composed: composeCard(twoRec, S_TWO.review.cards[0]).source,
          };
          const batchAcceptBtn = allBtns.find(b => b.textContent === '整卡接受');
          batchAcceptBtn.listeners.click[0]({stopPropagation() {}});
          const afterBatch = {
            seg1Status: twoRec.reviewState.cards['#1'].segments['#1.1'].status,
            composed: composeCard(twoRec, S_TWO.review.cards[0]).source,
          };

          // 5) Legacy multi-segment formula selection unhides btnCrossEdit
          const legacyCard = {
            id: '#1', before: '$a+b$', after: '$x+y$',
            segments: [
              {id: null, kind: 'equal', before: '$', after: '$'},
              {id: '#1.1', kind: 'replace', before: 'a', after: 'x'},
              {id: null, kind: 'equal', before: '+', after: '+'},
              {id: '#1.2', kind: 'replace', before: 'b', after: 'y'},
              {id: null, kind: 'equal', before: '$', after: '$'},
            ],
          };
          const legacyRec = {
            session: {...S_TWO, review: {...S_TWO.review, cards: [legacyCard]}},
            revision: 0,
            reviewState: normalizeState({}),
          };
          state.active = legacyRec;
          state.compareModeOverride = 'draft';
          const legacyWs = renderActiveCardWorkspace(legacyRec, legacyCard);
          const legacyDraftBody = descendants(legacyWs).find(el => (el.listeners?.pointerup || []).length > 0);
          const legacyRuns = legacyDraftBody.querySelectorAll('.draft-run');
          const crossBtn = descendants(legacyWs).find(el => el.tag === 'button' && el.textContent === '编辑选区所在整卡');
          window.getSelection = () => ({
            rangeCount: 1, isCollapsed: false,
            getRangeAt: () => ({ intersectsNode: n => n === legacyRuns[0] }),
          });
          legacyDraftBody.listeners.pointerup[0]();

          console.log(JSON.stringify({
            afterReload,
            falseAnchors,
            okAnchors: okAnchors.map(a => a.cardId),
            delHasDelMath: delNodes.some(n => n.tag === 'del' && descendants(n).some(c => c.tag === 'math')),
            delHasInsMath: delNodes.some(n => n.tag === 'ins' && descendants(n).some(c => c.tag === 'math')),
            insHasDelMath: insNodes.some(n => n.tag === 'del' && descendants(n).some(c => c.tag === 'math')),
            insHasInsMath: insNodes.some(n => n.tag === 'ins' && descendants(n).some(c => c.tag === 'math')),
            afterOrdinary,
            afterBatch,
            legacyRunSegCount: (legacyRuns[0]?.dataset.segIds || '').split('\\n').filter(Boolean).length,
            crossBtnHiddenAfterSelect: crossBtn.hidden,
          }));
          clearTimeout(twoRec.timer);
          process.exit(0);
        """.replace("S_FALSE", json.dumps(s_false))
           .replace("S_OK", json.dumps(s_ok))
           .replace("S_TAG_DEL", json.dumps(s_tag_del))
           .replace("S_TAG_INS", json.dumps(s_tag_ins))
           .replace("S_TWO", json.dumps(s_two_segs)))

        self.assertEqual(result["afterReload"], {
            "loadedNote": "REMOTE",
            "recoveryNote": "LOCAL",
            "journalStillPresent": True,
            "recoverHidden": False,
        })
        self.assertEqual(result["falseAnchors"], [])
        self.assertEqual(result["okAnchors"], ["#1"])
        self.assertTrue(result["delHasDelMath"])
        self.assertTrue(result["delHasInsMath"])
        self.assertTrue(result["insHasDelMath"])
        self.assertTrue(result["insHasInsMath"])
        self.assertEqual(result["afterOrdinary"], {"seg1Status": "edit", "composed": "CUSTOM|B"})
        self.assertEqual(result["afterBatch"], {"seg1Status": "pending", "composed": "A|B"})
        self.assertEqual(result["legacyRunSegCount"], 2)
        self.assertFalse(result["crossBtnHiddenAfterSelect"])


if __name__ == "__main__":
    unittest.main()
