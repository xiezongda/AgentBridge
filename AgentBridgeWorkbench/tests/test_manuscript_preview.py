"""Tests for the merged committed-manuscript side-pane preview and safe exports/*.md writer."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server import APP_MIME, APP_URI, GlobalMCPServer, MANUSCRIPT_APP_URI
from scripts import paper_revision_tx
from workbench.manuscript_preview import (
    build_manuscript_preview, discover_paper_projects, export_merged_manuscript,
)
from workbench.registry_sync import SharedRegistryBridge
from workbench.session_runtime import SessionRuntime
from workbench.storage import WorkbenchStore


def _write_approval(approval_dir: Path, root: Path, proposal: dict, author_input: dict | None = None,
                    cleanup=None) -> str:
    record = {
        "schema": "readonly_record_v1",
        "workdir": str(root),
        "preview": proposal,
        "user_choice": {"decision": "approve", "user_input": author_input},
    }
    raw = paper_revision_tx._json_bytes(record)
    op_id = sha256(raw).hexdigest()
    approval_dir.mkdir(parents=True, exist_ok=True)
    path = approval_dir / f"{op_id}.json"
    path.write_bytes(raw)
    os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    if cleanup is not None:
        cleanup(lambda p=path: p.exists() and os.chmod(p, stat.S_IWUSR | stat.S_IRUSR))
    return op_id


def _create_paper_project(root: Path, approvals: Path, cleanup=None) -> Path:
    raw_dir = root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    s1 = "# 1. 引言\n\n背景与动机，体系尺寸 $L=250$。\n"
    s2 = "## 2.1 模型动力学\n\n原始 2.1 描述。\n"
    s3 = "## 2.2 扫描参数\n\n原始 2.2 描述。\n"
    s4 = "## 2.3 统计观测量\n\n待修订 2.3 描述。\n"
    chunks = [("01_intro", s1), ("02_1_dynamics", s2), ("02_2_params", s3), ("02_3_metrics", s4)]
    source_bytes = b"".join(text.encode("utf-8") for _, text in chunks)
    source = raw_dir / "manuscript.md"
    source.write_bytes(source_bytes)
    sections = []
    offset = 0
    for sid, text in chunks:
        size = len(text.encode("utf-8"))
        sections.append({"section_id": sid, "start_byte": offset, "end_byte": offset + size})
        offset += size

    source_sha = sha256(source_bytes).hexdigest()
    partition = {
        "status": "ready",
        "operation_type": "partition",
        "source": {"path": "raw/manuscript.md", "sha256": source_sha},
        "baselines": {
            "paper_manifest.md": None,
            "revisions/changelog.md": None,
            **{f"parts/{sid}.md": None for sid, _ in chunks},
        },
        "sections": sections,
    }
    op_part = _write_approval(approvals, root, partition, cleanup=cleanup)
    paper_revision_tx.apply(approvals, op_part)

    # Commit 02_1_dynamics and 02_2_params cleanly; leave 01_intro and 02_3_metrics as partition_only.
    for sid, before, after in (
        ("02_1_dynamics", "原始 2.1 描述。", "已定稿 2.1：表面覆盖率与吸附规则 $p_\\alpha(r)$。"),
        ("02_2_params", "原始 2.2 描述。", "已定稿 2.2：总沉积 $640\\,\\mathrm{ML}$、320 层。"),
    ):
        part_text = (root / "parts" / f"{sid}.md").read_text(encoding="utf-8")
        manifest_text = (root / "paper_manifest.md").read_text(encoding="utf-8")
        changelog_text = (root / "revisions" / "changelog.md").read_text(encoding="utf-8")
        proposal = {
            "status": "ready",
            "operation_type": "author_polish",
            "source_mode": "author_polish",
            "source": {"path": "raw/manuscript.md", "sha256": source_sha},
            "section_id": sid,
            "sequence": 1,
            "baselines": {
                f"parts/{sid}.md": {"text": part_text},
                "paper_manifest.md": {"text": manifest_text},
                "revisions/changelog.md": {"text": changelog_text},
            },
            "changes": [{"id": "1", "before": before, "after": after, "reason": "定稿", "evidence": "源码"}],
            "comparisons": [{"id": "1", "before": before, "after": after, "reason": "定稿", "evidence": "源码"}],
            "reference_section": part_text.replace(before, after, 1),
            "review_notes": [],
        }
        op_rev = _write_approval(approvals, root, proposal, {"decisions": [{"id": "1", "decision": "ACCEPT"}]},
                                 cleanup=cleanup)
        paper_revision_tx.apply(approvals, op_rev)
    return root


class ManuscriptPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project = self.tmp / "KMC_Paper_Demo"
        self.approvals = self.tmp / "approvals"
        _create_paper_project(self.project, self.approvals, cleanup=self.addCleanup)
        self.db_path = self.tmp / "workbench.sqlite3"
        self.store = self.enterContext(closing(WorkbenchStore(self.db_path)))
        self.registry = SharedRegistryBridge(self.tmp / "registry.json")
        self.runtime = SessionRuntime(self.store, self.registry)
        self.server = GlobalMCPServer(self.runtime, self.registry)

    def rpc(self, method: str, params: dict | None = None):
        response = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        self.assertNotIn("error", response, response)
        return response["result"]

    def call_tool(self, name: str, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        self.assertFalse(result["isError"], result)
        return result["structuredContent"]

    def test_build_preview_merges_committed_only_and_full_in_canonical_order(self):
        preview = build_manuscript_preview(self.project)
        self.assertEqual(preview["mode"], "committed")
        self.assertEqual(preview["project_name"], "KMC_Paper_Demo")
        self.assertEqual(preview["summary"]["total_sections"], 4)
        self.assertEqual(preview["summary"]["committed_sections"], 2)
        self.assertEqual(preview["summary"]["pending_sections"], 2)
        self.assertEqual(preview["summary"]["drift_sections"], 0)
        self.assertEqual([s["section_id"] for s in preview["sections"]],
                         ["01_intro", "02_1_dynamics", "02_2_params", "02_3_metrics"])
        self.assertEqual([s["is_committed"] for s in preview["sections"]], [False, True, True, False])

        committed_md = preview["committed_markdown"]
        self.assertIn("已定稿 2.1", committed_md)
        self.assertIn("已定稿 2.2", committed_md)
        self.assertNotIn("背景与动机", committed_md)
        self.assertNotIn("待修订 2.3", committed_md)
        self.assertLess(committed_md.index("已定稿 2.1"), committed_md.index("已定稿 2.2"))

        full_md = preview["full_markdown"]
        self.assertLess(full_md.index("背景与动机"), full_md.index("已定稿 2.1"))
        self.assertLess(full_md.index("已定稿 2.2"), full_md.index("待修订 2.3"))

    def test_export_writes_strictly_inside_exports_and_rejects_traversal_and_symlinks(self):
        before_manifest = (self.project / "paper_manifest.md").read_bytes()
        before_raw = (self.project / "raw" / "manuscript.md").read_bytes()

        res = export_merged_manuscript(self.project, mode="committed")
        self.assertTrue(res["ok"])
        self.assertEqual(res["relative_path"], "exports/committed_merged.md")
        self.assertEqual(res["section_ids"], ["02_1_dynamics", "02_2_params"])
        exported = self.project / "exports" / "committed_merged.md"
        self.assertTrue(exported.is_file())
        self.assertIn("已定稿 2.1", exported.read_text(encoding="utf-8"))
        self.assertNotIn("背景与动机", exported.read_text(encoding="utf-8"))
        self.assertEqual((self.project / "paper_manifest.md").read_bytes(), before_manifest)
        self.assertEqual((self.project / "raw" / "manuscript.md").read_bytes(), before_raw)

        res_full = export_merged_manuscript(self.project, mode="full", filename="全稿快照.md")
        self.assertEqual(res_full["relative_path"], "exports/全稿快照.md")
        self.assertEqual(res_full["section_count"], 4)

        for bad_name in ("../escape.md", "sub/out.md", "bad.txt", "CON.md", "parts/01_intro.md"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(ValueError):
                    export_merged_manuscript(self.project, mode="committed", filename=bad_name)

        # Reject symlink target inside exports/
        outside = self.tmp / "outside_secret.md"
        outside.write_bytes(b"untouched")
        symlink_target = self.project / "exports" / "linked.md"
        try:
            os.symlink(outside, symlink_target)
        except OSError:
            real_lstat = Path.lstat
            fake_stat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

            def fake_lstat_fn(path_self):
                if path_self == symlink_target:
                    return fake_stat
                return real_lstat(path_self)

            with patch.object(Path, "lstat", fake_lstat_fn):
                with self.assertRaisesRegex(ValueError, "link or junction"):
                    export_merged_manuscript(self.project, mode="committed", filename="linked.md")
        else:
            with self.assertRaisesRegex(ValueError, "link or junction"):
                export_merged_manuscript(self.project, mode="committed", filename="linked.md")
        self.assertEqual(outside.read_bytes(), b"untouched")

    def test_mcp_entrypoints_discovery_and_legacy_client_isolation(self):
        # Legacy non-UI client stays isolated.
        self.rpc("initialize", {"protocolVersion": "2024-11-05"})
        legacy_tools = {t["name"] for t in self.rpc("tools/list")["tools"]}
        self.assertNotIn("open_manuscript_preview", legacy_tools)
        self.assertEqual([r["uri"] for r in self.rpc("resources/list")["resources"]], [APP_URI])

        # Antigravity UI host receives the side-pane tool and static CSP HTML resource.
        self.rpc("initialize", {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Antigravity"}})
        tools = {t["name"]: t for t in self.rpc("tools/list")["tools"]}
        opener = tools["open_manuscript_preview"]
        self.assertEqual(opener["inputSchema"]["required"], [])
        self.assertEqual(opener["_meta"]["ui"]["resourceUri"], MANUSCRIPT_APP_URI)
        self.assertEqual(
            [ep["type"] for ep in opener["_meta"]["com.google.antigravity/ui"]["entrypoints"]],
            ["aux_pane", "global"],
        )
        self.assertIn(MANUSCRIPT_APP_URI, {r["uri"] for r in self.rpc("resources/list")["resources"]})
        app_doc, = self.rpc("resources/read", {"uri": MANUSCRIPT_APP_URI})["contents"]
        self.assertEqual(app_doc["mimeType"], APP_MIME)
        self.assertIn("app_read_manuscript_preview", app_doc["text"])
        self.assertIn("app_export_manuscript_preview", app_doc["text"])

        # Register a thread referencing the paper workdir so auto-discovery finds it on empty {}.
        self.store.create_thread(title="KMC 改稿", workdir=str(self.project))
        projects = discover_paper_projects(self.store)
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["workdir"], str(self.project))

        opened = self.call_tool("open_manuscript_preview")
        self.assertEqual(opened["preview"]["workdir"], str(self.project))
        self.assertEqual(opened["preview"]["mode"], "committed")
        self.assertEqual(opened["preview"]["summary"]["committed_sections"], 2)

        exported = self.call_tool("app_export_manuscript_preview", workdir=str(self.project), mode="committed")
        self.assertTrue(exported["ok"])
        self.assertEqual(exported["relative_path"], "exports/committed_merged.md")


if __name__ == "__main__":
    unittest.main()
