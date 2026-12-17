"""Append new files to an ABF without touching the existing ones.

An Analysis Services backup (the decompressed ``DataModel``) is laid out as::

    [signature + BackupLogHeader page][data files ...][BackupLog][VirtualDirectory][padding]

The data files are contiguous and the two indexes come after them, so new
files can be written after the last data file: every existing data byte keeps
its offset, and only the BackupLog, the VirtualDirectory and three header
fields change. Both indexes are edited as text in their own encoding (Power BI
Desktop writes the VirtualDirectory in UTF-8 and the BackupLog in UTF-16-LE
with a BOM), never re-serialized, so everything else in them stays
byte-identical.

This is what lets one table, column or relationship be added to a large model
without decoding and re-encoding all of its data.
"""

from __future__ import annotations

import re
import time
import uuid
from xml.sax.saxutils import escape

_SIG = 72
_PAGE = 0x1000


def _filetime_now() -> int:
    """Windows FILETIME (100 ns since 1601-01-01), as the indexes record times."""
    return int((time.time() + 11644473600) * 10_000_000)


def _decode(raw: bytes) -> tuple[str, str, bool]:
    """(text, encoding, has_bom) for an index region."""
    if raw[:2] == b"\xff\xfe":
        return raw[2:].decode("utf-16-le"), "utf-16-le", True
    if raw[1:2] == b"\x00":
        return raw.decode("utf-16-le"), "utf-16-le", False
    return raw.decode("utf-8"), "utf-8", False


def _encode(text: str, encoding: str, bom: bool) -> bytes:
    data = text.encode(encoding)
    return (b"\xff\xfe" + data) if bom else data


def _set(entry: str, tag: str, value) -> str:
    text = f"<{tag}>{value}</{tag}>"
    new, n = re.subn(rf"<{tag}>[^<]*</{tag}>", lambda _m: text, entry, count=1)
    if not n:
        raise ValueError(f"<{tag}> missing from index entry")
    return new


def _pad(buf: bytearray) -> None:
    if len(buf) % _PAGE:
        buf.extend(b"\x00" * (_PAGE - len(buf) % _PAGE))


def _num(pattern: str, text: str) -> int:
    """The integer in group 1 of ``pattern``; a clear error when the ABF lacks it."""
    m = re.search(pattern, text)
    if m is None:
        raise ValueError(f"Unexpected ABF layout: {pattern!r} not found.")
    return int(m.group(1))


def _text(pattern: str, text: str, group: int = 1, flags: int = 0) -> str:
    m = re.search(pattern, text, flags)
    if m is None:
        raise ValueError(f"Unexpected ABF layout: {pattern!r} not found.")
    return m.group(group)


def append_files_to_abf(abf: bytes, files: list[tuple[str, bytes]]) -> bytes:
    """Return ``abf`` with ``files`` (``(relative path, content)``) added.

    Relative paths are the database-folder-relative paths the BackupLog uses,
    e.g. ``"Sales (1234).tbl\\1240.prt\\0.Sales (1234).Amount (1236).0.idf"``.
    """
    if not files:
        return abf
    header = abf[_SIG:_PAGE].decode("utf-16-le", errors="replace").rstrip("\x00")
    vdir_off = _num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", header)
    vdir_size = _num(r"<DataSize>(\d+)</DataSize>", header)
    vdir_text, vdir_enc, vdir_bom = _decode(abf[vdir_off:vdir_off + vdir_size])
    entries = re.findall(r"<BackupFile>.*?</BackupFile>", vdir_text, flags=re.S)
    log_entry = entries[-1]  # the BackupLog is the last VirtualDirectory entry
    blog_off = _num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", log_entry)
    blog_size = _num(r"<Size>(\d+)</Size>", log_entry)
    data_end = max(_num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", e)
                   + _num(r"<Size>(\d+)</Size>", e) for e in entries[:-1])
    if not data_end <= blog_off < vdir_off:
        raise ValueError("Unexpected ABF layout: the indexes do not follow the data files.")

    blog_text, blog_enc, blog_bom = _decode(abf[blog_off:blog_off + blog_size])
    groups = list(re.finditer(r"<FileGroup>.*?</FileGroup>", blog_text, flags=re.S))
    target = max(groups, key=lambda m: m.group(0).count("<BackupFile>"))
    group = target.group(0)
    persist = _text(r"<PersistLocationPath>([^<]*)</PersistLocationPath>", group)
    blog_tmpl = _text(r"<BackupFile>.*?</BackupFile>", group, 0, re.S)
    vdir_tmpl = entries[0]

    now = _filetime_now()
    buf = bytearray(abf[:data_end])
    new_log, new_vdir = [], []
    taken = set(re.findall(r"<Path>([0-9A-F]{20})</Path>", vdir_text))
    for rel, content in files:
        storage = uuid.uuid4().hex[:20].upper()
        while storage in taken:
            storage = uuid.uuid4().hex[:20].upper()
        taken.add(storage)
        offset = len(buf)
        buf.extend(content)
        entry = _set(blog_tmpl, "Path", escape(persist + "\\" + rel))
        entry = _set(entry, "StoragePath", storage)
        entry = _set(entry, "Size", len(content))
        if "<LastWriteTime>" in entry:
            entry = _set(entry, "LastWriteTime", now)
        new_log.append(entry)
        ventry = _set(vdir_tmpl, "Path", storage)
        ventry = _set(ventry, "Size", len(content))
        ventry = _set(ventry, "m_cbOffsetHeader", offset)
        ventry = _set(ventry, "Delete", "false")
        for tag in ("CreatedTimestamp", "Access", "LastWriteTime"):
            if f"<{tag}>" in ventry:
                ventry = _set(ventry, tag, now)
        new_vdir.append(ventry)

    # BackupLog: new entries at the end of the main file group's FileList.
    close = group.rfind("</FileList>")
    new_group = group[:close] + "".join(new_log) + group[close:]
    blog_text = blog_text[:target.start()] + new_group + blog_text[target.end():]
    new_blog_off = len(buf)
    blog_bytes = _encode(blog_text, blog_enc, blog_bom)
    buf.extend(blog_bytes)
    if vdir_off % _PAGE == 0:
        _pad(buf)

    # VirtualDirectory: new entries before the BackupLog's, which must stay last.
    log_new = _set(_set(log_entry, "m_cbOffsetHeader", new_blog_off), "Size", len(blog_bytes))
    head = vdir_text[:vdir_text.rfind(log_entry)]
    tail = vdir_text[vdir_text.rfind(log_entry) + len(log_entry):]
    vdir_text = head + "".join(new_vdir) + log_new + tail
    new_vdir_off = len(buf)
    vdir_bytes = _encode(vdir_text, vdir_enc, vdir_bom)
    buf.extend(vdir_bytes)
    if len(abf) % _PAGE == 0:
        _pad(buf)

    # Header page: where the VirtualDirectory is, its size, and the entry count.
    files_count = _num(r"<Files>(\d+)</Files>", header) + len(files)
    header = _set(_set(_set(header, "m_cbOffsetHeader", new_vdir_off), "DataSize", len(vdir_bytes)),
                  "Files", files_count)
    hdr_bytes = header.encode("utf-16-le")
    if len(hdr_bytes) > _PAGE - _SIG:
        raise ValueError("BackupLogHeader no longer fits its page.")
    buf[_SIG:_PAGE] = hdr_bytes + b"\x00" * (_PAGE - _SIG - len(hdr_bytes))
    return bytes(buf)


def remove_files_from_abf(abf: bytes, rel_paths: set[str]) -> bytes:
    """Return ``abf`` without the files at ``rel_paths`` (paths as ``list_abf_files`` gives them).

    The remaining data files move down to close the gaps, in their original
    order; their VirtualDirectory offsets follow. The removed files leave both
    indexes, the BackupLog's and the VirtualDirectory's, and the header's file
    count. As in ``append_files_to_abf``, the indexes are edited as text and
    everything else in them stays byte-identical.
    """
    from pbix_mcp.formats.abf_rebuild import list_abf_files

    if not rel_paths:
        return abf
    by_path = {f["Path"]: f["StoragePath"] for f in list_abf_files(abf)}
    missing = sorted(p for p in rel_paths if p not in by_path)
    if missing:
        raise ValueError(f"Not in the model's file list: {missing[:3]}")
    drop = {by_path[p] for p in rel_paths}

    header = abf[_SIG:_PAGE].decode("utf-16-le", errors="replace").rstrip("\x00")
    vdir_off = _num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", header)
    vdir_size = _num(r"<DataSize>(\d+)</DataSize>", header)
    vdir_text, vdir_enc, vdir_bom = _decode(abf[vdir_off:vdir_off + vdir_size])
    entries = re.findall(r"<BackupFile>.*?</BackupFile>", vdir_text, flags=re.S)
    log_entry = entries[-1]
    blog_off = _num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", log_entry)
    blog_size = _num(r"<Size>(\d+)</Size>", log_entry)
    data = sorted(((_num(r"<m_cbOffsetHeader>(\d+)</m_cbOffsetHeader>", e), _num(r"<Size>(\d+)</Size>", e),
                    _text(r"<Path>([^<]*)</Path>", e)) for e in entries[:-1]))
    if any(off + size > nxt for (off, size, _), (nxt, _s, _p) in zip(data, data[1:])):
        raise ValueError("Unexpected ABF layout: data files overlap.")
    if not data or data[-1][0] + data[-1][1] > blog_off or blog_off >= vdir_off:
        raise ValueError("Unexpected ABF layout: the indexes do not follow the data files.")
    if log_entry and _text(r"<Path>([^<]*)</Path>", log_entry) in drop:
        raise ValueError("Refusing to remove the BackupLog.")

    buf = bytearray(abf[:data[0][0]])
    moved: dict[str, int] = {}
    for off, size, storage in data:
        if storage in drop:
            continue
        moved[storage] = len(buf)
        buf.extend(abf[off:off + size])

    blog_text, blog_enc, blog_bom = _decode(abf[blog_off:blog_off + blog_size])
    removed_log = 0

    def log_file(m: re.Match) -> str:
        nonlocal removed_log
        sp = re.search(r"<StoragePath>([^<]*)</StoragePath>", m.group(0))
        if sp and sp.group(1) in drop:
            removed_log += 1
            return ""
        return str(m.group(0))

    blog_text = re.sub(r"<BackupFile>.*?</BackupFile>", log_file, blog_text, flags=re.S)
    if removed_log != len(drop):
        raise ValueError(f"BackupLog lists {removed_log} of the {len(drop)} files to remove.")
    new_blog_off = len(buf)
    blog_bytes = _encode(blog_text, blog_enc, blog_bom)
    buf.extend(blog_bytes)
    if vdir_off % _PAGE == 0:
        _pad(buf)

    def vdir_file(m: re.Match) -> str:
        entry = m.group(0)
        storage = _text(r"<Path>([^<]*)</Path>", entry)
        if entry == log_entry:
            return _set(_set(entry, "m_cbOffsetHeader", new_blog_off), "Size", len(blog_bytes))
        if storage in drop:
            return ""
        return _set(entry, "m_cbOffsetHeader", moved[storage])

    vdir_text = re.sub(r"<BackupFile>.*?</BackupFile>", vdir_file, vdir_text, flags=re.S)
    new_vdir_off = len(buf)
    vdir_bytes = _encode(vdir_text, vdir_enc, vdir_bom)
    buf.extend(vdir_bytes)
    if len(abf) % _PAGE == 0:
        _pad(buf)

    files_count = _num(r"<Files>(\d+)</Files>", header) - len(drop)
    header = _set(_set(_set(header, "m_cbOffsetHeader", new_vdir_off), "DataSize", len(vdir_bytes)),
                  "Files", files_count)
    hdr_bytes = header.encode("utf-16-le")
    buf[_SIG:_PAGE] = hdr_bytes + b"\x00" * (_PAGE - _SIG - len(hdr_bytes))
    return bytes(buf)
