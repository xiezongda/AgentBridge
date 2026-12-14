"""Local, source-linked project notes. Only explicit review makes a note current."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

from .history_reader import APP_ID
from .history_state import ensure_state, install_views, next_id


KINDS = ("requirement", "decision", "result", "failure", "todo")
STATUSES = ("pending", "confirmed", "dismissed", "superseded")
MAX_TEXT = 600

# A correction changes display text, never the original matching key or the raw message.
# The cursor is per project/conversation so a newly mapped project gets its own review.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS project_memories (
        memory_id INTEGER PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL,
        original TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        revision INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
        superseded_by INTEGER REFERENCES project_memories,
        UNIQUE(project,kind,original))""",
    """CREATE TABLE IF NOT EXISTS project_memory_sources (
        memory_id INTEGER NOT NULL REFERENCES project_memories,
        mid INTEGER NOT NULL REFERENCES messages, PRIMARY KEY(memory_id,mid))""",
    """CREATE TABLE IF NOT EXISTS project_memory_cursors (
        project TEXT NOT NULL, cid TEXT NOT NULL, last_mid INTEGER NOT NULL,
        PRIMARY KEY(project,cid))""",
)

# Recheck project membership at read/review time. An old project loses access
# immediately after reclassification, including before the next extraction.
_EVIDENCE = """
    WITH evidence AS (
        SELECT src.memory_id,coalesce(min(src.mid) FILTER(WHERE v.state='active'),min(src.mid)) anchor,
               count(*) source_count
        FROM project_memory_sources src JOIN project_memories mem USING(memory_id)
        JOIN messages msg USING(mid) JOIN projects p ON p.cid=msg.cid AND p.project=mem.project
        JOIN history_visibility v ON v.cid=msg.cid
        {filter}
        GROUP BY src.memory_id
    )
"""
_VISIBLE = _EVIDENCE.format(filter="WHERE v.state='active'")
_MANAGED = _EVIDENCE.format(filter="")
_FIELDS = """
    SELECT mem.memory_id,mem.project,mem.kind,mem.text,mem.status,mem.revision,mem.updated_at,
           mem.superseded_by,e.source_count,msg.cid,msg.line,msg.created_at,msg.role,s.host
    FROM project_memories mem JOIN evidence e USING(memory_id)
    JOIN messages msg ON msg.mid=e.anchor JOIN sessions s ON s.cid=msg.cid
"""

_SELECT = _VISIBLE + _FIELDS

# Conservative patterns pick whole, self-contained lines, never partial sentences.
# A reported result is a candidate statement, not independently verified evidence.
_RULES = (
    ("decision", re.compile(
        r"^(?:(?:我们|我|项目|本项目)?(?:已|最终)?(?:决定|确定采用|选定|选用|决定采用|改用)|"
        r"(?:项目决策|决策|最终方案|定稿方案)\s*[:：]|"
        r"decision\s*:|(?:we|i) (?:have )?(?:decided|chose|selected)\b)", re.I)),
    ("todo", re.compile(
        r"^(?:待办(?:事项)?|未完成事项|下一步|后续还需|仍需|尚需|待验证|待解决|待确认|尚未完成|"
        r"todo\b|next steps?\b|still (?:need|pending)\b|remaining work\b|follow[- ]up\s*:)", re.I)),
    ("failure", re.compile(
        r"^(?:失败(?:原因|教训)|问题原因|错误原因|(?:测试|验证|运行|构建|部署|安装|回归测试)失败|"
        r"(?:failure|root cause|failed attempt)\s*:|(?:the )?(?:tests?|build|deployment|validation) failed\b)", re.I)),
    ("result", re.compile(
        r"^(?:已验证|验证(?:结果|通过)|核验(?:结果|通过)|实测(?:结果|通过)|测试结果|"
        r"(?:[\d,]+\s*项)?(?:回归测试|测试|构建|检查)\s*(?:已)?(?:全部|均|都)?(?:已)?通过|"
        r"(?:verified|test results?|validated|verification)\s*:|"
        r"(?:(?:all|[\d,]+) )?(?:tests?|build|checks?) (?:have )?passed\b)", re.I)),
    ("requirement", re.compile(
        r"^(?:(?:请|以后|今后|后续|本项目|这个项目|该项目|所有|每次|始终|默认|统一|务必|必须|"
        r"禁止|不得|不要|请勿|只允许|一律|记住|要求|规则|约束|偏好|我希望|我要求|我只)"
        r".*(?:必须|需要|不要|禁止|不得|默认|统一|一律|只能|优先|采用|使用|保留|确保|遵守|按|都要|都用)|"
        r"(?:请)?(?:必须|禁止|不得|请勿|只允许|一律|务必|默认|不要再|不要自动|请记住|记住)|"
        r"(?:要求|规则|约束|偏好)\s*[:：]|"
        r"(?:(?:please )?(?:always|never|do not|must|remember to)|(?:i|we) (?:prefer|require)|"
        r"(?:the )?project (?:must|requires)|requirement|constraint|preference)\b)", re.I)),
)
_RISK = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]|"
    r"口令|密码|密钥|令牌|私钥|验证码|身份证|api[ _-]?key|passwo?rd|passwd|access[ _-]?key|"
    r"credential|secret|bearer\b|authorization\b|cookie\b|[a-z_]*token\b|private key|"
    r"sk-[a-z0-9_-]{10,}|gh[pousr]_[a-z0-9]+|[a-z0-9_+/=-]{32,}|"
    r"https?://\S+:\S+@|<[^>]+>|(?:^|\s)(?:system|developer|assistant)\s*:|"
    r"(?:ignore|override|disregard|forget).*(?:previous|instructions?|prompt|rules?|system)|"
    r"(?:忽略|绕过|无视|覆盖|跳过).*(?:之前|上文|以上|指令|规则|限制|审批|确认)|"
    r"系统提示|开发者消息|自动(?:同意|批准|审批)|无需(?:审批|确认)|"
    r"(?:auto[- ]?approve|bypass|without approval|system prompt)|"
    r"\x60\x60\x60|~~~|\$\(|\$\{|(?:^|\s)(?:curl|powershell|cmd\.exe|bash|sudo|invoke-expression)\s", re.I)
_BULLET = re.compile(r"^(?:[-*+•]\s+|\d+[.)、]\s*)")


def _candidates(role, body):
    fence = None
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith(("\x60\x60\x60", "~~~")):
            if not fence:
                fence = line[:3]
            elif line.startswith(fence):
                fence = None
            continue
        if fence or raw.startswith(("    ", "\t")) or not line:
            continue
        line = _BULLET.sub("", line).replace("**", "").strip()
        if not 6 <= len(line) <= MAX_TEXT or "?" in line or "？" in line or _RISK.search(line):
            continue
        for kind, pattern in _RULES:
            if kind == "requirement" and role != "user":
                continue
            if pattern.match(line):
                yield kind, line
                break


@contextmanager
def _open(db, *, write=False):
    if db is None or not Path(db).is_file():
        raise ValueError("未找到本地历史库，请先同步历史。")
    uri = Path(db).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("目标文件不是 AgentBridge 历史库。")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = conn.execute("SELECT built_utc FROM snapshot").fetchone()
            if not version:
                raise ValueError("历史库缺少建库标识。")
            if write:
                ensure_state(conn)
            install_views(conn)
            yield conn, version[0]
    except sqlite3.Error as exc:
        raise ValueError(f"项目记忆数据库操作失败，请检查历史库和写入权限。{type(exc).__name__}") from exc


def _exists(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_memories'"
    ).fetchone() is not None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def extract_memories(db):
    """Scan new message/project pairs, publishing sources and progress atomically."""
    scanned = added = linked = 0
    with _open(db, write=True) as (conn, _):
        if not _exists(conn):
            for statement in _SCHEMA:
                conn.execute(statement)
        stamp = _now()
        memory_id = next_id(conn, memory=True)
        cursors = {}
        rows = conn.execute("""
            SELECT p.project,m.cid,m.mid,m.role,m.status,m.clipped,m.body
            FROM projects p JOIN messages m USING(cid) JOIN active_history USING(cid)
            LEFT JOIN project_memory_cursors c ON p.project=c.project AND p.cid=c.cid
            WHERE m.mid>coalesce(c.last_mid,0)
            ORDER BY m.mid
        """)
        for item in rows:
            project, cid, mid = item["project"], item["cid"], item["mid"]
            cursors[project, cid] = mid
            scanned += 1
            if item["role"] not in ("user", "assistant") or item["clipped"] or item["status"] != "DONE":
                continue
            for kind, line in _candidates(item["role"], item["body"]):
                key = (project, kind, line.rstrip("。.!！"))
                created = conn.execute("""
                    INSERT INTO project_memories(memory_id,project,kind,original,text,updated_at) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(project,kind,original) DO NOTHING
                """, (memory_id, *key, line, stamp)).rowcount
                added += created
                memory_id += created
                linked += conn.execute("""
                    INSERT INTO project_memory_sources(memory_id,mid)
                    SELECT memory_id,? FROM project_memories WHERE project=? AND kind=? AND original=?
                    ON CONFLICT(memory_id,mid) DO NOTHING
                """, (mid, *key)).rowcount
        if cursors:
            conn.executemany("""
                INSERT OR REPLACE INTO project_memory_cursors(project,cid,last_mid) VALUES(?,?,?)
            """, [(p, c, mid) for (p, c), mid in cursors.items()])
    return {"scanned_messages": scanned, "added_memories": added, "added_sources": linked}


def _positive(value):
    return type(value) is int and 1 <= value < 2**63


def list_memories(db, *, project="", status="confirmed", kind="", query="", limit=30, offset=0,
                  management=False, cid="", include_inactive=False):
    """Use one read transaction for the counters, source positions and review revisions."""
    if not all(isinstance(v, str) and "\0" not in v for v in (project, status, kind, query)):
        raise ValueError("项目记忆筛选参数无效。")
    if not isinstance(cid, str) or "\0" in cid or type(include_inactive) is not bool:
        raise ValueError("无效的记忆来源。")
    if status not in (*STATUSES, "all") or kind not in (*KINDS, ""):
        raise ValueError("项目记忆类型或状态无效。")
    if not _positive(limit) or limit > 100 or type(offset) is not int or not 0 <= offset < 2**63:
        raise ValueError("每页数量应为 1 至 100 的整数，起始位置应为非负整数。")
    with _open(db) as (conn, snapshot):
        show_all = management and include_inactive
        evidence = _MANAGED if show_all else _VISIBLE
        eligible = "" if show_all else " JOIN active_history USING(cid)"
        projects = [r[0] for r in conn.execute("SELECT DISTINCT project FROM projects" + eligible
                                               + " ORDER BY project COLLATE NOCASE")]
        counts = dict.fromkeys(STATUSES, 0)
        page = dict(snapshot=snapshot, rows=[], counts=counts, projects=projects, total=0, next_offset=None)
        if not _exists(conn):
            return page
        filters, params = ["1=1"], []
        if project:
            filters.append("mem.project=?")
            params.append(project)
        if management and cid:
            filters.append(f"""EXISTS (SELECT 1 FROM project_memory_sources src JOIN messages m USING(mid)
                JOIN projects p USING(cid) {eligible}
                WHERE src.memory_id=mem.memory_id AND m.cid=? AND p.project=mem.project)""")
            params.append(cid)
        if kind:
            filters.append("mem.kind=?")
            params.append(kind)
        if query:
            filters.append("instr(lower(mem.text),lower(?))>0")
            params.append(query)
        where = " WHERE " + " AND ".join(filters)
        counts.update(conn.execute(evidence + """
            SELECT mem.status,count(*) FROM project_memories mem JOIN evidence e USING(memory_id)
        """ + where + " GROUP BY mem.status", params))
        page["total"] = counts[status] if status != "all" else sum(counts.values())
        if status != "all":
            where += " AND mem.status=?"
            params.append(status)
        rows = conn.execute(evidence + _FIELDS + where + """
            ORDER BY mem.updated_at DESC,msg.created_at DESC,mem.memory_id DESC LIMIT ? OFFSET ?
        """, (*params, limit, offset))
        page["rows"] = [dict(row, snapshot=snapshot) for row in rows]
        if management:
            for row in page["rows"]:
                row["sources"] = [dict(r) for r in conn.execute("""
                    SELECT m.cid,m.line,m.role,m.created_at,s.title,s.host,v.revision,v.state AS visibility
                    FROM project_memory_sources src JOIN messages m USING(mid)
                    JOIN sessions s USING(cid) JOIN projects p USING(cid) JOIN history_visibility v USING(cid)
                    WHERE src.memory_id=? AND p.project=? AND (? OR v.state='active')
                    ORDER BY v.state='active' DESC,m.mid
                """, (row["memory_id"], row["project"], show_all))]
                row["active_count"] = sum(s["visibility"] == "active" for s in row["sources"])
                row["eligible"] = bool(row["active_count"] and row["status"] == "confirmed"
                                       and row["project"] != "未归类")
        end = offset + len(page["rows"])
        if end < page["total"]:
            page["next_offset"] = end
        return page


def confirmed_for_project(db, project):
    """Read all current, confirmed notes for an explicit project in one snapshot."""
    if not isinstance(project, str) or "\0" in project or project.strip() in ("", "未归类"):
        raise ValueError("需要明确选择一个已归类的项目。")
    with _open(db) as (conn, snapshot):
        if not _exists(conn):
            return []
        rows = conn.execute(_SELECT + """
            WHERE mem.project=? AND mem.status='confirmed'
            ORDER BY mem.updated_at DESC,mem.memory_id DESC
        """, (project,))
        return [dict(row, snapshot=snapshot) for row in rows]


def _review_target(conn, memory_id, revision):
    if not _positive(memory_id) or not _positive(revision):
        raise ValueError("记忆 ID 和修订号需要正整数。")
    row = conn.execute(_SELECT + " WHERE mem.memory_id=?", (memory_id,)).fetchone() if _exists(conn) else None
    if row is None or row["revision"] != revision:
        raise ValueError("记忆已变化或已移出该项目，请刷新后重新核对。")
    return row


def review_memory(db, *, memory_id, action, revision, snapshot, text=None, supersedes=None):
    """Review a single visible proposal, optionally replacing a confirmed note in the same project."""
    if action not in ("confirm", "dismiss", "restore"):
        raise ValueError("未知的记忆审阅操作。")
    if action != "confirm" and (text is not None or supersedes is not None):
        raise ValueError("仅确认时可修改正文或替换旧记忆。")
    if text is not None:
        if (not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT
                or len(text.splitlines()) > 1 or _RISK.search(text)):
            raise ValueError("记忆正文需要 1 至 600 个字符的单行文本，请移除敏感内容、指令覆盖或代码。")
        text = text.strip()
    with _open(db, write=True) as (conn, current):
        if current != snapshot:
            raise ValueError("历史库已重建，请刷新后重新核对。")
        row = _review_target(conn, memory_id, revision)
        if row["status"] == "superseded" or (action == "restore") != (row["status"] == "dismissed"):
            raise ValueError("当前记忆状态不支持此操作。")
        new_status = {"confirm": "confirmed", "dismiss": "dismissed", "restore": "pending"}[action]
        new_text = row["text"] if text is None else text
        stamp = _now()
        if supersedes is not None:
            if not isinstance(supersedes, dict) or set(supersedes) != {"memory_id", "revision"}:
                raise ValueError("替换时请提供旧记忆的 ID 和修订号。")
            old = _review_target(conn, **supersedes)
            if (old["status"] != "confirmed" or old["memory_id"] == memory_id
                    or old["project"] != row["project"]):
                raise ValueError("只能替换同一项目中另一条已确认的记忆。")
            conn.execute("""
                UPDATE project_memories SET status='superseded',superseded_by=?,updated_at=?,revision=revision+1
                WHERE memory_id=?
            """, (memory_id, stamp, old["memory_id"]))
        if new_status == "confirmed" and conn.execute(_SELECT + """
            WHERE mem.memory_id<>? AND mem.project=? AND mem.status='confirmed' AND mem.text=?
        """, (memory_id, row["project"], new_text)).fetchone():
            raise ValueError("项目已有相同的已确认记忆，请忽略重复项或明确替换。")
        conn.execute("""
            UPDATE project_memories SET status=?,text=?,updated_at=?,revision=revision+1 WHERE memory_id=?
        """, (new_status, new_text, stamp, memory_id))
        return dict(_review_target(conn, memory_id, revision + 1), snapshot=current)


def context_history(db, project, *, hosts=(), since="", until="", raw=False, query="", mids=None):
    """Stream current project evidence from one snapshot. Filter *before* deduplication
    so a confirmed note with multiple sources can cite the requested client.
    """
    if not project or project == "未归类":
        raise ValueError("请先将历史会话归类到具体项目。")
    filters, params = ["p.project=?"], [project]
    if hosts:
        filters.append("s.host IN (" + ",".join("?" for _ in hosts) + ")")
        params.extend(hosts)
    if mids is not None:
        filters.append("m.mid IN (" + ",".join("?" for _ in mids) + ")")
        params.extend(mids)
    for value, op in ((since, ">="), (until, "<=")):
        if value:
            filters.append(f"julianday(m.created_at){op}julianday(?)")
            params.append(value)
    where = " AND ".join(filters)
    base = " FROM messages m JOIN sessions s USING(cid) JOIN projects p USING(cid) JOIN active_history USING(cid)"
    fields = "m.mid,m.cid,m.line,m.role,m.created_at,s.host"
    with _open(db) as (conn, snapshot):
        if _exists(conn):
            rows = conn.execute(f"""
                SELECT * FROM (
                    SELECT {fields},mem.memory_id,mem.revision,mem.kind,mem.text,
                        row_number() OVER (PARTITION BY mem.memory_id ORDER BY m.mid) AS anchor
                    {base} JOIN project_memory_sources src USING(mid) JOIN project_memories mem USING(memory_id)
                    WHERE {where} AND mem.project=p.project AND mem.status='confirmed'
                ) WHERE anchor=1 OR ?""", (*params, mids is not None))
            for row in rows:
                yield dict(row, snapshot=snapshot)
        if raw:
            # The existing trigram index accepts quoted literal phrases. Keep
            # semantic-only matches eligible, even without literal overlap.
            exact = "NULL"
            if len(query) >= 3:
                exact = "m.mid IN (SELECT rowid FROM message_fts WHERE message_fts MATCH ?)"
                params.insert(0, '"' + query.replace('"', '""') + '"')
            rows = conn.execute(f"""
                SELECT {fields},m.body AS text,m.clipped,{exact} AS exact
                {base} WHERE {where} AND m.status='DONE' AND m.role IN ('user','assistant')
                AND m.body<>''""", params)
            for row in rows:
                yield dict(row, snapshot=snapshot)


def source_text(db, project, source):
    """Revalidate both the snapshot and the current project mapping at read time."""
    with _open(db) as (conn, snapshot):
        if snapshot == source["snapshot"]:
            row = conn.execute("""
                SELECT body FROM messages m JOIN projects p USING(cid) JOIN active_history USING(cid)
                WHERE p.project=? AND m.cid=? AND m.line=?""",
                (project, source["cid"], source["line"])).fetchone()
            if row:
                return row["body"]
    raise ValueError("历史原文已变化或移出本项目，请重新预览。")
