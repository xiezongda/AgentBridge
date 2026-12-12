"""Phase 1: inspect local Antigravity JSONL pairs offline. Never import chat data."""

import argparse
from collections import Counter
from datetime import datetime
from itertools import zip_longest
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import url2pathname
from uuid import UUID

HOSTS = {"antigravity": "桌面端", "antigravity-cli": "CLI"}
SHORT, FULL = "transcript.jsonl", "transcript_full.jsonl"
IDENTITY = ("step_index", "created_at", "source", "type", "status")
USER, MODEL = "USER_INPUT", "PLANNER_RESPONSE"


def valid_row(row):
    if not isinstance(row, dict):
        return False
    step = row.get("step_index")
    if type(step) is not int or step < 0:
        return False
    if not all(isinstance(row.get(k), str) and row[k] for k in IDENTITY[1:]):
        return False
    try:
        datetime.fromisoformat(row["created_at"])
    except ValueError:
        return False
    if not isinstance(row.get("content", ""), str):
        return False
    for name, kind in (("truncated_fields", str), ("tool_calls", dict), ("media", dict)):
        values = row.get(name, [])
        if not isinstance(values, list) or not all(isinstance(item, kind) for item in values):
            return False
    return True


def read_rows(path, info):
    """Return physical lines, retaining positions after a parse failure."""
    rows = []
    if not path.is_file():
        info["issues"].append({"code": "missing_file", "file": path.name})
        return rows
    try:
        with path.open("rb") as stream:
            for line_no, raw in enumerate(stream, 1):
                try:
                    obj = json.loads(raw.decode("utf-8-sig" if line_no == 1 else "utf-8"))
                    if not valid_row(obj):
                        raise ValueError
                    rows.append(obj)
                except (ValueError, RecursionError):
                    rows.append(None)
                    info["issues"].append({"code": "invalid_line", "file": path.name, "line": line_no})
        if not rows:
            info["issues"].append({"code": "empty_file", "file": path.name})
        elif not raw.endswith(b"\n"):
            info["issues"].append({"code": "no_final_newline", "file": path.name})
    except OSError:
        info["issues"].append({"code": "read_error", "file": path.name})
    return rows


def media_status(uri, folder):
    """Check existence only for files inside this conversation. Never fetch URLs."""
    if not isinstance(uri, str) or not uri.strip():
        return "skipped_media"
    try:
        parsed = urlsplit(uri)
        if parsed.scheme == "file" and parsed.netloc.lower() in ("", "localhost"):
            uri = url2pathname(parsed.path)
        elif parsed.scheme and not (os.name == "nt" and re.match(r"^[a-zA-Z]:[\\/]", uri)):
            return "skipped_media"
        if uri.startswith(("//", "\\\\")):
            return "skipped_media"
        item = Path(uri)
        if not item.is_absolute():
            return "skipped_media"
        folder = folder.resolve()
        if not item.resolve().is_relative_to(folder):
            return "skipped_media"
        return "found_media" if item.is_file() else "missing_media"
    except (OSError, ValueError, RuntimeError):
        return "skipped_media"


def confirms_clip(short, full):
    """Match both retained edges and the omitted UTF-8 byte count, including newlines."""
    for mark in re.finditer(r"\n<truncated ([0-9]+) bytes>\n", short):
        left, right = short[:mark.start()], short[mark.end():]
        if not full.startswith(left) or not full.endswith(right) or len(left) + len(right) > len(full):
            continue
        gap = full[len(left):len(full) - len(right)]
        if str(len(gap.encode("utf-8"))) == mark[1]:
            return True
    return False


def compare(short, full, counts, issues):
    for line, (a, b) in enumerate(zip_longest(short, full), 1):
        if a and a.get("truncated_fields"):
            counts["short_clips"] += 1
            if "content" in a["truncated_fields"] and a["type"] in (USER, MODEL):
                counts["short_user_clips" if a["type"] == USER else "short_model_clips"] += 1
        if b and b.get("truncated_fields"):
            counts["full_clips"] += 1
            issues.append({"code": "full_clipped", "line": line})
        if not short or not full:
            continue
        if not a or not b or any(a[k] != b[k] for k in IDENTITY):
            counts["pair_mismatches"] += 1
            issues.append({"code": "identity_mismatch", "line": line})
            continue
        counts["aligned"] += 1
        if "content" in a.get("truncated_fields", []):
            counts["short_content_clips"] += 1
            if confirms_clip(a.get("content", ""), b.get("content", "")):
                counts["confirmed_clips"] += 1
                if a["type"] in (USER, MODEL):
                    counts["confirmed_dialogue"] += 1
            else:
                issues.append({"code": "unconfirmed_clip", "line": line})
        elif a.get("content") != b.get("content"):
            counts["unmarked_changes"] += 1
            issues.append({"code": "unmarked_content_change", "line": line})
        if [t.get("name") for t in a.get("tool_calls", [])] != [t.get("name") for t in b.get("tool_calls", [])]:
            issues.append({"code": "tool_mismatch", "line": line})


def inspect_rows(rows, folder, counts, issues):
    steps = set()
    last_step = last_time = None
    pending = None
    answered = False
    counts["rows"] = len(rows)
    for line, r in enumerate(rows, 1):
        if r is None:
            counts["invalid_lines"] += 1
            continue
        number = r["step_index"]
        if number in steps:
            counts["duplicate_steps"] += 1
            issues.append({"code": "duplicate_step", "line": line, "step": number})
        steps.add(number)
        if last_step is not None and number < last_step:
            counts["backwards"] += 1
            issues.append({"code": "backwards", "line": line, "step": number})
        last_step = number
        timestamp = datetime.fromisoformat(r["created_at"])
        if last_time is not None and (timestamp.tzinfo is None) == (last_time.tzinfo is None) and timestamp < last_time:
            counts["time_reversals"] += 1
            issues.append({"code": "time_reversal", "line": line})
        last_time = timestamp
        text = bool(r.get("content", "").strip())
        if r["type"] == USER:
            if pending and not answered:
                counts["unanswered"] += 1
                issues.append({"code": "no_reply_before_next_input", "line": pending})
            pending, answered = line, False
            counts["users"] += 1
            if not text:
                counts["empty_users"] += 1
                issues.append({"code": "empty_input", "line": line})
        if r["type"] == MODEL and r["status"] == "DONE" and text:
            counts["model_texts"] += 1
            if pending and not answered:
                counts["answered"] += 1
                answered = True
        counts["tool_calls"] += len(r.get("tool_calls", []))
        counts["error_events"] += int(r["status"] in ("ERROR", "INVALID") or r["type"] == "ERROR_MESSAGE")
        for entry in r.get("media", []):
            status = media_status(entry.get("uri"), folder)
            counts[status] += 1
            if status != "found_media":
                issues.append({"code": status, "line": line})
    if pending and not answered:
        counts["unanswered"] += 1
        counts["unanswered_tail"] += 1
        issues.append({"code": "no_reply_at_end", "line": pending})
    if pending is None and steps:
        issues.append({"code": "no_explicit_input"})
    previous = -1
    for step in sorted(steps):
        if step > previous + 1:
            counts["missing_steps"] += step - previous - 1
            issues.append({"code": "step_gap", "start": previous + 1, "end": step - 1})
        previous = step


def signature(files):
    values = []
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            values.append(None)
        else:
            values.append((stat.st_size, stat.st_mtime_ns))
    return values


def audit(root: Path):
    files = []
    for host in HOSTS:
        base = root / host
        brain = base / "brain"
        db_ids = {p.stem for p in (base / "conversations").glob("*.db") if p.is_file()}
        ids = set(db_ids)
        for folder in brain.glob("*"):
            if not folder.is_dir():
                continue
            try:
                UUID(folder.name)
            except ValueError:
                if not (folder / ".system_generated" / "logs").is_dir():
                    continue
            ids.add(folder.name)
        for key in sorted(ids):
            folder = brain / key
            paths = [folder / ".system_generated" / "logs" / name for name in (SHORT, FULL)]
            counts, issues = Counter(), []
            info = {"id": key, "host": host, "counts": counts, "issues": issues}
            files.append(info)
            before = signature(paths)
            if key not in db_ids:
                issues.append({"code": "no_db_name_match"})
            short, full = (read_rows(p, info) for p in paths)
            counts.update(short_rows=len(short), full_rows=len(full), db_name_match=int(key in db_ids),
                          short_invalid=sum(v is None for v in short), full_invalid=sum(v is None for v in full))
            info["source"] = FULL if full else SHORT if short else None
            compare(short, full, counts, issues)
            inspect_rows(full or short, folder, counts, issues)
            if before != signature(paths):
                issues.append({"code": "source_changed"})
    return {"checked_at": datetime.now().astimezone().isoformat(timespec="seconds"), "files": files}


def summarize(files):
    result = Counter()
    for item in files:
        c = item["counts"]
        result.update(c)
        result["files"] += 1
        result["paired_files"] += int(bool(c["short_rows"] and c["full_rows"]))
        result["short_text_files"] += int(bool(c["short_user_clips"] + c["short_model_clips"]))
        result["no_user_files"] += int(not c["users"] and c["rows"] > c["invalid_lines"])
        result["no_reply_files"] += int(bool(c["unanswered"]))
        result["gap_files"] += int(bool(c["missing_steps"]))
        result["changed_files"] += int(any(i["code"] == "source_changed" for i in item["issues"]))
    return result


def report(data):
    files = data["files"]
    total = summarize(files)
    cols = [summarize([f for f in files if f["host"] == h]) for h in HOSTS] + [total]
    lines = ["# Antigravity 对话日志核验 · 第一阶段", "", "本地核验时间 " + data["checked_at"], "",
             f"查到 {total['files']} 个会话标识，{total['paired_files']} 组有两份非空日志。"
             f"常规版中有 {total['short_text_files']} 份标注了用户或模型正文截断。"
             f"其中 {total['short_user_clips'] + total['short_model_clips']} 条用户或模型正文标有截断，"
             f"{total['confirmed_dialogue']} 条与扩展版的首尾文字和标注的省略字节数相符。"
             f"扩展版本身有 {total['full_clips']} 行带截断标记。", "",
             f"按日志原始行序，{total['users']} 条用户输入中有 {total['answered']} 条随后出现已完成的模型文本。"
             f"另有 {total['unanswered']} 条在下一次输入或文件结束前未见这类文本，其中 {total['unanswered_tail']} 条在文件末尾。"
             "未见回复可能与追加指令、工具执行、报错或中止有关，不能直接推断消息丢失。", "",
             "## 两版日志对照", "", "| 检查项 | 桌面端 | CLI | 合计 |", "|---|---:|---:|---:|"]
    for key, label in (
        ("files", "会话标识"), ("db_name_match", "有同名 .db"), ("paired_files", "两版均非空"),
        ("short_rows", "常规版行数"), ("full_rows", "扩展版行数"), ("short_invalid", "常规版无效行"),
        ("full_invalid", "扩展版无效行"), ("aligned", "同一行事件身份一致"), ("pair_mismatches", "未对齐行"),
        ("short_text_files", "常规版用户或模型正文标有截断的会话"),
        ("short_user_clips", "常规版用户正文截断行"), ("short_model_clips", "常规版模型正文截断行"),
        ("confirmed_dialogue", "其中首尾和省略字节数核对一致的行"),
        ("short_content_clips", "含系统和工具事件的全部 content 截断行"),
        ("confirmed_clips", "全部 content 截断行中核对一致的行"), ("unmarked_changes", "无截断标记却正文不同"),
        ("full_clips", "扩展版任一字段标注截断的行"), ("changed_files", "读取期间文件变化"),
        ("users", "用户输入"), ("empty_users", "无文本输入"), ("model_texts", "已完成且非空的模型文本"),
        ("answered", "后续有模型文本的输入"), ("unanswered", "未见对应模型文本的输入"),
        ("no_reply_files", "含未见回复输入的会话"), ("no_user_files", "无显式用户输入的会话"),
        ("gap_files", "步号有空缺的会话"), ("missing_steps", "缺少的步号"), ("backwards", "相邻步号回退"),
        ("duplicate_steps", "重复步号的额外行"), ("time_reversals", "相邻时间回退"),
        ("tool_calls", "工具调用记录"), ("error_events", "错误或无效状态事件"),
        ("found_media", "本地可定位的附件引用"), ("missing_media", "本地未找到的附件引用"),
        ("skipped_media", "未检查的外部或无效附件引用"),
    ):
        lines.append("| " + label + " | " + " | ".join(str(s[key]) for s in cols) + " |")
    lines += ["", "## 如何理解结果", "",
              "- 常规版为 transcript.jsonl，扩展版为 transcript_full.jsonl。按相同行号核对步号、时间、来源、事件类型和状态。仅核对同名数据库文件是否存在，未读取数据库正文。两版来自同一来源，不能证明与客户端全部历史逐字一致。",
              "- 对常规版中 content 字段的截断标记，检查扩展版是否保留相同的开头和结尾，并按 UTF-8 逐条计算中间补入的字节数。工具参数、内部推理及媒体内容不参与正文比对。",
              "- 后半部分优先统计扩展版，扩展版为空或缺失才用常规版。每条 USER_INPUT 到下一条输入前，有至少一条状态为 DONE、正文非空的 PLANNER_RESPONSE 就算有回应。中间进度也可能符合，不代表最终任务成功。工具调用本身不算回答。",
              "- 步号按每份文件从 0 到最大值检查空缺，乱序补齐不算缺失。重复步号保留原始行。附件只核查会话目录内本地文件是否存在，不读取内容。错误事件不是解析错误。",
              "- 后续宜先采用对齐且没有截断标记的扩展版。对缺号、回退和无对应回复的区间保留原行序，暂不合并或推测补全。无显式用户输入的记录单独留存。", "",
              "## 需要复核的位置", "",
              "行号从 1 开始，步号从 0 开始。行号默认对应首选日志。表中列出异常或需人工判断的情况，完整会话标识及统计见 audit.json。", "",
              "| 来源 | 会话标识 | 情况 | 位置 |", "|---|---|---|---|"]
    labels = {"unconfirmed_clip": "截断标记与扩展版未核实", "step_gap": "步号未出现", "duplicate_step": "步号重复", "backwards": "步号回退",
              "no_explicit_input": "无显式用户输入", "time_reversal": "时间回退",
              "no_reply_before_next_input": "下一条输入前未见回复", "no_reply_at_end": "文件末尾未见回复",
              "source_changed": "源文件变化，需要重查", "invalid_line": "解析或结构异常",
              "missing_file": "缺文件", "empty_file": "空文件", "identity_mismatch": "事件未对齐",
              "full_clipped": "扩展版截断", "missing_media": "附件未找到", "skipped_media": "附件未核验",
              "unmarked_content_change": "正文差异未标注", "no_db_name_match": "无同名数据库",
              "read_error": "读取异常", "no_final_newline": "缺末尾换行", "empty_input": "无文本输入",
              "tool_mismatch": "工具名或次序不同"}
    for item in files:
        grouped = {}
        for issue in item["issues"]:
            pos = ("步号 " + str(issue["start"]) + (("–" + str(issue["end"])) if issue["start"] != issue["end"] else "")) if "start" in issue else (
                "行 " + str(issue["line"]) if "line" in issue else "")
            grouped.setdefault(issue["code"], []).append((issue.get("file", "") + " " + pos).strip() or "全文件")
        for code, positions in grouped.items():
            key = item["id"] if re.fullmatch(r"[0-9a-fA-F-]+", item["id"]) else "见本地 JSON"
            lines.append(f"| {HOSTS[item['host']]} | {key} | {labels[code]} | {'、'.join(positions)} |")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".gemini", help="Antigravity data root")
    parser.add_argument("--output", type=Path, required=True, help="New report directory outside the data root")
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    out = args.output.resolve()
    if out.is_relative_to(root):
        parser.error("Choose an output folder outside the source tree.")
    data = audit(root)
    if not data["files"]:
        parser.error("No Antigravity conversations found.")
    document = report(data)
    out.mkdir(parents=True, exist_ok=False)
    (out / "audit.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "第一阶段核验报告.md").write_text(document, encoding="utf-8")
    print(out)
    print(json.dumps(summarize(data["files"]), sort_keys=True))


if __name__ == "__main__":
    main()
