"""Match authorized sessions to Codex projects without changing Desktop state."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path


def _key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


def _path(path: str) -> str:
    if not isinstance(path, str) or not path.startswith("/"):
        return ""
    try:
        return str(Path(path).resolve())
    except (OSError, ValueError, RuntimeError):
        return ""


@dataclass(frozen=True)
class Target:
    id: str
    group: str
    name: str
    cwd: str
    project_id: str | None
    order: int


class ProjectIndex:
    """Per-request index. Only exact directory grants can become creation targets."""

    def __init__(self, home: Path, cwds: list[str], projects: list[dict]):
        try:
            desktop = json.loads((home / ".codex-global-state.json").read_bytes())
            if not isinstance(desktop, dict):
                desktop = {}
        except (OSError, ValueError):
            desktop = {}

        def table(key):
            value = desktop.get(key)
            return value if isinstance(value, dict) else {}

        def strings(key):
            value = desktop.get(key)
            return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []

        self.assignments = table("thread-project-assignments")
        self.unassigned = set(strings("projectless-thread-ids"))
        local = table("local-projects")
        order = strings("project-order")
        rank = {key: n for n, key in enumerate(order)}
        allowed = set(cwds)
        self.targets: list[Target] = []
        self.by_id: dict[str, Target] = {}
        self.by_path: dict[str, list[Target]] = defaultdict(list)

        # Legacy project IDs differ by host. Match only IDs from this App Server.
        aliases = {}
        for mapping in table("app-server-project-id-by-legacy-project-id-by-host").values():
            if isinstance(mapping, dict):
                aliases.update({v: k for k, v in mapping.items() if isinstance(v, str) and k in local})

        def register(identity, name, cwd, pid=None, legacy=None):
            group = _key("project", identity)
            target = Target(_key(group, cwd), group, name, cwd, pid,
                            rank.get(legacy or identity, len(order)))
            self.targets.append(target)
            self.by_path[cwd].append(target)
            self.by_id[identity] = target
            if legacy:
                self.by_id[legacy] = target

        for row in projects:
            pid = row.get("id")
            if not isinstance(pid, str) or not pid:
                continue
            for root in row.get("roots") or []:
                cwd = _path(root.get("path")) if isinstance(root, dict) else ""
                if cwd in allowed:
                    register(pid, str(row.get("name") or Path(cwd).name), cwd, pid, aliases.get(pid))

        for key, row in local.items():
            if not isinstance(row, dict) or key in self.by_id:
                continue
            paths = row.get("rootPaths")
            for path in paths if isinstance(paths, list) else []:
                cwd = _path(path)
                if cwd in allowed and not self.by_path[cwd]:
                    register(key, str(row.get("name") or Path(cwd).name), cwd)

        for cwd in sorted(allowed):
            if not self.by_path[cwd]:
                register("dir:" + cwd, Path(cwd).name or cwd, cwd)
        self.targets.sort(key=lambda t: (t.order, t.name.casefold()))
        for rows in self.by_path.values():
            rows.sort(key=lambda t: t.order)

    def choices(self) -> list[dict]:
        names = Counter(t.name for t in self.targets)
        return [
            {"id": t.id, "group": t.group, "name": t.name, "order": t.order,
             "hint": "/".join(Path(t.cwd).parts[-2:]) if names[t.name] > 1 else ""}
            for t in self.targets if Path(t.cwd).is_dir()
        ]

    def describe(self, thread: dict) -> dict:
        tid = thread["id"]
        target = self.by_id.get(thread.get("projectId"))
        if target is None and tid in self.unassigned:
            return {"id": "unassigned", "name": "未归类", "order": 1000001}
        if target is None:
            assigned = self.assignments.get(tid)
            if isinstance(assigned, dict) and assigned.get("projectKind") == "local":
                key = assigned.get("projectId")
                target = self.by_id.get(key) if isinstance(key, str) else None
        cwd = _path(thread.get("cwd"))
        if target is None and self.by_path.get(cwd):
            target = self.by_path[cwd][0]
        if target:
            return {"id": target.group, "name": target.name, "order": target.order}
        # A grant for one thread must not imply access to its entire folder.
        return {"id": _key("thread-folder", cwd), "name": Path(cwd).name or "未归类", "order": 1000000}
