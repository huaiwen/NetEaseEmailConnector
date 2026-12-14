"""Read-only arrival checks. Polling observes UIDs, only a receipt advances progress."""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import astuple, dataclass
from pathlib import Path

from pydantic import Field, field_validator

from .mail import Folder, MailError, checked, header_text


class CheckUpdates(Folder):
    ack: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    refresh: bool = False

    @field_validator("folder")
    @classmethod
    def canonical_inbox(cls, value):
        return "INBOX" if value.lower() == "inbox" else value


@dataclass
class _Progress:
    validity: int
    acknowledged: int
    latest: int
    checked_at: float
    reset: bool = False
    offered: int | None = None

    def receipt(self, key, uid):
        return hashlib.sha256(f"{key}:{self.validity}:{uid}".encode()).hexdigest()[:16]

    def confirm(self, key, ack):
        if self.offered is not None and ack == self.receipt(key, self.offered):
            self.acknowledged = self.offered
            self.offered = None
        elif ack == self.receipt(key, self.acknowledged):
            self.reset = False  # Also allow retrying the last successful confirmation.
        else:
            raise MailError("Unknown update receipt; check again without ack")


def _uids(client, after=None):
    # The first probe needs only the highest existing UID, even in a large mailbox.
    # n:* can include the previous maximum when n exceeds it. Filter it locally.
    criteria = ("UID", "*") if after is None else (
        "UNDELETED", "UID", f"{min(after + 1, 4294967295)}:*")
    rows = checked(client.uid("SEARCH", None, *criteria), "SEARCH")
    if not rows or not all(isinstance(row, bytes) for row in rows):
        raise MailError("Missing update UID search result")
    keys = b" ".join(rows).split()
    if any(not k.isdigit() or len(k) > 10 or not 1 <= int(k) <= 4294967295 for k in keys):
        raise MailError("Invalid update UID search result")
    return sorted(uid for uid in set(map(int, keys)) if uid > (after or 0))


def _page(box, client, folder, key, state, uids):
    # Keep an outstanding page stable if additional arrivals race a retry.
    selected = uids[:5]
    if state.offered is not None and selected[0] <= state.offered:
        selected = [u for u in selected if u <= state.offered]
    headers = box.fetch_headers(client, selected, brief=True)
    if not all(uid in headers for uid in selected):
        raise MailError("New mail changed during the check; check again without advancing")
    messages = []
    for uid in selected:
        message = headers[uid][0]
        messages.append({"ref": {"folder": folder, "uidvalidity": state.validity, "uid": uid},
                         "from": header_text(message, "from")[:120],
                         "subject": header_text(message, "subject")[:160]})
    state.offered = selected[-1]
    return {"changed": True, "messages": messages, "more": len(uids) > len(selected),
            "ack": state.receipt(key, state.offered)}


def _check(box, request, key, state, background):
    if request.ack:
        if state is None:
            raise MailError("No update checkpoint; check again without ack")
        state.confirm(key, request.ack)
    now = time.time()
    fresh = state and not request.refresh and 0 <= now - state.checked_at < box.poll_seconds
    if not fresh or (not background and not state.reset and state.latest > state.acknowledged):
        with box.connect(request.folder) as client:
            validity = client.mailbox_uidvalidity
            if state is None or state.validity != validity:
                high = max(_uids(client), default=0)
                state = _Progress(validity, high, high, now, reset=state is not None)
                if not state.reset:
                    return state, {"changed": False, "initialized": True}
            elif background:
                # Track one high UID even if thousands of messages await processing.
                state.latest = max(_uids(client), default=0)
                state.checked_at = now
            else:
                uids = _uids(client, state.acknowledged)
                state.checked_at = now
                state.latest = uids[-1] if uids else state.acknowledged
                if uids and not state.reset:
                    return state, _page(box, client, request.folder, key, state, uids)
    if state.reset:
        # Never silently discard a UIDVALIDITY change observed by the poller.
        return state, {"changed": True, "reset": True, "ack": state.receipt(key, state.acknowledged)}
    return state, {"changed": state.latest > state.acknowledged}


def check_updates(box, request, *, background=False):
    identity = [box.imap_host.lower(), box.imap_port, box.address, request.folder]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    # CLI, stdio and HTTP can be separate processes. Serialize updates to avoid
    # racing an acknowledgement against a poll. Never persist headers or bodies.
    try:
        directory = Path(box.state_dir).expanduser()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "updates.sqlite3"
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        with closing(sqlite3.connect(path, timeout=20)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS updates (
                mailbox TEXT PRIMARY KEY, validity INTEGER, acknowledged INTEGER,
                latest INTEGER, checked_at REAL, reset INTEGER, offered INTEGER)""")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT validity, acknowledged, latest, checked_at, reset, offered "
                             "FROM updates WHERE mailbox=?", (key,)).fetchone()
            try:
                state, result = _check(box, request, key, _Progress(*row) if row else None, background)
            except MailError:
                # A failed manual refresh must invalidate a cached negative.
                # Leave any pending page and its previous receipt untouched.
                if row and request.refresh:
                    db.execute("UPDATE updates SET checked_at=0 WHERE mailbox=?", (key,))
                    db.commit()
                raise
            values = astuple(state)
            if values != row:
                db.execute("INSERT OR REPLACE INTO updates VALUES (?,?,?,?,?,?,?)", (key, *values))
            return result
    except (OSError, sqlite3.Error):
        raise MailError("Cannot access local update checkpoints; check MAIL_STATE_DIR") from None
