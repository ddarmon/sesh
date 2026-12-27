"""Read optional sesh-panel membership files without modifying the native index."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path


def memberships(aggregation_root=None):
    if aggregation_root is None:
        directories = [(None, Path(os.environ.get(
            "SESH_PANEL_HOME", "~/.local/share/sesh-panel")).expanduser() / "groups")]
    else:
        try:
            directories = [(host.name, host / sub) for host in Path(aggregation_root).iterdir()
                           for sub in (".local/share/sesh-panel/groups", ".pi/agent/sesh-panel-groups")]
        except OSError:
            return {}
    index = {}
    for host, folder in directories:
        for file in folder.glob("*.json"):
            try:
                if file.stat().st_size > 16384:
                    continue
                doc = json.loads(file.read_text())
                members = doc["members"]
                if (doc["version"] != 1 or not isinstance(members, dict) or len(members) < 2
                        or doc["id"] != file.stem or not isinstance(doc["lead"], str)
                        or not all(isinstance(s, str) and s for s in members.values())):
                    continue
                for provider, sid in members.items():
                    index[host, provider, sid] = doc
            except (KeyError, TypeError, ValueError, OSError):
                continue
    return index


def collapse(rows, index, *, ranked=False):
    """Use only matching members. Preserve the first hit in ranked searches."""
    if not index:
        return rows
    visible = []
    seen = {}
    for row in rows:
        host, provider, sid = row.get("host"), row["provider"], row["id"]
        group = index.get((host, provider, sid))
        if not group:
            visible.append(row)
            continue
        key = host, group["id"]
        if key not in seen:
            seen[key] = len(visible)
            visible.append(dict(row, panel_id=group["id"], panel_members=group["members"],
                                panel_matches=[provider]))
        else:
            i = seen[key]
            old = visible[i]
            if provider not in old["panel_matches"]:
                old["panel_matches"].append(provider)
            if not ranked:
                ts = max(row["timestamp"], old["timestamp"])
                if provider == group["lead"]:
                    old.update(row)
                old["timestamp"] = ts
    return visible


def tree_rows(sessions, index):
    """Keep the actual objects for actions. Only the tree presentation is grouped."""
    if not index:
        return sessions, {}
    from dataclasses import replace
    selected = {}
    for bucket, entries in sessions.items():
        for item in entries:
            group = index.get((item.host, item.provider.value, item.id))
            if group:
                selected.setdefault((item.host, group["id"]), []).append((bucket, item, group))
    if not selected:
        return sessions, {}
    visible = {bucket: [s for s in entries if (s.host, s.provider.value, s.id) not in index]
               for bucket, entries in sessions.items()}
    badges = {}
    for choices in selected.values():
        bucket, lead, group = max(choices, key=lambda x: x[1].provider.value == x[2]["lead"])
        visible[bucket].append(replace(lead, timestamp=max(s.timestamp for _, s, _ in choices)))
        badges[lead.host, lead.provider.value, lead.id] = len(choices)
    return visible, badges


def deletion_plan(session, sessions):
    """Resolve only local, indexed members. Never use paths supplied by a manifest."""
    import re

    if session.host is not None:
        raise ValueError("Delete panels on the source machine")
    group = memberships().get((None, session.provider.value, session.id))
    if not group or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}", group["id"]):
        raise ValueError("Panel changed. Refresh before deleting")
    members = group["members"]
    if set(members) - {"pi", "claude", "codex", "agy"}:
        raise ValueError("Unrecognized panel member")
    found = {}
    for bucket in sessions.values():
        for item in bucket:
            provider = item.provider.value
            if item.host is None and members.get(provider) == item.id:
                if provider in found:
                    raise ValueError("Ambiguous panel member")
                found[provider] = item
    if session.provider.value not in found:
        raise ValueError("Refresh before deleting")
    return group, found


def delete_panel(group, found, remove):
    """Hold the panel writer lock through validation and native deletion."""
    import fcntl
    import re
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib

    key = group["id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}", key):
        raise ValueError("Invalid panel ID")
    root = Path(os.environ.get("SESH_PANEL_HOME", "~/.local/share/sesh-panel")).expanduser()
    manifest = root / "groups" / (key + ".json")
    conversation = root / "conversations" / manifest.name
    cfg = Path(os.environ.get("SESH_PANEL_CONFIG", "~/.config/sesh-panel/config.toml")).expanduser()
    mirror = tomllib.loads(cfg.read_text()).get("group_mirror") if cfg.exists() else None
    with (root / "locks" / (key + ".state")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(conversation.read_text())
        if (json.loads(manifest.read_text()) != group or state.get("id") != key
                or state.get("sessions") != group["members"]):
            raise ValueError("Panel changed. Refresh before deleting")
        for turn in state["rounds"]:
            if turn.get("running"):
                try:
                    os.kill(int(turn["running"]), 0)
                except ProcessLookupError:
                    continue
                raise ValueError("Panel is busy. Wait for completion")
        copy = Path(mirror).expanduser() / manifest.name if mirror else None
        if copy and copy.exists() and json.loads(copy.read_text()) != group:
            raise ValueError("Mirror differs from local group")
        for provider, item in found.items():
            if item.host is not None or item.id != group["members"].get(provider) or item.provider.value != provider:
                raise ValueError("Member changed")
        # Codex first: it refuses a session it still has loaded, and by then
        # no other member may be gone.
        for _, item in sorted(found.items(), key=lambda member: member[0] != "codex"):
            remove(item)
        if copy and copy != manifest:
            copy.unlink(missing_ok=True)
        conversation.unlink()
        manifest.unlink()
        # Prompts, project copies and anything participants made there.
        work = root / "work" / key
        if work.is_dir() and not work.is_symlink():
            shutil.rmtree(work)
