"""Match maintenance helpers for the Wardogs cash tracker.

The dashboard is read-only except for two explicit actions: starting a new
season, and deleting a completed match.  Deleting a match is permanent, so it
always copies the current history and event files into a timestamped backup
folder before changing anything.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
from datetime import datetime, timezone

from history_store import HistoryStore, iso, parse_iso

EVENT_FIELDS = [
    "time_utc",
    "match_id",
    "session_id",
    "match_uid",
    "event",
    "amount",
    "match_balance",
    "session_balance",
    "faction",
]


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _copy_if_exists(source, target_dir):
    if os.path.exists(source):
        shutil.copy2(source, os.path.join(target_dir, os.path.basename(source)))


def _backup_dir(backup_root, stamp, label="pre-delete-match"):
    os.makedirs(backup_root, exist_ok=True)
    base = os.path.join(backup_root, f"{stamp}-{label}")
    candidate = base
    index = 2
    while os.path.exists(candidate):
        candidate = f"{base}-{index}"
        index += 1
    os.makedirs(candidate)
    return candidate


def _match_suffix(match):
    uid = str((match or {}).get("id") or "")
    if "-m" not in uid:
        return None
    suffix = uid.rsplit("-m", 1)[-1]
    return int(suffix) if suffix.isdigit() else None


def _max_match_suffix(matches, active, last, session_id):
    highest = 0
    for match in list(matches) + [active, last]:
        if not isinstance(match, dict):
            continue
        if session_id and match.get("session_id") != session_id:
            continue
        suffix = _match_suffix(match)
        if suffix is not None:
            highest = max(highest, suffix)
    return highest


def _in_window(when, started, ended):
    if when is None:
        return False
    if started and when < started:
        return False
    if ended and when > ended:
        return False
    return True


def _write_event_rows(events_path, rows, fieldnames):
    tmp = events_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fieldnames, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, events_path)


def repair_duplicate_match_ids(history_path, events_path, backup_root=None):
    """Give duplicate completed match IDs a unique ``-mN`` suffix.

    A deleted match can lower the session match count, causing the tracker to
    reuse an existing suffix.  The Live curve no longer depends on match IDs,
    but duplicate IDs still break match details and event lookup, so repair
    them once at startup after making a backup.
    """
    if not os.path.exists(history_path):
        return None
    store = HistoryStore(history_path)
    data = store.data
    matches = [item for item in (data.get("matches") or []) if isinstance(item, dict)]
    groups = {}
    for match in matches:
        uid = str(match.get("id") or "").strip()
        if uid:
            groups.setdefault(uid, []).append(match)
    duplicates = {uid: group for uid, group in groups.items() if len(group) > 1}
    if not duplicates:
        return None

    active = data.get("active_match")
    last = data.get("last_match")
    backup_root = backup_root or os.path.join(
        os.path.dirname(os.path.abspath(history_path)), "..", "backups"
    )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = _backup_dir(
        os.path.abspath(backup_root), stamp, "pre-match-id-repair"
    )
    _copy_if_exists(history_path, backup_dir)
    _copy_if_exists(history_path + ".bak", backup_dir)
    _copy_if_exists(events_path, backup_dir)
    _copy_if_exists(events_path + ".bak", backup_dir)

    renamed = []
    known_ids = {str(item.get("id") or "") for item in matches}
    if isinstance(active, dict):
        known_ids.add(str(active.get("id") or ""))
    if isinstance(last, dict):
        known_ids.add(str(last.get("id") or ""))

    for old_id, group in duplicates.items():
        group.sort(
            key=lambda item: parse_iso(item.get("started_at"))
            or datetime.min.replace(tzinfo=timezone.utc)
        )
        keep = group[0]
        if isinstance(active, dict) and active.get("started_at") in {
            item.get("started_at") for item in group
        }:
            keep = next(
                item
                for item in group
                if item.get("started_at") == active.get("started_at")
            )
        session_id = keep.get("session_id") or group[0].get("session_id") or ""
        next_suffix = _max_match_suffix(matches, active, last, session_id) + 1
        for match in group:
            if match is keep:
                continue
            while True:
                new_id = (
                    f"{session_id}-m{next_suffix}"
                    if session_id
                    else f"{old_id}-r{next_suffix}"
                )
                if new_id not in known_ids:
                    break
                next_suffix += 1
            known_ids.add(new_id)
            started = parse_iso(match.get("started_at"))
            ended = parse_iso(match.get("ended_at"))
            match["id"] = new_id
            renamed.append(
                {
                    "old": old_id,
                    "new": new_id,
                    "suffix": next_suffix,
                    "started_at": match.get("started_at"),
                    "ended_at": match.get("ended_at"),
                    "_started": started,
                    "_ended": ended,
                }
            )
            if (
                isinstance(last, dict)
                and last.get("id") == old_id
                and last.get("started_at") == match.get("started_at")
            ):
                last["id"] = new_id
            next_suffix += 1

    if not renamed:
        return None

    with open(
        os.path.join(backup_dir, "repaired-match-ids.json"), "w", encoding="utf-8"
    ) as handle:
        json.dump(
            {
                "repaired_at": iso(),
                "renamed": [
                    {key: value for key, value in item.items() if not key.startswith("_")}
                    for item in renamed
                ],
                "history": os.path.abspath(history_path),
                "events": os.path.abspath(events_path),
            },
            handle,
            indent=2,
        )

    removed = 0
    try:
        store.data = data
        if not store.save():
            raise OSError("could not save history")
        if os.path.exists(events_path):
            with open(events_path, "r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
                fieldnames = reader.fieldnames or EVENT_FIELDS
            for row in rows:
                row_uid = (row.get("match_uid") or "").strip()
                if not row_uid:
                    continue
                when = parse_iso(row.get("time_utc"))
                for item in renamed:
                    if item["old"] != row_uid:
                        continue
                    if _in_window(when, item["_started"], item["_ended"]):
                        row["match_uid"] = item["new"]
                        row["match_id"] = str(item["suffix"])
                        removed += 1
                        break
            _write_event_rows(events_path, rows, fieldnames)
    except Exception:
        _restore(backup_dir, history_path, events_path)
        raise

    try:
        backup_label = os.path.relpath(
            backup_dir, os.path.dirname(os.path.abspath(backup_root))
        )
    except ValueError:
        backup_label = backup_dir
    return {
        "ok": True,
        "renamed": [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in renamed
        ],
        "updated_events": removed,
        "backup": backup_label.replace(os.sep, "/"),
    }


def _belongs_to_match(row, match):
    """True when a CSV row belongs to the match being deleted.

    New rows carry ``match_uid``.  Older rows do not, so fall back to the
    session, the match number and the match time window, mirroring the
    dashboard's match event lookup.
    """
    uid = str(match.get("id") or "")
    row_uid = (row.get("match_uid") or "").strip()
    if row_uid:
        return row_uid == uid

    session_id = match.get("session_id")
    row_session = (row.get("session_id") or "").strip()
    if session_id and row_session and row_session != session_id:
        return False

    suffix = uid.rsplit("-m", 1)[-1] if "-m" in uid else ""
    if suffix.isdigit():
        row_number = _int(row.get("match_id"), None)
        if row_number is not None and row_number != int(suffix):
            return False

    when = parse_iso(row.get("time_utc"))
    started = parse_iso(match.get("started_at"))
    ended = parse_iso(match.get("ended_at"))
    if started and when and when < started.replace(microsecond=0):
        return False
    if ended and when and when > ended.replace(microsecond=0):
        return False
    return True


def _write_events(events_path, match):
    if not os.path.exists(events_path):
        return 0
    with open(events_path, "r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fieldnames = reader.fieldnames or EVENT_FIELDS

    kept = [row for row in rows if not _belongs_to_match(row, match)]
    removed = len(rows) - len(kept)
    if not removed:
        return 0

    tmp = events_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fieldnames, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(kept)

    try:
        shutil.copy2(events_path, events_path + ".bak")
    except OSError:
        pass
    os.replace(tmp, events_path)
    return removed


def _restore(backup_dir, history_path, events_path, meta_path=None):
    pairs = [
        ("history.json", history_path),
        ("history.json.bak", history_path + ".bak"),
        ("cash_events.csv", events_path),
        ("cash_events.csv.bak", events_path + ".bak"),
    ]
    if meta_path:
        pairs.append(("meta.json", meta_path))
    for name, target in pairs:
        source = os.path.join(backup_dir, name)
        if os.path.exists(source):
            try:
                shutil.copy2(source, target)
            except OSError:
                pass


def delete_match(history_path, events_path, match_uid, backup_root=None):
    """Delete one completed match from history and the event log.

    Returns a JSON-friendly result.  Raises ``LookupError`` when the match does
    not exist, ``ValueError`` for an active match or bad id.
    """
    match_uid = str(match_uid or "").strip()
    if not match_uid:
        raise ValueError("match id is required")
    if not os.path.exists(history_path):
        raise LookupError("history file was not found")

    store = HistoryStore(history_path)
    data = store.data
    active = data.get("active_match")
    if isinstance(active, dict) and active.get("id") == match_uid:
        raise ValueError("The match that is still running cannot be deleted.")

    matches = data.get("matches") or []
    match = next(
        (
            item
            for item in matches
            if isinstance(item, dict) and item.get("id") == match_uid
        ),
        None,
    )
    if match is None:
        raise LookupError("match was not found")
    if match.get("active"):
        raise ValueError("The match that is still running cannot be deleted.")

    history_dir = os.path.dirname(os.path.abspath(history_path))
    meta_path = os.path.join(history_dir, "meta.json")
    if backup_root is None:
        backup_root = os.path.join(history_dir, "..", "backups")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = _backup_dir(os.path.abspath(backup_root), stamp)

    _copy_if_exists(history_path, backup_dir)
    _copy_if_exists(history_path + ".bak", backup_dir)
    _copy_if_exists(events_path, backup_dir)
    _copy_if_exists(events_path + ".bak", backup_dir)
    _copy_if_exists(meta_path, backup_dir)
    with open(
        os.path.join(backup_dir, "deleted-match.json"), "w", encoding="utf-8"
    ) as handle:
        json.dump(
            {
                "deleted_at": iso(),
                "match": match,
                "history": os.path.abspath(history_path),
                "events": os.path.abspath(events_path),
            },
            handle,
            indent=2,
        )

    data["matches"] = [item for item in matches if item.get("id") != match_uid]

    session_id = match.get("session_id")
    session = None
    for candidate in data.get("sessions") or []:
        if isinstance(candidate, dict) and candidate.get("id") == session_id:
            session = candidate
            break
    active_session = data.get("active_session")
    if (
        session is None
        and isinstance(active_session, dict)
        and active_session.get("id") == session_id
    ):
        session = active_session

    if session is not None:
        session["matches"] = max(0, _int(session.get("matches")) - 1)
        session["spent"] = max(0, _int(session.get("spent")) - _int(match.get("spent")))
        session["gained"] = max(
            0, _int(session.get("gained")) - _int(match.get("gained"))
        )
        session["balance"] = _int(session.get("balance")) - _int(match.get("balance"))
        session["last_seen_at"] = iso()

    lifetime = data.get("lifetime")
    if not isinstance(lifetime, dict):
        lifetime = {}
    lifetime["matches"] = max(0, _int(lifetime.get("matches")) - 1)
    lifetime["balance"] = _int(lifetime.get("balance")) - _int(match.get("balance"))
    lifetime["spent"] = max(0, _int(lifetime.get("spent")) - _int(match.get("spent")))
    lifetime["gained"] = max(
        0, _int(lifetime.get("gained")) - _int(match.get("gained"))
    )
    data["lifetime"] = lifetime

    remaining = data["matches"]
    last = data.get("last_match")
    if isinstance(last, dict) and last.get("id") == match_uid:
        data["last_match"] = remaining[-1] if remaining else (active or None)
    if session is not None:
        last_session = data.get("last_session")
        if isinstance(last_session, dict) and last_session.get("id") == session_id:
            data["last_session"] = dict(session)

    data["updated_at"] = iso()
    removed_events = 0
    try:
        if not store.save():
            raise OSError("could not save history")
        removed_events = _write_events(events_path, match)
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as handle:
                    meta = json.load(handle)
                if isinstance(meta, dict):
                    meta["summary"] = {
                        "sessions": _int(lifetime.get("sessions")),
                        "matches": _int(lifetime.get("matches")),
                        "balance": _int(lifetime.get("balance")),
                        "spent": _int(lifetime.get("spent")),
                        "gained": _int(lifetime.get("gained")),
                    }
                    tmp_meta = meta_path + ".tmp"
                    with open(tmp_meta, "w", encoding="utf-8") as handle:
                        json.dump(meta, handle, indent=2)
                    os.replace(tmp_meta, meta_path)
            except (OSError, ValueError, TypeError):
                pass
    except Exception:
        _restore(backup_dir, history_path, events_path, meta_path)
        raise

    try:
        backup_label = os.path.relpath(
            backup_dir, os.path.dirname(os.path.abspath(backup_root))
        )
    except ValueError:
        backup_label = backup_dir
    backup_label = backup_label.replace(os.sep, "/")

    return {
        "ok": True,
        "deleted": {
            "id": match.get("id"),
            "started_at": match.get("started_at"),
            "ended_at": match.get("ended_at"),
            "map": match.get("map"),
            "faction": match.get("faction"),
            "net": _int(match.get("balance")),
            "spent": _int(match.get("spent")),
            "gained": _int(match.get("gained")),
            "session_id": session_id,
        },
        "removed_events": removed_events,
        "backup": backup_label,
        "session": session,
        "lifetime": lifetime,
    }
