#!/usr/bin/env python3
"""trail: export only the agent's own edits from a session, never the live files.

  python trail.py --messages 1          # the work since the previous message
  python trail.py --messages 3          # the last 3 messages and their work
  python trail.py --whole-session
  python trail.py --list-messages       # find a boundary for --request-id

Writes before/after copies, agent-only.diff, comparisons.json, prompts.md,
transcript.md and index.html into one timestamped folder, then opens the page.

Sessions it reads, found from the environment when --session is left out:
  Claude Code  the transcript named by CLAUDE_CODE_SESSION_ID, or --session <file.jsonl>
  Copilot CLI  the folder named by COPILOT_AGENT_SESSION_ID, or --session <session folder>
A harness started from inside the other inherits both variables, so when both
resolve, the transcript written most recently is the one running this.

Every change is rebuilt from recorded evidence: the file as it was before each
edit plus the patch the tool applied. A change it can't prove is left out and
reported, and the run exits 2 (partial) instead of 0.

Unreal assets an MCP tool saved (Aethyr lists them as saved_packages in each
result, with the hash and path of the file before and after) are staged for a
Blueprint diff in <output>/bp, checked against their hashes, and bp_read.py
reads them there with no editor, which puts the graph diff on the page.
--reader editor --export-assets runs the headless editor export instead.
"""
import argparse
import difflib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import webbrowser
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diffview  # noqa: E402

SHELL_TOOLS = {"Bash", "PowerShell", "powershell", "execute_terminal_command", "bash", "shell",
               "write_bash", "write_powershell"}  # the last two send input to a running Copilot shell
# Copilot CLI tools whose result.detailedContent is the applied unified diff.
# Which one runs depends on the model: GPT seats patch, others edit and create.
# view also returns a diff-shaped detailedContent, so the name gates it.
COPILOT_PATCH_TOOLS = {"apply_patch", "edit", "create"}
OUT_PARTS = ("saved", "smartdiff")
STAMP = re.compile(r"\d{8}-\d{6}-\d{6}")  # an export folder's name, from main()'s stamp
BACKUP_NAME = re.compile(r"[0-9A-Fa-f]{1,64}@v\d{1,9}")  # a file-history backup's name


class EvidenceError(ValueError):
    pass


# ------------------------------------------------------------------ paths

def canonical(path, cwd):
    if os.name == "nt":
        path = path.replace("/", "\\")
    # join keeps an absolute path, and on Windows gives a drive-less rooted one
    # (\Projects\x) the working folder's drive, so both spellings are one file.
    return os.path.normpath(os.path.join(cwd, path))


def key(path):
    return os.path.normcase(path)


def normalize(raw):
    if isinstance(raw, bytes):
        if b"\x00" in raw:
            raise EvidenceError("Binary file is not supported.")
        raw = raw.decode("utf-8")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


# ------------------------------------------------------------------ replay

def replay(before, section):
    """Apply one file's hunks [(start, old_lines, new_lines)] to before, checking
    every removed and context line against it."""
    if section["added"] and before is not None:
        raise EvidenceError("Added file already exists in the preimage.")
    if not section["added"] and before is None:
        raise EvidenceError("Edited file has an absent preimage.")
    lines = [] if before is None else before.split("\n")
    offset = 0
    previous_end = 0
    for start, old, new in section["hunks"]:
        base = start - 1 if old else start
        if before is None and not lines and start in (0, 1) and not old:
            base = 0
        position = base + offset
        if base < previous_end or position < 0 or position > len(lines) or lines[position:position + len(old)] != old:
            raise EvidenceError("Applied diff does not match the recorded original.")
        lines[position:position + len(old)] = new
        previous_end = base + len(old)
        offset += len(new) - len(old)
    if section["deleted"]:
        if any(lines):
            raise EvidenceError("Deleted file diff left content behind.")
        return None
    # apply_patch spells a new file's final newline as a trailing empty line.
    # edit and create write standard unified diffs, where the newline is
    # implied unless marked, and parse_applied refuses that marker.
    if before is None and section["added"] and lines and section.get("unified_eol"):
        lines.append("")
    return "\n".join(lines)


def string_edit(before, old, new, replace_all=False):
    """An Edit applied the way the tool applies it: old replaced by new, once
    unless replace_all. The record's strings keep tabs and the final newline,
    which its structuredPatch doesn't (it writes a leading tab as two spaces).
    None when they don't apply cleanly, so the caller can try the patch."""
    if not isinstance(old, str) or not isinstance(new, str):
        return None
    old, new = normalize(old), normalize(new)
    if old == "":  # an Edit with no old string creates the file
        return new if not before else None
    if before is None:
        return None
    count = before.count(old)
    if count == 0 or (count > 1 and not replace_all):
        return None
    return before.replace(old, new) if replace_all else before.replace(old, new, 1)


def structured_hunks(patch):
    """Claude Code's structuredPatch (jsdiff) as replay() hunks."""
    hunks = []
    for h in patch:
        old, new = [], []
        for line in h.get("lines", []):
            tag, body = line[:1], line[1:].rstrip("\r")
            if tag in " -":
                old.append(body)
            if tag in " +":
                new.append(body)
        if len(old) != h.get("oldLines", len(old)) or len(new) != h.get("newLines", len(new)):
            raise EvidenceError("Recorded patch hunk counts do not match.")
        start = h.get("oldStart", 1)
        # jsdiff keeps oldStart one past the insertion point for a pure insert.
        hunks.append((start - 1 if not old and start > 0 else start, old, new))
    return hunks


# ------------------------------------------------------------------ Copilot CLI

def obj(value):
    """A record field that should be an object, or {} when it isn't. Session
    records are written by tools, so every nested field is checked once here."""
    return value if isinstance(value, dict) else {}


def opt_str(value):
    return value if isinstance(value, str) else None


def copilot_human(event):
    data = obj(event.get("data"))
    text = data.get("content", "")
    if event.get("type") != "user.message" or data.get("source") or not isinstance(text, str) or not text.strip():
        return False
    return not text.lstrip().startswith(("<skill-context", "<system_reminder", "<session_memory_recovery"))


def copilot_events(raw):
    out = []
    for e in raw:
        kind, data, ts = e.get("type"), obj(e.get("data")), opt_str(e.get("timestamp")) or ""
        if kind == "user.message":
            if copilot_human(e):
                out.append({"kind": "human", "id": opt_str(e.get("id")), "ts": ts, "text": data["content"], "raw": e})
            elif str(data.get("source", "")).startswith("agent-") and data.get("content"):
                out.append({"kind": "subprompt", "ts": ts, "text": data["content"], "raw": e})
        elif kind == "assistant.message" and data.get("phase") in (None, "commentary", "final", "final_answer") and data.get("content"):
            out.append({"kind": "say", "ts": ts, "text": data["content"], "raw": e})
        elif kind == "tool.execution_start":
            args = data.get("arguments", {})
            out.append({"kind": "call", "ts": ts, "id": opt_str(data.get("toolCallId")),
                        "name": opt_str(data.get("toolName")) or "unknown",
                        "input": args if isinstance(args, (dict, str)) else {}, "raw": e})
        elif kind == "tool.execution_complete":
            out.append({"kind": "result", "ts": ts, "id": opt_str(data.get("toolCallId")), "error": not data.get("success", False),
                        "content": data.get("result"), "fault": data.get("error"), "raw": e})
        else:
            out.append({"kind": "other", "ts": ts, "raw": e})
    return out


def parse_applied(text, cwd):
    """Copilot's recorded apply_patch result: a unified diff per file."""
    lines = text.replace("\r\n", "\n").split("\n")
    sections, current, i = [], None, 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- "):
            if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
                raise EvidenceError("Missing applied diff destination.")
            old = line[4:].split("\t")[0]
            new = lines[i + 1][4:].split("\t")[0]
            old = old[2:] if old.startswith("a/") else old
            new = new[2:] if new.startswith("b/") else new
            old = None if old in {"/dev/null", "dev/null"} else canonical(old, cwd)
            new = None if new in {"/dev/null", "dev/null"} else canonical(new, cwd)
            if old and new and key(old) != key(new):
                raise EvidenceError("Renamed files require separate add/delete evidence.")
            current = {"path": new or old, "added": old is None, "deleted": new is None, "hunks": []}
            sections.append(current)
            i += 2
            continue
        if line.startswith("@@"):
            match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if not match or current is None:
                raise EvidenceError("Unsupported applied diff hunk.")
            start, size, _, new_size = [int(v) if v is not None else 1 for v in match.groups()]
            old_lines, new_lines = [], []
            i += 1
            while len(old_lines) < size or len(new_lines) < new_size:
                if i >= len(lines) or not lines[i] or lines[i][0] not in " +-":
                    raise EvidenceError("Truncated applied diff hunk.")
                prefix, content = lines[i][0], lines[i][1:]
                if prefix in " -":
                    old_lines.append(content)
                if prefix in " +":
                    new_lines.append(content)
                if len(old_lines) > size or len(new_lines) > new_size:
                    raise EvidenceError("Applied diff hunk counts do not match.")
                i += 1
            current["hunks"].append((start, old_lines, new_lines))
            continue
        if line.startswith("\\ No newline"):
            raise EvidenceError("This diff's EOF marker format is not supported.")
        i += 1
    if not sections or any(not s["path"] or not s["hunks"] for s in sections):
        raise EvidenceError("No complete applied diff sections found.")
    return sections


def copilot_preimage(entry, root):
    image = entry.get("preimage", {})
    if image.get("kind") == "absent":
        return None
    digest, backup = image.get("contentHash", ""), image.get("backupFile", "")
    if image.get("kind") != "content" or not re.fullmatch(r"[a-fA-F0-9]{64}", digest) or backup != digest:
        raise EvidenceError("Missing or unsupported rewind preimage.")
    raw = (root / "backups" / backup).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise EvidenceError("Rewind preimage hash mismatch.")
    return normalize(raw)


class CopilotSession:
    harness = "Copilot CLI"

    def __init__(self, folder):
        self.folder = folder
        raw = load_jsonl(folder / "events.jsonl")  # the live session may be mid-write on its last line
        self.events = copilot_events(raw)
        self.cwd = next((opt_str(obj(obj(e.get("data")).get("context")).get("cwd"))
                         for e in raw if e.get("type") == "session.start"), None)
        if not self.cwd:
            raise EvidenceError("Session working directory is missing.")
        self.root = folder / "rewind-file-snapshots"

    def extract(self, selected, generated):
        index_file = self.root / "index.json"
        if not index_file.is_file():
            raise EvidenceError("This session recorded no file snapshots, so no edit can be attributed.")
        index = json.loads(index_file.read_text(encoding="utf-8"))
        if index.get("schema", index.get("version", index.get("schemaVersion"))) != 1:
            raise EvidenceError("Unsupported rewind snapshot schema.")
        by_event = {s["eventId"]: s for s in index["snapshots"]}
        calls = {e["id"]: e for e in self.events if e["kind"] == "call" and e["id"]}  # no id, no pairing
        out, warnings = Comparisons(), []
        for message, interval in selected:
            entries = by_event.get(message["id"], {}).get("files", {})
            entries = {key(canonical(v.get("path", k), self.cwd)): v for k, v in entries.items()}
            changes, failed = {}, set()
            for event in interval:
                if event["kind"] != "result":
                    continue
                call = calls.get(event["id"], {})
                name = call.get("name", "").replace("functions.", "").replace("rider-", "")
                if event["error"] and name not in SHELL_TOOLS:  # a failed command may still have changed files
                    continue
                if name not in COPILOT_PATCH_TOOLS or event["error"]:
                    if name in SHELL_TOOLS:
                        warnings.append(f"{message['id']}: Shell commands ran. Only recorded patch edits are attributed, so command-driven edits may be missing.")
                    elif obj(event["raw"].get("data")).get("fileEdits") or name in {"create_new_file", "replace_string_in_file", "edit_file", "reformat_file"}:
                        warnings.append(f"{message['id']}: {name} has no supported attribution evidence.")
                    continue
                result = event["content"]
                detail = result.get("detailedContent") if isinstance(result, dict) else None
                args = call.get("input", {})
                requested = args if isinstance(args, str) else "\n".join(v for v in args.values() if isinstance(v, str))
                requested_paths = [canonical(p, self.cwd) for p in re.findall(r"\*\*\* (?:Update|Add|Delete) File: ([^\r\n]+)", requested)]
                if name != "apply_patch" and isinstance(args, dict) and isinstance(args.get("path"), str):
                    requested_paths = [canonical(args["path"], self.cwd)]
                if requested_paths and all(generated(p) for p in requested_paths):
                    continue
                try:
                    if not isinstance(detail, str) or not detail.strip():
                        raise EvidenceError("Successful patch has no recorded applied diff.")
                    for section in parse_applied(detail, self.cwd):
                        section["unified_eol"] = name != "apply_patch"
                        path = section["path"]
                        k = key(path)
                        if generated(path) or k in failed:
                            continue
                        try:
                            if k not in changes:
                                if k not in entries:
                                    raise EvidenceError("No rewind preimage for this message.")
                                before = copilot_preimage(entries[k], self.root)
                                changes[k] = [path, before, before]
                            changes[k][2] = replay(changes[k][2], section)
                        except (EvidenceError, OSError, UnicodeError) as error:
                            failed.add(k)
                            warnings.append(f"{path}: {error}")
                except EvidenceError as error:
                    failed.update(key(p) for p in requested_paths)
                    warnings.append(f"{message['id']}: {error}")
            for k, entry in entries.items():
                path = canonical(entry.get("path", k), self.cwd)
                if generated(path):
                    continue
                pre, post = entry.get("preimage", {}), entry.get("postimage", {})
                if post and (post.get("kind"), post.get("contentHash")) != (pre.get("kind"), pre.get("contentHash")) \
                        and k not in changes and k not in failed:
                    warnings.append(f"{path}: Snapshot records changes without supported applied diffs. Attribution is unknown.")
            for k, (path, before, after) in changes.items():
                if k not in failed:
                    out.add(path, before, after, message["id"])
        return out.items(), warnings + out.gaps()


# ------------------------------------------------------------------ Claude Code

def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def claude_human(e):
    """The prompt text when e is a message a person sent, else None."""
    if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
        return None
    if e.get("type") == "attachment":
        a = obj(e.get("attachment"))
        if a.get("type") != "queued_command" or a.get("commandMode", "prompt") != "prompt":
            return None
        if not (a.get("humanTurn") or obj(a.get("origin")).get("kind") == "human"):
            return None
        text = text_of(a.get("prompt"))
        return text if text.strip() else None
    if e.get("type") != "user":
        return None
    content = obj(e.get("message")).get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return None
    text = text_of(content)
    if not text.strip():
        # A pasted image with no words is still a message the person sent.
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "image" for b in content):
            text = "[image]"
        else:
            return None
    origin = obj(e.get("origin")).get("kind")
    if origin is not None:
        return text if origin == "human" else None
    head = text.lstrip()
    if head.startswith(("<local-command", "<task-notification", "<system-reminder", "[Request interrupted",
                        "This session is being continued", "<bash-input", "<bash-stdout", "<bash-stderr")):
        return None  # bash-*: the person's own `!` command, not a prompt
    command = re.match(r"<command-(?:name|message)>/?([\w:-]+)", head)
    if command and command.group(1).lower() in NO_WORK_COMMANDS:
        return None  # /model, /clear and the like start no agent work
    return text


# Built-in slash commands that change a setting or show something and never
# start agent work. A command that does start work (/goal, a skill) is a prompt.
NO_WORK_COMMANDS = {
    "model", "effort", "fast", "clear", "compact", "config", "cost", "usage", "status", "context", "help",
    "login", "logout", "permissions", "resume", "theme", "vim", "exit", "quit", "doctor", "mcp", "hooks",
    "agents", "ide", "terminal-setup", "statusline", "keybindings", "rename", "release-notes", "bug",
    "feedback", "export", "add-dir", "tasks", "todos", "privacy-settings", "upgrade", "output-style",
    "memory", "plugin", "plugins", "skills", "sandbox", "remote-control", "rewind", "copy",
    "reload-skills", "tui", "list-agents", "artifacts",
}


def load_jsonl(path):
    out = []
    for line in diffview.split_lines(path.read_text(encoding="utf-8")):
        if line.strip():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # the session is still writing its last line
            if isinstance(record, dict):
                out.append(record)
    return out


def claude_events(entries, side):
    out = []
    for e in entries:
        # Every field is typed here, so a record of the wrong shape can't reach
        # the code that attributes edits. A bad call or result is a gap there.
        ts = opt_str(e.get("timestamp")) or ""
        text = claude_human(e) if side == "main" else None
        if text is not None:
            out.append({"kind": "human", "id": opt_str(e.get("uuid")), "ts": ts, "text": text})
            continue
        content = obj(e.get("message")).get("content")
        if e.get("type") == "assistant" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                    out.append({"kind": "say", "ts": ts, "text": b["text"], "side": side})
                elif b.get("type") == "tool_use":
                    out.append({"kind": "call", "ts": ts, "id": opt_str(b.get("id")), "name": opt_str(b.get("name")) or "",
                                "input": obj(b.get("input")), "side": side})
        elif e.get("type") == "user" and isinstance(content, list):
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
            detail = e.get("toolUseResult")
            for b in results:
                out.append({"kind": "result", "ts": ts, "id": opt_str(b.get("tool_use_id")), "error": bool(b.get("is_error")),
                            "content": b.get("content"),
                            "detail": detail if len(results) == 1 and isinstance(detail, dict) else None,
                            "side": side})
            if side != "main" and not results and text_of(content).strip():
                out.append({"kind": "subprompt", "ts": ts, "text": text_of(content), "side": side})
        elif side != "main" and e.get("type") == "user" and isinstance(content, str) and content.strip():
            out.append({"kind": "subprompt", "ts": ts, "text": content, "side": side})
    return out


def claude_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


class ClaudeSession:
    harness = "Claude Code"

    def __init__(self, transcript):
        self.transcript = transcript
        self.sid = transcript.stem
        entries = load_jsonl(transcript)
        self.cwd = next((e["cwd"] for e in entries if isinstance(e.get("cwd"), str) and e["cwd"]), None)
        if not self.cwd:
            raise EvidenceError("Session working directory is missing.")
        events = claude_events(entries, "main")
        # Subagent transcripts sit beside the main one. Their edits are the
        # agent's work too, placed on the timeline by timestamp.
        sub = transcript.with_suffix("") / "subagents"
        backup_entries = list(entries)
        if sub.is_dir():
            for f in sorted(sub.glob("*.jsonl")):
                sub_entries = load_jsonl(f)
                events += claude_events(sub_entries, f.stem)
                backup_entries += sub_entries  # a subagent's edits record their backups in its own file
            last = ""
            for e in events:  # carry a timestamp onto the rare entry with none
                e["ts"] = e["ts"] or last
                last = e["ts"]
            events.sort(key=lambda e: e["ts"])  # stable, so same-time entries keep file order
        # A resumed subagent's file repeats results it already recorded. Count each once.
        seen, unique = set(), []
        for e in events:
            if e["kind"] in ("call", "result") and e.get("id"):
                if (e["kind"], e["id"]) in seen:
                    continue
                seen.add((e["kind"], e["id"]))
            unique.append(e)
        self.events = unique
        for i, e in enumerate(self.events):
            e["pos"] = i
        self.backups = []  # (key, time, backupFileName or None)

        def add_backup(path, b):
            b = obj(b)
            name, when = b.get("backupFileName"), opt_str(b.get("backupTime"))
            # The name is joined onto the file-history folder, so only the shape
            # Claude Code writes is used (0123456789abcdef@v2). Anything else, a
            # path, .. or a device name like NUL, is no backup: a gap, never a read.
            if not isinstance(path, str) or not path or not when or (
                    name is not None and not (isinstance(name, str) and BACKUP_NAME.fullmatch(name))):
                return
            self.backups.append((key(canonical(path, self.cwd)), when, name))

        for e in backup_entries:
            if e.get("type") == "file-history-snapshot":
                for p, b in obj(obj(e.get("snapshot")).get("trackedFileBackups")).items():
                    add_backup(p, b)
            elif e.get("type") == "file-history-delta":
                add_backup(e.get("trackingPath"), e.get("backup"))

    def backup(self, k, before_ts):
        """(time, the file as backed up most recently before before_ts), or None
        when no backup covers it. A backed-up None means the file was absent."""
        hits = sorted((t, name) for kk, t, name in self.backups if kk == k and t and t <= before_ts)
        if not hits:
            return None
        t, name = hits[-1]
        if name is None:
            return t, None
        return t, normalize((claude_home() / "file-history" / self.sid / name).read_bytes())

    def prior(self, k, event):
        """The file just before an edit whose record has no originalFile: the
        newer of the agent's own last edit to it anywhere in the session and the
        newest file-history backup. A backup taken before that edit would drop it."""
        own = None
        for pos, ts, after in self.history.get(k, ()):
            if pos >= event["pos"]:
                break
            own = (ts, after)
        saved = self.backup(k, event["ts"])
        if own is None and saved is None:
            raise EvidenceError("The edit record has no original file and no file-history backup covers it.")
        if own is None or (saved is not None and saved[0] > own[0]):
            return saved[1]
        return own[1]

    def edit(self, name, d, call, before):
        """The file after one Edit, Write or MultiEdit, given the file before it.
        A record of the wrong shape is a gap in the evidence, never a crash."""
        try:
            return self._edit(name, d, call, before)
        except EvidenceError:
            raise  # a ValueError too, and its message already names the gap
        except (TypeError, AttributeError, KeyError, ValueError, IndexError) as error:
            raise EvidenceError(f"The {name} record has an unexpected shape ({type(error).__name__}).") from error

    def _edit(self, name, d, call, before):
        inp = call.get("input") or {}
        if not isinstance(inp, dict):
            raise EvidenceError(f"The {name} record's input isn't an object.")
        if name == "Write":
            content = d.get("content", inp.get("content"))
            if not isinstance(content, str):
                raise EvidenceError("Write record has no content.")
            return normalize(content)
        if name == "MultiEdit":
            after = before
            for one in inp.get("edits") or []:
                after = string_edit(after, one.get("old_string"), one.get("new_string"), one.get("replace_all", False)) \
                    if isinstance(one, dict) and after is not None else None
            if after is not None and inp.get("edits"):
                return after
        else:
            after = string_edit(before, d.get("oldString", inp.get("old_string")),
                                d.get("newString", inp.get("new_string")),
                                d.get("replaceAll", inp.get("replace_all", False)))
            if after is not None:
                return after
        section = {"added": False, "deleted": False, "hunks": structured_hunks(d.get("structuredPatch") or [])}
        return replay(before, section) if section["hunks"] else before

    def learn(self):
        """Every file's after-image at each agent edit, the whole session through,
        so an edit with no originalFile starts from the agent's own last edit."""
        calls = {e["id"]: e for e in self.events if e["kind"] == "call" and e["id"]}  # no id, no pairing
        self.history, last = {}, {}
        for event in self.events:
            if event["kind"] != "result" or event["error"]:
                continue
            call = calls.get(event["id"], {})
            name, d = call.get("name", ""), event.get("detail")
            if name not in ("Edit", "Write", "MultiEdit") or not isinstance(d, dict):
                continue
            raw_path = d.get("filePath") or (call.get("input") or {}).get("file_path")
            if not isinstance(raw_path, str) or not raw_path:
                continue
            k = key(canonical(raw_path, self.cwd))
            try:
                original = d.get("originalFile", d.get("originalFileContents"))
                if name == "Write" and d.get("type") == "create":
                    before = None
                elif isinstance(original, str):
                    before = normalize(original)
                elif k in last:
                    before = last[k]
                else:
                    saved = self.backup(k, event["ts"])
                    if saved is None:
                        continue
                    before = saved[1]
                after = self.edit(name, d, call, before)
            except (EvidenceError, OSError, UnicodeError):
                last.pop(k, None)  # unknown from here until a record says again
                continue
            last[k] = after
            self.history.setdefault(k, []).append((event["pos"], event["ts"], after))

    def extract(self, selected, generated):
        calls = {e["id"]: e for e in self.events if e["kind"] == "call" and e["id"]}  # no id, no pairing
        out, warnings = Comparisons(), []
        self.assets = AssetChanges()
        self.learn()
        for message, interval in selected:
            chains, failed, shell = {}, set(), False
            for event in interval:
                if event["kind"] != "result":
                    continue
                call = calls.get(event["id"], {})
                name = call.get("name", "")
                if name in SHELL_TOOLS:  # a command that failed may still have changed files
                    shell = True
                    continue
                if event["error"]:
                    continue
                if name == "NotebookEdit":
                    warnings.append(f"{message['id']}: NotebookEdit has no supported attribution evidence.")
                    continue
                if name.startswith("mcp__"):
                    packages = saved_packages(event)
                    for package in packages:
                        self.assets.add(package, message["id"])
                    if not packages and mcp_may_write(name, call.get("input")):
                        warnings.append(f"{message['id']}: {name} may have changed files, and its result has "
                                        "no record of what changed, so those changes aren't attributed.")
                    continue
                if name not in ("Edit", "Write", "MultiEdit"):
                    continue
                d = event.get("detail")
                raw_path = (d or {}).get("filePath") or (call.get("input") or {}).get("file_path")
                if not isinstance(raw_path, str) or not raw_path:
                    warnings.append(f"{message['id']}: {name} result names no file.")
                    continue
                path = canonical(raw_path, self.cwd)
                k = key(path)
                if generated(path) or k in failed:
                    continue
                try:
                    if not isinstance(d, dict):
                        raise EvidenceError(f"{name} result carries no file record.")
                    original = d.get("originalFile", d.get("originalFileContents"))
                    if name == "Write" and d.get("type") == "create":
                        before = None
                    elif isinstance(original, str):
                        before = normalize(original)
                    else:
                        before = chains[k][-1][2] if k in chains else self.prior(k, event)
                    after = self.edit(name, d, call, before)
                    if d.get("userModified"):
                        warnings.append(f"{path}: The edit was changed by hand before it applied, so it isn't all agent work.")
                    segs = chains.setdefault(k, [])
                    if segs and segs[-1][2] == before:
                        segs[-1][2] = after
                    else:  # first edit, or the file changed between two agent edits
                        segs.append([path, before, after])
                except (EvidenceError, OSError, UnicodeError) as error:
                    failed.add(k)
                    warnings.append(f"{path}: {error}")
            if shell:
                warnings.append(f"{message['id']}: Shell commands ran. Only recorded Edit and Write results are attributed, so command-driven edits may be missing.")
            for k, segs in chains.items():
                if k not in failed:
                    for path, before, after in segs:
                        out.add(path, before, after, message["id"])
        return out.items(), warnings + out.gaps() + self.assets.gaps()


# ------------------------------------------------------------------ shared

class Comparisons:
    """One comparison per file for the whole range: the file before the first
    agent edit against the file after the last one, so the page shows where the
    work ended up rather than one diff per message. When the file changed
    between two agent edits (a hand edit, a formatter, a shell command), that
    change sits inside the comparison too, and gaps() names the file."""

    def __init__(self):
        self.list = []

    def add(self, path, before, after, message):
        if before == after:
            return
        prior = next((c for c in self.list if key(c["path"]) == key(path)), None)
        if prior is None:
            self.list.append({"path": path, "before": before, "after": after, "messages": [message], "gaps": 0})
            return
        if prior["after"] != before:
            prior["gaps"] += 1
        prior["after"] = after
        if message not in prior["messages"]:
            prior["messages"].append(message)

    def items(self):
        return [c for c in self.list if c["before"] != c["after"]]

    def gaps(self):
        return [f"{c['path']}: The file changed between two agent edits, outside the recorded edits. "
                "The comparison runs from before the first agent edit to after the last, so that change is included."
                for c in self.list if c["gaps"] and c["before"] != c["after"]]


MCP_WRITE_VERB = re.compile(r"(write|edit|create|replace|move|delete|remove|rename|patch|save|update|apply|insert|append)",
                            re.IGNORECASE)
PATH_KEYS = ("path", "paths", "file", "files", "file_path", "filePath", "filename", "destination", "source", "target")


def mcp_may_write(name, inp):
    """An MCP tool whose name says it changes something and whose input names
    a file. Its edits leave no record trail can replay, so the range is partial.
    A tool that names no file (create_issue) changes nothing here."""
    tool = name.split("__")[-1]
    return bool(MCP_WRITE_VERB.search(tool)) and isinstance(inp, dict) and any(k in inp for k in PATH_KEYS)


def saved_packages(event):
    """The saved_packages an MCP tool result lists, or none. Aethyr puts them in
    the result's JSON: the transcript's structured record when it has one, else
    the text block the result was sent as."""
    found = []

    def take(obj):
        if isinstance(obj, dict) and isinstance(obj.get("saved_packages"), list):
            found.extend(p for p in obj["saved_packages"] if isinstance(p, dict) and isinstance(p.get("package"), str))
            return True
        return False

    d = event.get("detail")
    if isinstance(d, dict) and (take(d) or take(d.get("structuredContent"))):
        return found
    c = event.get("content")
    if isinstance(c, str):
        texts = [c]
    elif isinstance(c, list):
        texts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"]
    else:
        texts = []
    for text in texts:
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if take(obj) or (isinstance(obj, dict) and take(obj.get("structuredContent"))):
            break
    return found


class AssetChanges:
    """One comparison per Unreal package for the whole range, like Comparisons:
    the image before the first save an MCP tool reported against the image after
    the last one."""

    def __init__(self):
        self.list = []

    def add(self, entry, message):
        side = {k: entry.get(k) for k in ("file", "before", "after", "before_blob", "after_blob")}
        for k in ("before", "after"):  # a tool may write its hex in capitals
            if isinstance(side[k], str):
                side[k] = side[k].lower()
        side["deleted"] = bool(entry.get("deleted"))  # a removed package has null after and after_blob
        prior = next((a for a in self.list if a["package"] == entry["package"]), None)
        if prior is None:
            self.list.append({"package": entry["package"], **side, "messages": [message], "gaps": 0})
            return
        if prior["after"] != side["before"]:
            prior["gaps"] += 1
        for k in ("file", "after", "after_blob", "deleted"):
            prior[k] = side[k]
        if message not in prior["messages"]:
            prior["messages"].append(message)

    def items(self):
        return [a for a in self.list if a["before"] != a["after"]]

    def gaps(self):
        return [f"{a['package']}: The asset was saved between two agent saves, outside the recorded ones. "
                "The comparison runs from before the first agent save to after the last, so that change is included."
                for a in self.list if a["gaps"] and a["before"] != a["after"]]


def is_remote(path):
    """A UNC or device path. Touching one makes a network connection, so a
    path from a tool's result that looks like one is never opened."""
    return path.replace("\\", "/").startswith("//")


def find_uproject(*starts):
    for start in starts:
        if not isinstance(start, str) or not start or is_remote(start):
            continue
        for d in [Path(start)] + list(Path(start).parents):
            hits = sorted(d.glob("*.uproject")) if d.is_dir() else []
            if hits:
                return hits[0]
    return None


def stage_assets(assets, folder, uproject):
    """Write bp_export.py's manifest for the assets, both sides copied from the
    MCP server's blobs after a hash check. Only Aethyr's blob store is read.
    Levels are listed but not exported, the same as bp_prepare.py. Returns the
    manifest's entries and the warnings."""
    src = folder / "src"
    (src / "new").mkdir(parents=True, exist_ok=True)
    root = Path(uproject).parent
    store_path = Path(os.path.abspath(root / "Saved" / "Aethyr" / "Changes" / "blobs"))
    store = store_path.resolve()
    entries, skipped, warnings = [], [], []
    for a in assets:
        file = a.get("file")
        if not isinstance(file, str) or not file:
            # The file is what says whether it's a level or an asset, and where it sits.
            warnings.append(f"{a['package']!r}: the tool result names no file for it, so it wasn't staged.")
            continue
        ext = os.path.splitext(file)[1]
        try:
            rel = os.path.relpath(file, root).replace("\\", "/")
        except ValueError:  # another drive on Windows
            rel = a["package"]
        if ext.lower() == ".umap":
            skipped.append(rel)
            continue
        # The package name and the extension come from a tool's result, so they name nothing on
        # disk until they pass: a long package name made of plain path characters, and an asset
        # extension. The staged file must also land inside src.
        package = a["package"]
        flat = package.strip("/").replace("/", ".")
        if (not re.fullmatch(r"/[A-Za-z0-9_]+(?:/[A-Za-z0-9_\- ]+)+", package) or ".." in package
                or ext.lower() not in diffview.ASSET_EXT):
            warnings.append(f"{package!r}: not a package name or asset file that can be staged.")
            continue
        status = "added" if a["before"] is None else "deleted" if a.get("deleted") else "modified"
        entry = {"file": rel, "package": package, "flat": flat,
                 "status": status, "new": status != "deleted", "old_file": None}
        try:
            for side, dst in (("before", src / (flat + ext)), ("after", src / "new" / (flat + ext))):
                if not dst.resolve().is_relative_to(src.resolve()):
                    raise EvidenceError("The staged file would land outside the export folder.")
                if a[side] is None:
                    continue
                blob = a.get(side + "_blob")
                if not isinstance(blob, str) or not blob or "\0" in blob:
                    raise EvidenceError(f"The {side} image has no blob path.")
                # The path comes from a tool's result, so only the blob store is read. The
                # check on the text comes first, so a UNC path is refused without being opened.
                # The check after resolve() catches a link inside the store that points out.
                # Aethyr may spell the project the way it resolves (a junction, a subst
                # drive), so the text may sit under either spelling of the store.
                lexical = Path(os.path.abspath(os.path.join(root, blob)))
                if is_remote(blob) or not (lexical.is_relative_to(store_path) or lexical.is_relative_to(store)):
                    raise EvidenceError(f"The {side} blob isn't in Aethyr's blob store "
                                        "(Saved/Aethyr/Changes/blobs), so it wasn't read.")
                path = (root / blob).resolve()
                if not path.is_relative_to(store):
                    raise EvidenceError(f"The {side} blob isn't in Aethyr's blob store "
                                        "(Saved/Aethyr/Changes/blobs), so it wasn't read.")
                if not path.is_file():
                    raise EvidenceError(f"The {side} blob, {path.name}, is missing from Aethyr's blob store "
                                        "(Saved/Aethyr/Changes/blobs), so it wasn't read.")
                data = path.read_bytes()
                if hashlib.sha1(data).hexdigest() != str(a[side]).lower():
                    raise EvidenceError(f"The {side} blob doesn't match its recorded hash.")
                dst.write_bytes(data)
                entry["old_file" if side == "before" else "new_file"] = str(dst)
        except (EvidenceError, OSError) as error:
            warnings.append(f"{a['package']}: {error}")
            continue
        entries.append(entry)
    (folder / "manifest.json").write_text(json.dumps(
        {"out": str(folder), "project": str(uproject), "assets": entries, "skipped": skipped}, indent=1), encoding="utf-8")
    return entries, warnings


def read_assets(folder):
    """Read the staged assets from their files with bp_read.py, no editor.
    Returns (whether any revision was read, a warning per revision that
    wasn't or that holds objects read only as a hash)."""
    import bp_read  # noqa: E402, the same folder
    warnings, read = [], False
    for pkg, side, meta in bp_read.read_manifest(str(folder / "manifest.json")):
        if meta["status"] in ("export_failed", "load_failed"):
            warnings.append(f"{bp_read.summary_line(pkg, side, meta)} The editor can export it instead: "
                            "--reader editor --export-assets.")
            continue
        read = read or meta["status"] == "ok"
        if meta.get("unread_count"):
            warnings.append(f"{bp_read.summary_line(pkg, side, meta)}. A change inside those objects shows "
                            "only as a changed SmartDiffUnread hash.")
    return read, warnings


EDITOR_TIMEOUT = 20 * 60  # seconds. An export takes 30 to 90, a cold project load a few minutes.


def export_assets(folder, uproject, editor=None, timeout=None):
    """Run bp_export.py in a headless editor over the staged manifest. None when
    the editor ran, whatever it managed to export (export.log has the detail),
    else a warning saying why it didn't."""
    import bp_prepare  # noqa: E402, the same folder
    editor = editor or bp_prepare.find_editor(str(uproject))
    if not editor:
        return "UnrealEditor-Cmd.exe wasn't found, so the assets weren't exported. Pass --editor."
    cmd = bp_prepare.export_command(editor, str(uproject), str(folder / "manifest.json"))
    timeout = timeout or EDITOR_TIMEOUT
    try:
        with open(folder / "export.log", "wb") as log:
            # Its own process group off Windows, so a timeout can stop what it started too.
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                                    creationflags=diffview.NO_WINDOW)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                stop_tree(proc)
                return (f"The headless editor was still running after {timeout} seconds, so it was stopped and "
                        "the assets weren't exported. export.log has what it wrote.")
    except OSError as error:  # a missing --editor, or any run off Windows
        return f"The headless editor didn't start ({error}), so the assets weren't exported. Pass --editor."
    return None


def stop_tree(proc):
    """Stop a process and everything it started."""
    if os.name == "nt":
        # By full path, so a taskkill.exe in the working folder never runs instead.
        taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        try:
            subprocess.run([taskkill, "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.kill()
    proc.wait()


def select_messages(events, request_id=None, count=1, whole=False, finished=False):
    """The messages to cover and the request the range ends before. Inside a
    running session the latest message is the one asking for this export, so
    the range ends before it. A finished session (another session's record)
    has no such message: its range runs to the end, and the request is None."""
    humans = [i for i, e in enumerate(events) if e["kind"] == "human"]
    if not humans:
        raise EvidenceError("No human messages found.")
    if request_id:
        boundary = next((i for i in humans if events[i]["id"] == request_id), None)
        if boundary is None:
            raise EvidenceError("The requested boundary is not a recorded human message.")
    else:
        boundary = len(events) if finished else humans[-1]
    previous = [i for i in humans if i < boundary]
    if not whole and count > len(previous):
        raise EvidenceError(f"Requested {count} earlier messages, but only {len(previous)} are recorded.")
    chosen = previous if whole else previous[-count:]
    ends = chosen[1:] + [boundary]
    request = events[boundary] if boundary < len(events) else None
    return [(events[i], events[i:end]) for i, end in zip(chosen, ends)], request


def running_here(arg):
    """Whether the session --session names is the one running this command,
    by the session id each harness puts in the environment."""
    p = Path(arg).expanduser().resolve()
    own = p.stem if p.is_file() else p.name
    return own in {os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("COPILOT_AGENT_SESSION_ID")} - {None, ""}


def open_session(arg):
    if arg:
        p = Path(arg).expanduser().resolve()
        if p.is_dir() and (p / "events.jsonl").is_file():
            return CopilotSession(p)
        if p.is_file() and p.suffix == ".jsonl":
            return ClaudeSession(p)
        raise EvidenceError(f"{arg} is neither a Copilot session folder nor a Claude Code transcript.")
    found = []  # (transcript file, opener)
    sid = os.environ.get("COPILOT_AGENT_SESSION_ID")
    if sid:
        folder = copilot_home() / "session-state" / sid
        if not (folder / "events.jsonl").is_file():
            raise EvidenceError(f"No Copilot session folder for {sid}. Pass --session.")
        found.append((folder / "events.jsonl", lambda: CopilotSession(folder)))
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        hits = list((claude_home() / "projects").glob(f"*/{sid}.jsonl"))
        if len(hits) != 1:
            raise EvidenceError(f"Found {len(hits)} transcripts for session {sid}. Pass --session.")
        found.append((hits[0], lambda: ClaudeSession(hits[0])))
    if not found:
        raise EvidenceError("No session given. Pass --session, or run inside Copilot CLI or Claude Code.")
    # The parent of a nested run sits waiting on a tool call, so the session
    # running this command is the one that wrote last.
    return max(found, key=lambda f: f[0].stat().st_mtime)[1]()


def copilot_home():
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def block(value):
    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
    fence = "`" * max([3] + [len(m.group()) + 1 for m in re.finditer(r"`+", text)])
    return f"{fence}{'text' if isinstance(value, str) else 'json'}\n{text}\n{fence}\n\n"


def export_history(selected, output, boundary):
    internal = {"session_history", "session_artifacts"}
    prompts = ["# User Prompts\n\n"]
    transcript = ["# Transcript\n\n", f"Range ends before request `{boundary['id']}`.\n\n" if boundary
                  else "Range runs to the end of the session.\n\n",
                  "Recorded conversation and tool activity, in event order. Private reasoning and "
                  "context-management records are omitted. Tool outputs may already be truncated in the recording.\n\n"]
    events = [e for _, interval in selected for e in interval]
    names = {e["id"]: e["name"] for e in events if e["kind"] == "call"}
    for e in events:
        stamp = " | ".join(v for v in (e.get("ts"), e.get("id")) if v)
        who = "" if e.get("side", "main") == "main" else f"Subagent {e['side']} "
        if e["kind"] == "human":
            title = f"## User | {stamp}\n\n"
            prompts += [title, block(e["text"])]
            transcript += [title, block(e["text"])]
        elif e["kind"] == "subprompt":
            transcript += [f"## Subagent Prompt | {stamp}\n\n", block(e["text"])]
        elif e["kind"] == "say":
            transcript += [f"## {who}Assistant | {stamp}\n\n", block(e["text"])]
        elif e["kind"] == "call":
            transcript.append(f"## {who}Tool Call: {e['name']} | {stamp}\n\n")
            transcript.append("Internal context record omitted.\n\n" if e["name"] in internal else block(e["input"]))
        elif e["kind"] == "result":
            name = names.get(e["id"], "unknown")
            transcript.append(f"## {who}Tool Result: {name} ({'failure' if e['error'] else 'success'}) | {stamp}\n\n")
            if name in internal:
                transcript.append("Internal context record omitted.\n\n")
                continue
            c = e.get("content")
            if isinstance(c, dict):
                for k, v in c.items():
                    transcript += [f"### {k}\n\n", block(v)]
            elif isinstance(c, list):
                transcript.append(block("\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in c)))
            elif c is not None:
                transcript.append(block(c))
            if e.get("fault") is not None:
                transcript += ["### Error\n\n", block(e["fault"])]
    (output / "prompts.md").write_bytes("".join(prompts).encode("utf-8"))
    (output / "transcript.md").write_bytes("".join(transcript).encode("utf-8"))


def revision_label(paths):
    """What the workspace sat on at export time: an Unreal Game Sync changelist
    or a git commit, found from each file's nearest .ugs or .git."""
    seen, missing = [], False
    for path in paths:
        found = None
        for d in Path(path).parents:
            ugs = d / ".ugs" / "state.json"
            if ugs.is_file():
                try:
                    state = json.loads(ugs.read_text(encoding="utf-8"))
                    cl = state.get("CurrentChangeNumber")
                    if isinstance(cl, int) and not isinstance(cl, bool) and cl > 0 and not state.get("StreamSwitched"):
                        found = f"CL {cl}"
                except (OSError, ValueError):
                    pass
                break
            if (d / ".git").exists():
                git = diffview.find_tool("git", str(d))
                r = subprocess.run([git, "-C", str(d), "rev-parse", "--short", "HEAD"], capture_output=True,
                                   text=True, creationflags=diffview.NO_WINDOW) if git else None
                if r is not None and r.returncode == 0 and r.stdout.strip():
                    found = f"git {r.stdout.strip()}"
                break
        if found is None:
            missing = True
        elif found not in seen:
            seen.append(found)
    if not seen:
        return "revision unavailable"
    return ", ".join(seen) + (" (partial)" if missing else "")


GENERATED_DIRS = {"binaries", "build", "deriveddatacache", "dist", "intermediate", "node_modules", "saved"}
# Source the page lists by default. diffview.CODE_EXT is the subset it also
# highlights. Scripts outside it render as plain text rather than vanish.
SOURCE_EXT = diffview.CODE_EXT | {".sh", ".bash", ".ps1", ".psm1", ".bat", ".cmd", ".lua",
                                  ".go", ".rs", ".kt", ".swift", ".m", ".mm", ".rb", ".php"}


def under(path, cwd):
    """The folder parts of path below cwd, lowercased. A path outside cwd has none,
    so only the extension filter applies to it."""
    try:
        rel = os.path.relpath(path, cwd)
    except ValueError:  # another drive on Windows
        return []
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return []
    return [p.lower() for p in Path(rel).parts[:-1]]


def render_html(comparisons, title, notes, all_files, review=(), cwd=None, warnings=(), assets=None):
    base = cwd or os.getcwd()
    files, paths, hidden = [], [], []
    for index, item in enumerate(comparisons):
        path = item["path"]
        if not all_files:
            if (os.path.splitext(path)[1].lower() not in SOURCE_EXT or GENERATED_DIRS.intersection(under(path, base))
                    or Path(path).name.lower().endswith((".generated.h", ".gen.cpp"))):
                hidden.append(path.replace("\\", "/"))
                continue
        before, after = item["before"] or "", item["after"] or ""
        before_lines = [line + "\n" for line in diffview.split_lines(before)]
        after_lines = [line + "\n" for line in diffview.split_lines(after)]
        shown = path.replace("\\", "/")
        patch = "".join(difflib.unified_diff(before_lines, after_lines, fromfile=shown, tofile=shown, n=5))
        parsed = diffview.parse(patch)
        if parsed:
            f = parsed[0]
        else:
            # Only the final newline or the line endings changed, or the file is
            # empty. Every line gets its newline back, so there are no hunks to show.
            f = diffview.FileDiff(shown, shown)
            both = item["before"] is not None and item["after"] is not None
            f.empty_msg = "Only the final newline or line endings changed." if both else "Empty file."
        f.anchor = f"file-{index}"
        f.before_lines = diffview.split_lines(before)
        f.after_lines = diffview.split_lines(after)
        f.gapped = bool(item.get("gaps"))
        # The record says whether the file existed, so a file emptied or filled
        # isn't read as deleted or added from its one hunk.
        if item["before"] is None:
            f.status = "added"
        elif item["after"] is None:
            f.status = "deleted"
        else:
            f.status = "modified"
        files.append(f)
        paths.append(path)
    if assets and assets["entries"]:
        if assets["exported"]:
            diffview.attach_blueprints(files, str(assets["folder"]))
        else:
            # Listed as binary files, which the page offers a Blueprint diff for.
            for entry in assets["entries"]:
                f = diffview.FileDiff(None if entry["status"] == "added" else entry["file"],
                                      None if entry["status"] == "deleted" else entry["file"])
                f.status, f.binary = entry["status"], True
                files.append(f)
    unmatched = diffview.attach_review(files, list(review))
    return diffview.render(files, title, notes, 800, revision_label(paths), unmatched, warnings, hidden)


def export(comparisons, output, boundary, warnings, selected=(), html_page=False, title="Agent changes",
           notes=None, all_files=False, review=(), cwd=None, assets=(), uproject=None, run_assets=False, editor=None,
           reader="file"):
    output.mkdir(parents=True, exist_ok=False)
    staged = None
    if assets:
        named = uproject or find_uproject(cwd)
        uproject = named or find_uproject(*(os.path.dirname(a["file"]) for a in assets if isinstance(a.get("file"), str)))
        if uproject is None:
            warnings.append("Unreal assets were saved, but no .uproject was found for them. Pass --project.")
        else:
            folder = output / "bp"
            entries, staging_warnings = stage_assets(assets, folder, uproject)
            warnings.extend(staging_warnings)
            exported = any_read = False
            if entries and reader == "file":
                if run_assets:
                    print("trail: --export-assets runs the editor with --reader editor only. "
                          "Reading the assets from their files instead.", file=sys.stderr)
                any_read, read_warnings = read_assets(folder)
                warnings.extend(read_warnings)
                exported = True  # the page shows each asset's diff, or why it isn't compared
            elif run_assets and entries:
                if not named:
                    print(f"trail: {uproject} was found from a file a tool result named, not from the working "
                          "folder or --project. The export writes into and clears its Content/__SmartDiffOld. "
                          "Pass --project to name the project yourself.", file=sys.stderr)
                failed = export_assets(folder, uproject, editor)
                if failed:
                    warnings.append(failed)
                exported = any_read = not failed
            staged = {"folder": folder, "entries": entries, "exported": exported, "read": any_read}
    manifest = {"boundary": boundary["id"] if boundary else None, "partial": bool(warnings), "warnings": warnings, "comparisons": [],
                "assets": [{"package": a["package"], "file": a.get("file"), "before": a["before"], "after": a["after"],
                            "deleted": bool(a.get("deleted")), "messages": a["messages"]} for a in assets],
                "assets_exported": bool(staged and staged["read"])}
    patch, names = [], set()
    for item in comparisons:
        stem, ext = os.path.splitext(os.path.basename(item["path"]))
        name, n = stem, 2
        while (name + ext).casefold() in names:
            name, n = f"{stem}-{n}", n + 1
        names.add((name + ext).casefold())
        pair = {"path": item["path"], "messages": item["messages"], "added": item["before"] is None,
                "deleted": item["after"] is None}
        for side in ("before", "after"):
            target = output / f"{name}-{side}{ext}"
            target.write_bytes((item[side] or "").encode("utf-8"))
            pair[side] = str(target)
        a = diffview.split_lines(item["before"] or "", keepends=True)
        b = diffview.split_lines(item["after"] or "", keepends=True)
        for line in difflib.unified_diff(a, b, fromfile=item["path"] + " (before)", tofile=item["path"] + " (after)"):
            patch.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        manifest["comparisons"].append(pair)
    # Bytes, not text mode, which on Windows would turn every LF into CRLF
    # and stop the patch applying to the files it came from.
    (output / "agent-only.diff").write_bytes("".join(patch).encode("utf-8"))
    (output / "comparisons.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    export_history(selected, output, boundary)
    if html_page:
        (output / "index.html").write_text(render_html(comparisons, title, notes or {}, all_files, review, cwd, warnings,
                                                       staged), encoding="utf-8")
    return manifest


def default_out(cwd):
    """Saved/ is ignored in an Unreal project. Anywhere else, keep the export
    out of the working tree so it never lands in a commit."""
    root = Path(cwd)
    if (root / "Saved").is_dir() or any(root.glob("*.uproject")):
        return root / "Saved" / "smartdiff"
    return Path(tempfile.gettempdir()) / "smartdiff"


def main(argv=None):
    diffview.safe_console()
    ap = argparse.ArgumentParser(description="Export only the agent's own edits from a session.")
    ap.add_argument("--session", help="Claude Code transcript (.jsonl) or Copilot CLI session folder")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--messages", type=int, help="how many earlier human messages to cover")
    scope.add_argument("--whole-session", action="store_true")
    ap.add_argument("--request-id", help="end the range before this message instead of the latest one")
    ap.add_argument("--list-messages", action="store_true")
    ap.add_argument("--out", help="output folder (default Saved/smartdiff in an Unreal project, else the system temp folder)")
    ap.add_argument("--title", default="Agent changes")
    ap.add_argument("--notes", help="JSON of per-file notes, plus optional \"_summary\"")
    ap.add_argument("--all-files", action="store_true", help="show every text file in the page, not only code")
    ap.add_argument("--review", help="smartreview's report (as written, or JSON findings), shown as comments on their lines")
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--project", help="the .uproject for Unreal assets an MCP tool saved (default: found from the files)")
    ap.add_argument("--reader", choices=("file", "editor"), default="file",
                    help="file (default): read those assets from their files, no editor. "
                         "editor: leave them for --export-assets")
    ap.add_argument("--export-assets", action="store_true",
                    help="with --reader editor, run the headless Blueprint export (Windows, 30 to 90 seconds)")
    ap.add_argument("--editor", help="UnrealEditor-Cmd.exe for --export-assets (default: the launcher install)")
    page = ap.add_mutually_exclusive_group()
    page.add_argument("--html", dest="html", action="store_true")
    page.add_argument("--no-html", dest="html", action="store_false", help="skip the page and open nothing")
    ap.set_defaults(html=True)
    a = ap.parse_args(argv)
    if a.messages is not None and a.messages < 1:
        ap.error("--messages must be positive")
    def read(step, *args):
        # A record shape the readers don't type surfaces here. It's named as the
        # session's, and only for reading the session, never for the inputs or page.
        try:
            return step(*args)
        except (TypeError, AttributeError, IndexError) as error:
            raise EvidenceError(f"a session record has an unexpected shape ({type(error).__name__}: {error})") from error

    try:
        session = read(open_session, a.session)
        if a.list_messages:
            msgs = [{"id": e["id"], "text": e["text"][:180]} for e in session.events if e["kind"] == "human"]
            print(json.dumps(msgs[-30:], indent=2, ensure_ascii=False))
            return 0
        finished = bool(a.session) and not running_here(a.session)
        selected, boundary = select_messages(session.events, a.request_id, a.messages or 1, a.whole_session, finished)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        output = Path(a.out).resolve() / stamp if a.out else default_out(session.cwd) / stamp
        out_root = key(str(output.parent))

        def generated(path):
            # An earlier export: a stamped folder under --out. Only the stamp folder
            # counts, so --out at or above the working folder doesn't hide every edit.
            k = key(path)
            if k.startswith(out_root + os.sep) and STAMP.fullmatch(k[len(out_root) + 1:].split(os.sep)[0]):
                return True
            parts = [p.lower() for p in Path(path).parts]
            return any(parts[i:i + 2] == list(OUT_PARTS) for i in range(len(parts)))

        comparisons, warnings = read(session.extract, selected, generated)
        warnings = list(dict.fromkeys(warnings))
        notes = diffview.load_notes(a.notes) if a.notes else {}
        review = diffview.load_review(a.review) if a.review else []
        asset_changes = getattr(session, "assets", None)
        assets = asset_changes.items() if asset_changes else []
        result = export(comparisons, output, boundary, warnings, selected, a.html, a.title, notes, a.all_files, review,
                        session.cwd, assets, a.project, a.export_assets, a.editor, a.reader)
        print(json.dumps({"harness": session.harness, "output": str(output),
                          "messages": [m["id"] for m, _ in selected], "comparisons": len(comparisons),
                          "assets": len(assets), "assets_exported": result["assets_exported"],
                          "partial": bool(warnings), "warnings": warnings}, indent=2, ensure_ascii=False))
        if a.html and not a.no_open:
            webbrowser.open((output / "index.html").as_uri())
        return 2 if warnings else 0
    except (OSError, ValueError, KeyError) as error:  # EvidenceError and JSONDecodeError are ValueErrors too
        print(f"trail: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
