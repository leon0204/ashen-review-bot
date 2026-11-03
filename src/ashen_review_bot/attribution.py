"""Attribute changed finding lines using Git evidence and confirmed identities."""
import hashlib
import json
from pathlib import PurePosixPath
import re
import time
import tomllib

from .lark import Lark
from .process import ProcessFailure
from .review import git, Reviewer


def attribution_path(config, job):
    directory = config.data_dir / "attributions"
    directory.mkdir(exist_ok=True, mode=0o700)
    key = hashlib.sha256(f"{job['message_id']}:{job['attempts']}".encode()).hexdigest()
    return directory / f"{key}.json"


def result_key(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def load_attribution(config, job, result):
    path = attribution_path(config, job)
    if path.exists():
        value = json.loads(path.read_text())
        if value.get("result_key") == result_key(result) and value.get("head_sha") == result["head_sha"]:
            return value


def findings_from(result):
    findings = list(result.get("findings", []))
    # Legacy reviews had Markdown only. Accept explicit finding headings, not summary prose.
    pattern = r"^[\s#*\-]*\[(P[0-3])\](?:\[[^\]\n]+\])?\s*(.*?)\s*[*]*\s*[—–-]\s*`([^`\n]+):(\d+)(?:[-–](\d+))?`"
    for match in re.finditer(pattern, result["report"], re.MULTILINE):
        if "作者已解决" in match[0]:
            continue
        severity, title, path, start, end = match.groups()
        findings.append({"severity": severity, "title": title.strip("* "), "path": path,
                         "start_line": int(start), "end_line": int(end or start)})
    unique = {}
    for finding in findings:
        key = (finding["severity"], finding["path"], finding["start_line"])
        unique.setdefault(key, finding)
    return list(unique.values())[:50]


def load_identity_records(path):
    if path is None or not path.exists():
        return []
    records = tomllib.loads(path.read_text()).get("people", [])
    for record in records:
        uid = record.get("lark_open_id", "")
        username = record.get("cnb_username", "")
        if uid and not re.fullmatch(r"ou_[A-Za-z0-9]+", uid):
            raise ProcessFailure("成员映射中飞书 ID 不合法")
        if username and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", username) or username.lower() in ("all", "everyone")):
            raise ProcessFailure("成员映射中 CNB 用户名不合法")
    return records


def load_identities(path):
    identities = {}
    for record in load_identity_records(path):
        for email in record.get("git_emails", []):
            key = email.strip().lower()
            if key in identities and identities[key] != record:
                raise ProcessFailure("同一 Git 邮箱对应多名成员，停止自动 @")
            identities[key] = record
    return identities


def changed_lines(diff):
    lines = set()
    for start, count in re.findall(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE):
        lines.update(range(int(start), int(start) + (int(count) if count else 1)))
    return lines


def blame_records(text):
    rows, record = [], None
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{40}) (\d+) (\d+)(?: \d+)?", line)
        if match:
            record = {"commit": match[1], "line": int(match[3])}
        elif record is not None and line.startswith("author "):
            record["author_name"] = line[7:]
        elif record is not None and line.startswith("author-mail "):
            record["author_email"] = line[12:].strip("<>")
        elif record is not None and line.startswith("\t"):
            rows.append(record)
            record = None
    return rows


class RiskAttributor:
    def __init__(self, config, lark=None):
        self.config = config
        self.lark = lark or Lark(config)

    async def run(self, job, result):
        cached = load_attribution(self.config, job, result)
        if cached is not None:
            return cached
        data = {"head_sha": result["head_sha"], "result_key": result_key(result), "findings": [], "created": time.time()}
        findings = findings_from(result)
        if findings:
            run = Reviewer(self.config).run_path(job)
            packet = json.loads((run / "packet.json").read_text())
            repo = run / "repo"
            if packet["pull"]["head"]["sha"] != result["head_sha"] or packet["pull"]["base"]["sha"] != result["base_sha"]:
                raise ProcessFailure("风险归因版本与报告不一致")
            commits = set((await git(repo, "rev-list", f"{packet['merge_base']}..{result['head_sha']}")).splitlines())
            try:
                identities = load_identities(self.config.identity_map)
                identity_error = None
            except Exception as exc:
                identities = {}
                identity_error = str(exc) if isinstance(exc, ProcessFailure) else "暂时无法核验成员映射"
            try:
                members = await self.lark.members()
            except Exception:
                members = {}
                identity_error = identity_error or "暂时无法核验群成员，未自动 @"
            diff_cache = {}
            for finding in findings:
                entry = {**finding, "authors": []}
                try:
                    path = PurePosixPath(finding["path"])
                    start, end = finding["start_line"], finding["end_line"]
                    if (path.is_absolute() or ".." in path.parts or any(ord(ch) < 32 for ch in str(path))
                            or str(path) not in packet["changed_files"] or start < 1 or end < start or end - start >= 100):
                        raise ProcessFailure("风险位置不是有效的本次变更范围，未自动归因")
                    if str(path) not in diff_cache:
                        diff_cache[str(path)] = changed_lines(await git(repo, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--unified=0", packet["merge_base"], result["head_sha"], "--", str(path)))
                    touched = set(range(start, end + 1)) & diff_cache[str(path)]
                    if not touched:
                        raise ProcessFailure("定位行不是本 PR 新增或修改的行，未指认提交者")
                    blamed = blame_records(await git(repo, "--literal-pathspecs", "blame", "--line-porcelain", "-L", f"{start},{end}", result["head_sha"], "--", str(path)))
                    seen = set()
                    for author in blamed:
                        if author["line"] not in touched or author["commit"] not in commits:
                            continue
                        key = (author["commit"], author.get("author_email", "").lower())
                        if key in seen:
                            continue
                        seen.add(key)
                        identity = identities.get(key[1], {})
                        author["display_name"] = identity.get("name") or author.get("author_name", "未知")
                        if identity.get("cnb_username"):
                            author["cnb_username"] = identity["cnb_username"]
                        if identity.get("lark_open_id") in members:
                            author["lark_open_id"] = identity["lark_open_id"]
                            author["display_name"] = members[identity["lark_open_id"]]
                        else:
                            author["unresolved"] = identity_error or "飞书身份尚未确认，或成员不在目标群中"
                        entry["authors"].append(author)
                    if not entry["authors"]:
                        raise ProcessFailure("未找到属于本次 PR 的定位行提交，未自动归因")
                except Exception as exc:
                    entry["unresolved"] = str(exc) if isinstance(exc, ProcessFailure) else "Git 归因暂不可用"
                data["findings"].append(entry)
        path = attribution_path(self.config, job)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False))
        temporary.replace(path)
        return data


def group_alert(job, data):
    rows = [[{"tag": "text", "text": f"阿审：PR #{job['number']} 风险提醒。以下为相关代码提交记录，请协助核对和处理；不等同于认定责任人。"}]]
    mentioned = set()
    for finding in data["findings"]:
        rows.append([{"tag": "text", "text": f"[{finding['severity']}] {finding['title']}\n{finding['path']}:{finding['start_line']}"}])
        for author in finding["authors"]:
            row = [{"tag": "text", "text": "相关代码提交者："}]
            uid = author.get("lark_open_id")
            if uid and uid not in mentioned:
                row.append({"tag": "at", "user_id": uid})
                mentioned.add(uid)
            else:
                row.append({"tag": "text", "text": author["display_name"]})
            row.append({"tag": "text", "text": f"；提交 {author['commit'][:12]}" + ("；" + author["unresolved"] if author.get("unresolved") else "")})
            rows.append(row)
        if finding.get("unresolved"):
            rows.append([{"tag": "text", "text": finding["unresolved"]}])
    rows.append([{"tag": "text", "text": job["url"]}])
    return {"verified_user_ids": sorted(mentioned), "content": rows}


def pr_attribution(data):
    if not data or not data.get("findings"):
        return ""
    lines = ["## 风险相关代码提交者", "以下依据本次 PR 修改行的 Git 记录定位，请协助核对；提交记录不等同于责任认定。"]
    for finding in data["findings"]:
        # Do not let model titles or Git names introduce arbitrary mentions.
        title = finding["title"].replace("@", "＠").replace("\n", " ")
        location = f"{finding['path']}:{finding['start_line']}".replace("`", "").replace("@", "＠")
        lines.append(f"\n[{finding['severity']}] {title} — `{location}`")
        for author in finding["authors"]:
            who = "@" + author["cnb_username"] if author.get("cnb_username") else author["display_name"].replace("@", "＠") + "（CNB 账号未确认）"
            lines.append(f"\n相关代码提交者：{who}；提交 `{author['commit'][:12]}`。")
        if finding.get("unresolved"):
            lines.append("\n" + finding["unresolved"])
    return "\n".join(lines)
