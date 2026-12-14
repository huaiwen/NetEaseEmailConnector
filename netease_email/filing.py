"""Folder management and bounded, verified UIDPLUS transfers."""
import imaplib
import re
import time
from typing import Annotated

from pydantic import Field, field_validator, model_validator

from .mail import Folder, Input, MailError, checked, encode_folder, one_line, quote


def wire(folder):
    return quote(encode_folder(folder))


class CreateFolder(Input):
    name: str = Field(min_length=1, max_length=160)
    parent: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("name", "parent")
    @classmethod
    def safe_path(cls, value):
        if value is not None and (not one_line(value).strip() or value != value.strip()):
            raise ValueError("Use an exact non-empty folder name")
        return value


UID = Annotated[int, Field(strict=True, ge=1, le=4294967295)]


class BatchMove(Folder):
    folder: str = Field(min_length=1, max_length=512)
    uidvalidity: UID
    uids: list[UID] = Field(min_length=1, max_length=50)
    destination: str = Field(min_length=1, max_length=512)
    destination_uidvalidity: UID
    _destination = field_validator("destination")(one_line)

    @model_validator(mode="after")
    def check_transfer(self):
        if not self.folder.strip() or not self.destination.strip():
            raise ValueError("Use explicit source and destination folders")
        if self.folder.casefold() == self.destination.casefold():
            raise ValueError("Source and destination must differ")
        if len(self.uids) != len(set(self.uids)):
            raise ValueError("Duplicate UID")
        return self


def folder_info(box, request):
    with box.connect() as c:
        status = checked(c.status(wire(request.folder), "(MESSAGES UNSEEN UIDVALIDITY UIDNEXT)"), "STATUS")
        text = b" ".join(s for s in status if isinstance(s, bytes))
        result = {k.decode().lower(): int(v) for k, v in
                  re.findall(rb"(MESSAGES|UNSEEN|UIDVALIDITY|UIDNEXT) (\d+)", text.upper())}
        if len(result) != 4 or not result.get("uidvalidity"):
            raise MailError("Incomplete folder status")
        # NetEase can cache STATUS and EXISTS after a move. The UID index also
        # exposes unread messages in folders whose aggregate shows zero.
        select_checked(c, request.folder, result["uidvalidity"], True)
        for field, criterion in (("messages", "ALL"), ("unseen", "UNSEEN")):
            rows = checked(c.uid("SEARCH", None, criterion), "SEARCH")
            if not rows or not all(isinstance(row, bytes) for row in rows):
                raise MailError("Missing UID search result")
            keys = b" ".join(rows).split()
            if not all(k.isdigit() for k in keys):
                raise MailError("Invalid UID search result")
            if result[field] != len(keys):
                result["status_" + field] = result[field]
                result[field] = len(keys)
        return {"folder": request.folder, **result, "uidplus": b"UIDPLUS" in c.capabilities,
                "move": b"MOVE" in c.capabilities}


def create_folder(box, request):
    box.writable()
    existing = {f["name"]: f["flags"] for f in box.list_folders()["folders"]}
    with box.connect(write=True) as c:
        root = checked(c.list('""', '""'), "LIST")
        match = next((re.match(rb'\([^)]*\) (NIL|"(?:[^"\\]|\\.)*") ', row)
                      for row in root if isinstance(row, bytes)), None)
        if not match:
            raise MailError("Missing hierarchy delimiter")
        sep = "" if match[1] == b"NIL" else match[1][1:-1].decode("ascii").replace("\\\\", "\\")
        if (sep and sep in request.name) or request.name in {".", ".."}:
            raise MailError("Use a single leaf name with a separate parent")
        if request.parent:
            if not sep or request.parent not in existing or any(
                    flag.casefold() == "\\noinferiors" for flag in existing[request.parent]):
                raise MailError("Parent unavailable for subfolders")
            path = request.parent + sep + request.name
        else:
            path = request.name
        if path in existing:
            return {"status": "exists", "folder": path}
        if len(path) > 512 or path.casefold() in {f.casefold() for f in existing}:
            raise MailError("Ambiguous or overlong folder name")
        checked(c.create(wire(path)), "CREATE")
    if not any(f["name"] == path for f in box.list_folders()["folders"]):
        raise MailError("CREATE not confirmed; list folders before retrying")
    return {"status": "created", "folder": path}


def expand(data, limit):
    """Decode one UID set, bounding ranges before allocating."""
    result = []
    for part in data.split(b","):
        if not re.fullmatch(rb"[1-9]\d{0,9}(?::[1-9]\d{0,9})?", part):
            raise MailError("Invalid COPYUID set; inspect both folders")
        a, _, b = part.partition(b":")
        start, stop = int(a), int(b or a)
        if not start <= stop <= 4294967295 or stop - start + 1 > limit - len(result):
            raise MailError("Unexpected COPYUID range; inspect both folders")
        result.extend(range(start, stop + 1))
    if len(result) != limit or len(set(result)) != limit:
        raise MailError("Incomplete COPYUID; inspect both folders")
    return result


def signature(header):
    message, meta, size = header
    flags = {f.upper() for f in imaplib.ParseFlags(meta)} - {b"\\RECENT"}
    if b"\\DELETED" in flags or not re.search(rb"FLAGS\s*\(", meta, re.I):
        raise MailError("Missing flags or already deleted; inspect both folders")
    fields = tuple((k.lower(), v) for k, v in message.raw_items())
    if not fields:
        raise MailError("Missing headers; inspect both folders")
    return fields, size, flags


def select_checked(c, folder, validity, readonly):
    checked(c.select(wire(folder), readonly=readonly), "SELECT")
    values = c.response("UIDVALIDITY")[1]
    if not values or values[0] != str(validity).encode():
        raise MailError("UIDVALIDITY changed; inspect both folders")


def transfer(box, c, request, *, on_copy=None):
    """Operate on a previously selected, writable source. Do not replay failures."""
    originals, target = _copy_verified_refs(box, c, request)
    if on_copy:
        on_copy(sorted(request.uids), target)
    return _finish_copy(box, c, request, originals, target)


def _copy_verified_refs(box, c, request):
    """Copy only from the exact source and validate UIDPLUS mapping, without removal."""
    box.writable()
    if b"UIDPLUS" not in c.capabilities:
        raise MailError("Verified batch moves require UIDPLUS")
    uids = sorted(request.uids)
    src = ",".join(map(str, uids))
    before = box.fetch_headers(c, uids)
    if set(before) != set(uids):
        raise MailError("Missing source UID; no copy requested")
    originals = [signature(before[u]) for u in uids]
    status = checked(c.status(wire(request.destination), "(UIDVALIDITY)"), "STATUS")
    validity = re.search(rb"UIDVALIDITY (\d+)", b" ".join(status))
    if not validity or int(validity[1]) != request.destination_uidvalidity:
        raise MailError("Destination UIDVALIDITY changed before copy")
    c.response("COPYUID")  # discard any previous tagged response on a reused connection
    checked(c.uid("COPY", src, wire(request.destination)), "COPY")
    reply = c.response("COPYUID")[1]
    fields = reply[0].split() if reply and reply[0] else []
    if (len(fields) != 3 or fields[0] != str(request.destination_uidvalidity).encode()
            or expand(fields[1], len(uids)) != uids):
        raise MailError("Copy not confirmed by COPYUID; source kept. Inspect both folders")
    target = expand(fields[2], len(uids))
    return originals, target


def _finish_copy(box, c, request, originals, target):
    """Confirm both ends before removing just the copied UIDs, never repeat COPY."""
    box.writable()
    uids = sorted(request.uids)
    src = ",".join(map(str, uids))
    if len(target) != len(uids) or len(set(target)) != len(target):
        raise MailError("Inconsistent copy mapping; source kept")
    for delay in (0, 0.5, 1.5, 3.0, 5.0, 10.0, 15.0, 20.0):
        if delay:
            time.sleep(delay)
        if delay >= 5:
            # A previous SELECT on the same connection can see an old index.
            with box.connect(request.destination, uidvalidity=request.destination_uidvalidity) as fresh:
                copied = box.fetch_headers(fresh, target)
        else:
            select_checked(c, request.destination, request.destination_uidvalidity, True)
            copied = box.fetch_headers(c, target)
        if set(copied) == set(target):
            if [signature(copied[t]) for t in target] != originals:
                raise MailError("Destination differs; source kept. Inspect both folders")
            break
    else:
        raise MailError("Destination not yet visible; source kept. Inspect both folders")
    select_checked(c, request.folder, request.uidvalidity, False)
    live = box.fetch_headers(c, uids)
    if set(live) != set(uids) or [signature(live[u]) for u in uids] != originals:
        raise MailError("Source changed since COPY; inspect both folders")
    checked(c.uid("STORE", src, "+FLAGS.SILENT", r"(\Deleted)"), "STORE")
    checked(c.uid("EXPUNGE", src), "UID EXPUNGE")
    # Do not use CLOSE or unscoped EXPUNGE. A tagged OK alone does not
    # indicate that the intended UIDs are no longer in the source folder.
    for delay in (0, 1, 3, 8, 15, 30, 45):
        if delay:
            time.sleep(delay)
        remaining = checked(c.uid("SEARCH", None, "UID", src), "SEARCH")
        if not remaining or not all(isinstance(r, bytes) for r in remaining):
            raise MailError("Source verification missing; inspect both folders")
        if not any(r.strip() for r in remaining):
            break
    else:
        raise MailError("Removal not confirmed; inspect both folders before any further action")
    return {"status": "moved", "folder": request.folder, "destination": request.destination,
            "destination_uidvalidity": request.destination_uidvalidity,
            "mapping": [{"old_uid": a, "new_uid": b} for a, b in zip(uids, target)]}


def move_emails(box, request):
    with box.connect(request.folder, write=True, uidvalidity=request.uidvalidity) as c:
        return transfer(box, c, request)
