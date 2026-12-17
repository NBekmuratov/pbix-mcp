"""
VertiPaq Decoder -- read table data from ABF column files (IDF, IDFMETA, DICT).

This is the inverse of vertipaq_encoder.py.  It decodes the binary column-store
format used by Power BI PBIX files to reconstruct table rows.

Public API
----------
decode_dictionary(dict_bytes)  -> list
    Decode a dictionary blob and return the list of unique values.

decode_idf(idf_bytes, bit_width, row_count) -> list[int]
    Decode an IDF blob and return per-row dictionary indices.

decode_idfmeta(meta_bytes) -> dict
    Parse an IDFMETA blob and return segment metadata (row_count, bit_width, has_nulls, etc.).

read_table_from_abf(abf_bytes, table_name, metadata_db_bytes) -> dict
    High-level: read a full table from ABF, returns {columns: [...], rows: [...]}.
"""

from __future__ import annotations

import datetime as _datetime
import math
import os
import sqlite3
import struct
import tempfile

from pbix_mcp.errors import InvalidPBIXError
from pbix_mcp.formats.vertipaq_encoder import (
    AMO_BOOLEAN,
    AMO_DATETIME,
    AMO_DECIMAL,
    AMO_FLOAT64,
    AMO_INT64,
    AMO_STRING,
    DICT_TYPE_REAL,
    DICT_TYPE_STRING,
    STRING_STORE_BEGIN,
    STRING_STORE_END,
    _align_bit_width,
)

# Ceiling on rows one .idf segment may expand to. Power BI splits an import
# table into ~1,048,576-row segments, so sixteen times that is far above any
# real column while still catching a run length that came from a misparsed
# offset rather than from data.
_MAX_SEGMENT_ROWS = 1 << 24

# AMO type code to friendly name
_AMO_TO_TYPE_NAME = {
    AMO_STRING: "String",
    AMO_INT64: "Int64",
    AMO_FLOAT64: "Float64",
    AMO_DATETIME: "DateTime",
    AMO_DECIMAL: "Decimal",
    AMO_BOOLEAN: "Boolean",
}


# ---------------------------------------------------------------------------
# IDFMETA decoder
# ---------------------------------------------------------------------------

# Tag bytes (same as encoder)
_TAG_CP_OPEN = b"\x3C\x31\x3A\x43\x50\x00"
_TAG_CS_OPEN = b"\x3C\x31\x3A\x43\x53\x00"
_TAG_SS_OPEN = b"\x3C\x31\x3A\x53\x53\x00"
_TAG_SS_CLOSE = b"\x53\x53\x3A\x31\x3E\x00"
_TAG_CS_CLOSE = b"\x43\x53\x3A\x31\x3E\x00"
_TAG_CP_CLOSE = b"\x43\x50\x3A\x31\x3E\x00"


def decode_idfmeta(meta_bytes: bytes) -> dict:
    """
    Parse an IDFMETA blob and extract key segment metadata.

    Returns a dict with:
        row_count: int
        min_data_id: int
        max_data_id: int
        has_nulls: bool
        bit_width: int  (aligned, from u32_b field)
        is_row_number: bool
        rle_runs: int
    """
    buf = meta_bytes
    pos = 0

    def _find(tag: bytes, start: int = 0) -> int:
        idx = buf.find(tag, start)
        if idx < 0:
            raise ValueError(f"Tag {tag!r} not found in IDFMETA at offset {start}")
        return idx

    # Skip CP open tag + version
    pos = _find(_TAG_CP_OPEN) + len(_TAG_CP_OPEN)
    # version_one: uint64
    pos += 8

    # CS0 open
    pos = _find(_TAG_CS_OPEN, pos) + len(_TAG_CS_OPEN)
    # records: uint64
    row_count = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8
    # one: uint64 (0 for RowNumber, 1 for data)
    one_field = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8
    is_row_number = (one_field == 0)
    # u32_a: uint32
    u32_a = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    # u32_b: uint32 -- encodes bit width as 0xABA36 + N
    u32_b = struct.unpack_from("<I", buf, pos)[0]
    pos += 4

    # Extract bit width from u32_b
    # For RowNumber columns, u32_b = 0xABA5B (special marker)
    # For data columns, u32_b = 0xABA36 + aligned_bit_width
    _BIT_WIDTH_BASE = 0xABA36
    if u32_b >= _BIT_WIDTH_BASE and u32_b < _BIT_WIDTH_BASE + 64:
        bit_width = u32_b - _BIT_WIDTH_BASE
    else:
        bit_width = 0  # RowNumber or unknown

    # Skip bookmark_bits(u64), storage_alloc_size(u64), storage_used_size(u64),
    # segment_needs_resizing(u8), compression_info(u32)
    pos += 8 + 8 + 8 + 1 + 4

    # SS block
    pos = _find(_TAG_SS_OPEN, pos) + len(_TAG_SS_OPEN)
    # distinct_states: uint64
    pos += 8
    # min_data_id: uint32
    min_data_id = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    # max_data_id: uint32
    max_data_id = struct.unpack_from("<I", buf, pos)[0]
    pos += 4
    # original_min: uint32
    pos += 4
    # r_l_e_sort_order: int64
    pos += 8
    # row_count (in SS): uint64
    ss_row_count = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8
    # has_nulls: uint8
    has_nulls = struct.unpack_from("<B", buf, pos)[0] != 0
    pos += 1
    # r_l_e_runs: uint64
    rle_runs = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8

    return {
        "row_count": row_count,
        "min_data_id": min_data_id,
        "max_data_id": max_data_id,
        "has_nulls": has_nulls,
        "bit_width": bit_width,
        "is_row_number": is_row_number,
        "rle_runs": rle_runs,
        "u32_a": u32_a,
        "u32_b": u32_b,
    }


def decode_idfmeta_segments(meta_bytes: bytes) -> list[dict]:
    """Parse the per-segment metadata of an IDFMETA.

    A column split across several VertiPaq segments carries one CS/SS block per
    segment inside a single CP; each segment has its OWN records / bit width /
    min_data_id (the value domain shifts between segments). Returns a list of
    ``{records, bit_width, min_data_id, has_nulls}`` in storage order (length 1
    for the common single-segment column). Used to decode multi-segment columns
    (import tables beyond ~1,048,576 rows) instead of reading only segment 0.
    """
    buf = meta_bytes
    _BW_BASE = 0xABA36
    segs: list[dict] = []
    scan = 0
    while True:
        ss = buf.find(_TAG_SS_OPEN, scan)
        if ss < 0:
            break
        # The CS0 that opened this segment is the CS_OPEN immediately before SS
        # (CS1 comes after SS_CLOSE). Its bit width is the 4th field.
        cs = buf.rfind(_TAG_CS_OPEN, 0, ss)
        bit_width = 0
        if cs >= 0:
            cp = cs + len(_TAG_CS_OPEN) + 8 + 8 + 4  # records(u64), one(u64), u32_a(u32)
            if cp + 4 <= len(buf):
                u32_b = struct.unpack_from("<I", buf, cp)[0]
                if _BW_BASE <= u32_b < _BW_BASE + 64:
                    bit_width = u32_b - _BW_BASE
        sp = ss + len(_TAG_SS_OPEN) + 8  # skip distinct_states(u64)
        min_data_id = struct.unpack_from("<I", buf, sp)[0]
        sp += 4 + 4 + 4 + 8  # min(4) already read -> skip max(4), orig(4), rle_sort(8)
        records = struct.unpack_from("<Q", buf, sp)[0]
        sp += 8
        has_nulls = struct.unpack_from("<B", buf, sp)[0] != 0
        segs.append({
            "records": records,
            "bit_width": bit_width,
            "min_data_id": min_data_id,
            "has_nulls": has_nulls,
        })
        scan = ss + len(_TAG_SS_OPEN)
    return segs


# ---------------------------------------------------------------------------
# Dictionary decoder
# ---------------------------------------------------------------------------

def decode_dictionary(dict_bytes: bytes) -> tuple[int, list]:
    """
    Decode a VertiPaq dictionary blob.

    Returns (dict_type, values) where:
        dict_type: DICT_TYPE_LONG (0), DICT_TYPE_REAL (1), or DICT_TYPE_STRING (2)
        values: list of decoded values
    """
    buf = dict_bytes
    pos = 0

    # dictionary_type: int32
    dict_type = struct.unpack_from("<i", buf, pos)[0]
    pos += 4

    # hash_information: 6 x int32
    pos += 24  # skip 6 * 4 bytes

    if dict_type == DICT_TYPE_STRING:
        return dict_type, _decode_string_dictionary(buf, pos)
    else:
        return dict_type, _decode_numeric_dictionary(buf, pos, dict_type)


# Compressed string-store character-set identifiers (MS-XLDM §2.7.4.1.4):
#   0x000aba91 single charset — only the low byte of each UTF-16 char is
#               Huffman-encoded; CharacterSetUsed is the common high byte.
#   0x000aba92 general        — every byte of the UTF-16LE stream is encoded.
_HUFFMAN_SINGLE = 0x000ABA91
_HUFFMAN_GENERAL = 0x000ABA92


def _decode_compressed_page(page: dict) -> list[str]:
    """Decode one Huffman-compressed dictionary page via the xmhuffman kernel.

    ``page`` carries the parsed compressed-page fields plus ``offsets`` (the
    per-string start bit offsets from the record-handle vector, ascending).
    Canonical-Huffman format is Microsoft's MS-XLDM §2.7.4. The heavy lifting
    (bit walk + charset reinsertion) is delegated to the MIT ``xmhuffman``
    primitive, mirroring how the ZIP layer delegates XPress9 to
    ``xpress9-python``.
    """
    try:
        import xmhuffman
    except ImportError as e:  # pragma: no cover - dependency is declared
        raise ImportError(
            "Reading Huffman-compressed string dictionaries requires the "
            "'xmhuffman' package (pip install xmhuffman)."
        ) from e

    buf = page["comp_buf"]
    enc = page["encode_array"]
    offsets = page["offsets"]
    total_bits = page["total_bits"]
    if page["charset_id"] == _HUFFMAN_GENERAL:
        raw = xmhuffman.decode_page(buf, enc, offsets, total_bits, swap=True)
        # trailing odd byte (if any) is padding; drop it before UTF-16LE decode
        return [b[: len(b) & ~1].decode("utf-16-le", errors="ignore") for b in raw]
    cb = page["charset_used"]
    if cb == 0:
        raw = xmhuffman.decode_page(buf, enc, offsets, total_bits, swap=True)
        return [b.decode("latin-1") for b in raw]
    raw = xmhuffman.decode_page(
        buf, enc, offsets, total_bits, swap=True,
        charset_mode="single", charset_byte=cb,
    )
    return [b.decode("utf-16-le") for b in raw]


def _decode_string_dictionary(buf: bytes, pos: int) -> list[str]:
    """Decode a string dictionary from position pos onward.

    Handles both uncompressed and Huffman-compressed pages. The on-disk
    layout is: PageLayout, then N DictionaryPage blocks, then ONE shared
    DictionaryRecordHandlesVector (record handles carry `(offset, page_id)`
    in data-id order — char offset for uncompressed pages, start-bit offset
    for compressed pages).
    """
    from collections import defaultdict

    # store_string_count: int64
    struct.unpack_from("<q", buf, pos)[0]
    pos += 8
    # f_store_compressed: int8
    pos += 1
    # store_longest_string: int64
    pos += 8
    # store_page_count: int64
    page_count = struct.unpack_from("<q", buf, pos)[0]
    pos += 8

    pages: list[dict] = []
    for _ in range(page_count):
        # DictionaryPage header
        pos += 8   # page_mask: uint64
        pos += 1   # page_contains_nulls: uint8
        pos += 8   # page_start_index: uint64
        pos += 8   # page_string_count: uint64
        page_compressed = struct.unpack_from("<B", buf, pos)[0]
        pos += 1

        mark = buf[pos:pos + 4]
        if mark != STRING_STORE_BEGIN:
            raise ValueError(f"Expected STRING_STORE_BEGIN at {pos}, got {mark!r}")
        pos += 4

        if page_compressed == 0:
            pos += 8  # remaining_store_available: uint64
            pos += 8  # buffer_used_characters: uint64
            alloc_size = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
            char_buf = buf[pos:pos + alloc_size]
            pos += alloc_size
            pages.append({"compressed": False, "char_buf": char_buf})
        else:
            total_bits = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            charset_id = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            len_comp_buf = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
            charset_used = 0
            if charset_id == _HUFFMAN_SINGLE:
                charset_used = struct.unpack_from("<B", buf, pos)[0]
                pos += 1
            pos += 4  # ui_decode_bits: uint32 (decoder uses a flat table)
            encode_array = buf[pos:pos + 128]
            pos += 128
            pos += 8  # ui64_buffer_size: uint64
            comp_buf = buf[pos:pos + len_comp_buf]
            pos += len_comp_buf
            pages.append({
                "compressed": True, "total_bits": total_bits,
                "charset_id": charset_id, "charset_used": charset_used,
                "encode_array": encode_array, "comp_buf": comp_buf,
            })

        end_mark = buf[pos:pos + 4]
        if end_mark != STRING_STORE_END:
            raise ValueError(f"Expected STRING_STORE_END at {pos}, got {end_mark!r}")
        pos += 4

    # ONE shared DictionaryRecordHandlesVector after all pages
    elem_count = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8
    pos += 4  # element_size: uint32 (== 8)
    offsets_by_page: dict[int, list[int]] = defaultdict(list)
    for _ in range(elem_count):
        offset = struct.unpack_from("<I", buf, pos)[0]
        pos += 4
        page_id = struct.unpack_from("<I", buf, pos)[0]
        pos += 4
        offsets_by_page[page_id].append(offset)

    strings: list[str] = []
    for page_id, page in enumerate(pages):
        offsets = offsets_by_page.get(page_id, [])
        if page["compressed"]:
            page["offsets"] = offsets  # start bits, already in data-id (ascending) order
            strings.extend(_decode_compressed_page(page))
        else:
            char_buf = page["char_buf"]
            for char_offset in offsets:
                byte_offset = char_offset * 2
                s_end = byte_offset
                while s_end + 1 < len(char_buf):
                    if struct.unpack_from("<H", char_buf, s_end)[0] == 0:
                        break
                    s_end += 2
                strings.append(
                    char_buf[byte_offset:s_end].decode("utf-16-le", errors="replace")
                )

    return strings


def _decode_numeric_dictionary(buf: bytes, pos: int, dict_type: int) -> list:
    """Decode a numeric (int64 or float64) dictionary."""
    # VectorOfVectors header
    # element_count: uint64
    count = struct.unpack_from("<Q", buf, pos)[0]
    pos += 8
    # element_size: uint32
    elem_size = struct.unpack_from("<I", buf, pos)[0]
    pos += 4

    # One unpack for all entries (same values as reading them one by one).
    fmt = "d" if dict_type == DICT_TYPE_REAL else ("i" if elem_size == 4 else "q")
    return list(struct.unpack_from(f"<{count}{fmt}", buf, pos)) if count else []


# ---------------------------------------------------------------------------
# IDF decoder (RLE + bit-packed hybrid)
# ---------------------------------------------------------------------------

def decode_idf(
    idf_bytes: bytes, bit_width: int, row_count: int, rle_base: int = 0,
    segments: "list[tuple[int, int]] | None" = None,
    runs_out: "list | None" = None,
) -> list[int]:
    """
    Decode an IDF blob and return per-row dictionary indices.

    The IDF uses an RLE + bit-packed hybrid encoding:
      primary_segment_size: uint64  (always 16 = 128 bytes / 8)
      primary_segment[16]: array of (data_value: u32, repeat_value: u32)
        - data_value == 0xFFFFFFFF means "read repeat_value values from bit-packed sub_segment"
        - Otherwise, repeat data_value exactly repeat_value times
      sub_segment_size: uint64  (count of uint64 words)
      sub_segment[]: array of uint64 (bit-packed values)

    ``rle_base``: value subtracted from every RLE ``data_value``. In Power BI
    Desktop segments the bit-packed sub-segment stores indices RELATIVE to the
    segment minimum (``data_id - min_data_id``), but an RLE run stores the
    ABSOLUTE ``data_id``. Passing ``rle_base = min_data_id - null_offset``
    re-bases RLE runs onto the same relative scale as the bit-packed values, so
    a column that mixes both (or is pure-RLE, e.g. a single-value column)
    decodes consistently. The default 0 preserves the legacy behaviour for
    callers that don't need the adjustment (our own encoder never emits RLE).

    ``runs_out``: a list that receives the column's physical layout, one
    ``(start, length, is_rle)`` per primary entry in storage order, ``start``
    counted from the first row of the column (each segment's runs offset by
    the rows of the segments before it), clipped to ``row_count``. Power BI
    Desktop's storage engine adds a Double column run by run -- an RLE run as
    value x rows, a bit-packed run in 16,384-row chunks (issue #243) -- so the
    engine needs the runs, which the per-row indices no longer show.
    """
    buf = idf_bytes
    indices: list[int] = []
    pos = 0
    seg_idx = 0
    # An .idf concatenates one block per VertiPaq segment (Power BI splits an
    # import table into ~1,048,576-row segments). Walk EVERY segment and
    # concatenate — stopping after the first one silently truncated tables past
    # one segment. Each segment can have its own bit width / re-base scale
    # (different value domain), so `segments` carries per-segment (bit_width,
    # rle_base); when it is None the single bit_width/rle_base applies to all.
    while pos < len(buf):
        if segments is not None:
            if seg_idx >= len(segments):
                break
            seg = segments[seg_idx]
            seg_bw, seg_rle_base, seg_bp_add = seg[0], seg[1], seg[2]
            # Each segment declares its own record count; without it a segment
            # would keep consuming past its real entries (see
            # _decode_idf_segment_at on ps_count being a capacity).
            seg_rows = seg[3] if len(seg) > 3 else 0
        else:
            seg_bw, seg_rle_base, seg_bp_add = bit_width, rle_base, 0
            seg_rows = row_count
        seg_runs: "list | None" = [] if runs_out is not None else None
        seg_indices, pos = _decode_idf_segment_at(
            buf, pos, seg_bw, seg_rle_base, seg_bp_add, seg_rows, seg_runs
        )
        if runs_out is not None and seg_runs is not None:
            base = len(indices)
            runs_out.extend((base + s, n, r) for s, n, r in seg_runs)
        indices.extend(seg_indices)
        seg_idx += 1
        if row_count and len(indices) >= row_count and segments is None:
            # Single-param callers pass one segment's row_count; don't over-read
            # trailing segments they didn't ask about.
            break

    if runs_out is not None and row_count:
        # the rows past row_count are padding: so are their runs
        kept = []
        for s, n, r in runs_out:
            if s >= row_count:
                break
            kept.append((s, min(n, row_count - s), r))
        runs_out[:] = kept
    # Truncate to exact row count (sub-segment may have padding)
    return indices[:row_count] if row_count else indices


def _decode_idf_segment_at(
    buf: bytes, pos: int, bit_width: int, rle_base: int, bitpacked_add: int = 0,
    seg_rows: int = 0, runs_out: "list | None" = None,
):
    """Decode ONE segment of an .idf starting at ``pos``.

    Returns ``(indices, next_pos)`` — the segment's per-row indices and the byte
    offset immediately after this segment (start of the next segment, if any).
    ``runs_out`` receives the segment's runs, ``(start, length, is_rle)`` with
    ``start`` counted from the segment's first row (see decode_idf).

    ``bitpacked_add`` shifts this segment's bit-packed values onto a shared
    scale. Across the segments of one column the dictionary is GLOBAL but each
    segment stores bit-packed values relative to its OWN ``min_data_id``; adding
    ``segment.min_data_id - global_min`` lines every segment up with the shared
    dictionary. It is 0 for single-segment columns (the common case).
    """
    # primary_segment_size: uint64 (should be 16)
    ps_count = struct.unpack_from("<Q", buf, pos)[0]
    # Every count below is read straight off the wire. When an offset is even
    # slightly wrong they come back astronomically large and the loops then
    # allocate against them: one such column grew to 3.7 GB and never finished,
    # turning an edit into an unbounded hang. Bound each by what the buffer can
    # physically hold, and RAISE rather than truncate — the caller already knows
    # how to refuse an edit whose rows it cannot decode, whereas quietly short
    # data would rebuild the table wrong.
    if ps_count * 8 > len(buf) - pos:
        raise ValueError(
            f"IDF segment at byte {pos} declares {ps_count:,} primary entries, "
            f"more than the remaining {len(buf) - pos:,} bytes can hold")

    # Read primary segment entries.
    #
    # ps_count is the ALLOCATED CAPACITY of the primary array, not the number of
    # entries in use -- across the corpus it is always a power of two (16, 32,
    # 64, 256, 2048, 4096, 8192) while the used entries are far fewer. The real
    # entries end as soon as their run lengths add up to the segment's row
    # count; the slots after that hold sub-segment bytes, which read as
    # nonsensical (data_value, repeat) pairs.
    #
    # Reading the full capacity therefore summed garbage run lengths. It only
    # surfaced when the garbage was large: on MS_Employee_Hiring.pbix the
    # 1,290,259-row Employee table decoded fine for 13 columns but blew past the
    # sanity limit on 'date', 'Gender' and 'FP' (Gender summed to 93 billion
    # rows), failing the whole edit. Verified on all 16 columns of that table:
    # each reaches exactly 1,290,259 and then stops.
    primary_entries = []
    p = pos + 8
    total_rows = 0
    for _ in range(ps_count):
        dv = struct.unpack_from("<I", buf, p)[0]
        rv = struct.unpack_from("<I", buf, p + 4)[0]
        p += 8
        if dv == 0 and rv == 0:
            continue  # zero entry -- padding
        total_rows += rv
        if total_rows > _MAX_SEGMENT_ROWS:
            raise ValueError(
                f"IDF segment at byte {pos} expands to more than "
                f"{_MAX_SEGMENT_ROWS:,} rows; a VertiPaq segment holds at most "
                f"~1,048,576, so this run length is not real data")
        primary_entries.append((dv, rv))
        if seg_rows and total_rows >= seg_rows:
            break  # the segment's rows are complete; the rest is not entries

    # Advance past full primary segment (skip any remaining padding)
    p = pos + 8 + ps_count * 8

    # sub_segment_size: uint64 (word count)
    ss_word_count = struct.unpack_from("<Q", buf, p)[0]
    if ss_word_count * 8 > len(buf) - p:
        raise ValueError(
            f"IDF sub-segment at byte {p} declares {ss_word_count:,} words, "
            f"more than the remaining {len(buf) - p:,} bytes can hold")
    p += 8

    # Read sub-segment uint64 words (one unpack for all of them)
    sub_words = struct.unpack_from(f"<{ss_word_count}Q", buf, p) if ss_word_count else ()
    p += 8 * ss_word_count

    # Pre-decode the ENTIRE bit-packed sub-segment into one flat array. The
    # values for every bit-packed primary entry are stored contiguously here
    # (values_per_word per u64 word, low bits first), so a bit-packed entry
    # consumes the next `rv` of them by value-offset — NOT by whole words. The
    # earlier word-at-a-time approach discarded the unused tail of the last
    # word of each group, which misaligned every later group in a mixed segment.
    values_per_word = 64 // bit_width if bit_width > 0 else 0
    mask = (1 << bit_width) - 1 if bit_width > 0 else 0
    bitpacked_values: list[int] = []
    if values_per_word and sub_words:
        # value k of the flat array is bits [j*bw, (j+1)*bw) of word k // vpw,
        # j = k % vpw: unpack each bit position across all words at once and
        # interleave with a strided slice (same values as word-by-word).
        bitpacked_values = [0] * (len(sub_words) * values_per_word)
        for j in range(values_per_word):
            shift = j * bit_width
            bitpacked_values[j::values_per_word] = [(w >> shift) & mask for w in sub_words]
        if bitpacked_add:
            bitpacked_values = [v + bitpacked_add for v in bitpacked_values]

    # Decode primary entries. A primary entry is a bit-packed marker when
    # `data_value + bit_packed_offset == 0xFFFFFFFF` (Power BI stores each
    # successive marker as 0xFFFFFFFF minus the number of bit-packed values
    # already consumed), otherwise it is an RLE run of `data_value`.
    indices: list[int] = []
    bit_packed_offset = 0
    for dv, rv in primary_entries:
        if (dv + bit_packed_offset) & 0xFFFFFFFF == 0xFFFFFFFF:
            if runs_out is not None:
                runs_out.append((len(indices), rv, False))
            indices.extend(bitpacked_values[bit_packed_offset:bit_packed_offset + rv])
            bit_packed_offset += rv
        else:
            if runs_out is not None:
                runs_out.append((len(indices), rv, True))
            # RLE: repeat dv exactly rv times. Re-base absolute data_ids onto
            # the same relative scale as the bit-packed sub-segment values.
            indices.extend([dv - rle_base] * rv)

    return indices, p


# ---------------------------------------------------------------------------
# Value reconstruction helpers
# ---------------------------------------------------------------------------

class DAXDateTime(_datetime.datetime):
    """A datetime that remembers the EXACT OLE serial it was decoded from.

    .NET DateTime counts 100-nanosecond ticks; Python's datetime resolves to 1
    microsecond, ten times coarser. Converting the stored serial to a datetime
    therefore loses up to half a microsecond, and DAX routinely scales the
    serial straight back up: MS_Perf_Analyzer's `[start] * 86400000` turned that
    half-microsecond into 0.0005 ms, and `([end] - [start]) * 86400000` cancelled
    two of them into 113.3329700678587 against Desktop's 113.33359871059656.

    Carrying the original double costs one attribute per DISTINCT value (the
    column is dictionary-encoded, so not one per row) and makes the round trip
    exact. Everything that treats this as a datetime keeps working -- it IS one;
    arithmetic on it returns a plain datetime, which simply degrades to the
    rounded serial, exactly as before.
    """
    __slots__ = ('oa_serial',)
    # Annotation only -- no assignment, so __slots__ still governs storage.
    oa_serial: float


def _oa_date_to_python(oa_days: float):
    """Convert OLE Automation date (days since 1899-12-30) to Python datetime."""
    import datetime as _dt
    epoch = _dt.datetime(1899, 12, 30)
    try:
        dt = epoch + _dt.timedelta(days=oa_days)
        out = DAXDateTime(dt.year, dt.month, dt.day, dt.hour, dt.minute,
                          dt.second, dt.microsecond)
        out.oa_serial = float(oa_days)
        return out
    except (OverflowError, ValueError):
        return oa_days  # Return raw value if conversion fails


def _reconstruct_value_encoded(n, data_type: str):
    """Convert a VALUE-encoded numeric ``n`` to a Python-friendly value.

    Value encoding (DictionaryStorage.Type=2, no external dictionary) stores the
    scaled integer directly in the segment; the real value is
    ``n = (data_id + BaseId) / Magnitude`` (already applied by the caller). This
    then maps ``n`` to the column's declared type. Verified byte-for-byte against
    pbixray over the whole corpus (Int64 keys/counts, DateTime) — e.g. an OLE
    serial 45748 -> 2025-04-01.

    Magnitude is a common-factor COMPRESSION of the stored integer, not the
    decimal scale. A Decimal (fixed decimal / currency) column is stored as its
    value times 10,000 whichever way it is encoded, so it needs the same
    ``/ 10000`` the dictionary path applies in _reconstruct_value -- this
    branch returned ``float(n)`` and every value-encoded Decimal column read
    10,000x too large.

    Proved without Desktop by decoding the SAME 397-row AdventureWorks Product
    table out of two corpus files, one dictionary-encoded and one value-encoded:
        MS_AdventureWorks_Sales  Product[List Price]  2.29 .. 3578.27
        MS_AdventureWorks_DW     Product[List Price]  22900.0 .. 35782700.0
    Magnitude differs across the affected columns (1.0, 0.01, 0.0001, 1e-06) and
    the factor is 10,000 in every case, which is what rules Magnitude out.
    """
    if data_type == "DateTime":
        return _oa_date_to_python(n)
    if data_type == "Boolean":
        return bool(int(round(n)))
    if data_type == "Int64":
        return int(round(n))
    if data_type == "Decimal":
        return float(n) / 10000.0
    if data_type == "Float64":
        return float(n)
    return n


def _convert_dictionary(dict_values: list, data_type: str) -> list:
    """``_reconstruct_value(v, data_type, False)`` for every dictionary entry, in bulk."""
    if data_type == "Boolean":
        return list(map(bool, dict_values))
    if data_type == "DateTime":
        return [_oa_date_to_python(v) for v in dict_values]
    if data_type == "Decimal":
        return [v / 10000.0 for v in dict_values]
    if data_type == "Float64":
        return list(map(float, dict_values))
    if data_type == "Int64":
        return list(map(int, dict_values))
    return list(dict_values)  # String and anything else: as stored


def _reconstruct_value(dict_value, data_type: str, is_null: bool):
    """Convert a dictionary value back to a Python-friendly representation."""
    if is_null:
        return None
    if data_type == "String":
        return dict_value
    elif data_type == "Boolean":
        return bool(dict_value)
    elif data_type == "DateTime":
        return _oa_date_to_python(dict_value)
    elif data_type == "Decimal":
        return dict_value / 10000.0
    elif data_type == "Float64":
        return float(dict_value)
    elif data_type == "Int64":
        return int(dict_value)
    else:
        return dict_value


# ---------------------------------------------------------------------------
# High-level table reader
# ---------------------------------------------------------------------------

def read_table_from_abf(
    abf_bytes: bytes,
    table_name: str,
    metadata_db_bytes: bytes,
    include_calculated: bool = False,
    with_storage: bool = False,
) -> dict:
    """
    Read a full table from an ABF blob.

    Parameters
    ----------
    abf_bytes : bytes
        Decompressed ABF blob.
    table_name : str
        Name of the table to read.
    metadata_db_bytes : bytes
        Raw bytes of metadata.sqlitedb extracted from ABF.
    with_storage : bool
        Also return the table's physical layout as ``storage`` (below).

    Returns
    -------
    dict with keys:
        columns: list[str]  -- column names
        rows: list[list]    -- row data
        storage: dict       -- with ``with_storage`` only, when any column
            was decoded from an IDF: ``{'rows': n, 'segments': (records of
            each segment, ...), 'columns': {name: {'starts': array('q') of
            each run's first row, 'rle': bytes (1 = RLE run, 0 =
            bit-packed), 'enc': 'value' | 'hash', 'mag': Magnitude}}}``,
            and for a hash-encoded column with a dictionary 'dict': its
            entries in data-ID order (as decode_dictionary returns them)
            and 'dtype': the type name they reconstruct with.
            Rows are returned in storage order, so a row's index is its
            storage position. Power BI Desktop's storage engine adds a
            Double column along these runs (issue #243,
            pbix_mcp.dax.se_scan), and its formula engine reads a column's
            values in data-ID order where it iterates them on its own
            (DAXEngine._fe_fold_order); a column whose runs do not cover
            the rows exactly is left out.
    """
    from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file

    # Get column info from metadata
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    try:
        tmp_db.write(metadata_db_bytes)
        tmp_db.close()
        conn = sqlite3.connect(tmp_db.name)
        conn.row_factory = sqlite3.Row

        # Get table ID
        table_row = conn.execute(
            "SELECT ID FROM [Table] WHERE Name = ?", (table_name,)
        ).fetchone()
        if table_row is None:
            conn.close()
            raise ValueError(f"Table '{table_name}' not found in metadata")
        table_id = table_row["ID"]

        # AMO Column.Type: 1=Data, 2=Calculated, 3=RowNumber,
        # 4=CalculatedTableColumn. Desktop field parameters and calculated
        # tables store real VertiPaq data under Type=4, so excluding those read
        # such tables back EMPTY; RowNumber has no readable store and is skipped
        # by the file-matching below either way. Type=2 CALCULATED columns also
        # have stored values, but they are included only on request
        # (include_calculated) — the DataModel rebuild path re-materializes them
        # from their DAX, so handing them back as data there would duplicate the
        # column.
        # Also pull the DictionaryStorage encoding so we can decode VALUE-encoded
        # columns (DictionaryStorage.Type=2, no external .dictionary file):
        # BaseId + Magnitude reconstruct value = (data_id + BaseId) / Magnitude.
        columns = conn.execute(
            """SELECT c.ID, c.ExplicitName, c.ExplicitDataType, c.IsHidden,
                      c.InferredDataType, c.InferredName,
                      c.ColumnStorageID, c.Type,
                      ds.Type AS DSType, ds.BaseId AS DSBaseId,
                      ds.Magnitude AS DSMagnitude
               FROM [Column] c
               LEFT JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID
               LEFT JOIN DictionaryStorage ds ON ds.ID = cs.DictionaryStorageID
               WHERE c.TableID = ? AND c.Type IN (1, 3, 4)
               ORDER BY c.ID"""
            if not include_calculated else
            """SELECT c.ID, c.ExplicitName, c.ExplicitDataType, c.IsHidden,
                      c.InferredDataType, c.InferredName,
                      c.ColumnStorageID, c.Type,
                      ds.Type AS DSType, ds.BaseId AS DSBaseId,
                      ds.Magnitude AS DSMagnitude
               FROM [Column] c
               LEFT JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID
               LEFT JOIN DictionaryStorage ds ON ds.ID = cs.DictionaryStorageID
               WHERE c.TableID = ? AND c.Type IN (1, 2, 3, 4)
               ORDER BY c.ID""",
            (table_id,),
        ).fetchall()

        # Get partition info
        partition = conn.execute(
            "SELECT ID FROM [Partition] WHERE TableID = ? ORDER BY ID LIMIT 1",
            (table_id,),
        ).fetchone()

        conn.close()
    finally:
        os.unlink(tmp_db.name)

    if not columns:
        return {"columns": [], "rows": []}

    file_log = list_abf_files(abf_bytes)

    # Build a quick lookup for ABF files by partial path matching
    # Real PBIX file paths follow this convention:
    #   Dictionary:  {TableName} ({TableID}).tbl\0.{TableName} ({TableID}).{ColName} ({ColID}).dictionary
    #   IDF:         {TableName} ({TableID}).tbl\{PartID}.prt\0.{TableName} ({TableID}).{ColName} ({ColID}).0.idf
    #   IDFMETA:     same as IDF but .idfmeta
    # Our encoder uses:
    #   {TableName}.tbl\{PartNum}.prt\column.{ColName}
    #   {TableName}.tbl\{PartNum}.prt\column.{ColName}meta
    #   {TableName}.tbl\{PartNum}.prt\column.{ColName}.dict

    # Read each column's data
    col_data: list[tuple[str, str, "list | None"]] = []  # (col_name, data_type, values or None)
    # with_storage: each IDF column's runs, encoding and Magnitude, and the
    # segments' record counts (issue #243)
    col_layout: dict = {}
    seg_records: "tuple | None" = None
    # Columns whose VertiPaq files EXIST but fail to decode. These are genuine
    # data-loss situations (corrupt store, or a missing decoder dependency such
    # as xmhuffman for Huffman-compressed string dictionaries). We collect them
    # and raise AFTER the loop rather than silently returning a blank/dropped
    # column — silent data loss is the worst possible failure for this tool.
    decode_errors: list[tuple[str, str, str]] = []  # (col_name, stage, message)

    for col in columns:
        # Desktop's DATATABLE/manual calc-table columns store NULL in
        # ExplicitName with the real name in InferredName (field-parameter
        # columns carry both). A nameless column is unusable — skip it.
        col_name = col["ExplicitName"] or col["InferredName"]
        if col_name is None:
            continue
        col_id = col["ID"]
        amo_type = col["ExplicitDataType"]
        if amo_type == 1:
            # ExplicitDataType=1 = "automatic" (Desktop's calc-table columns);
            # the real storage type is in InferredDataType.
            amo_type = col["InferredDataType"] or 1
        data_type = _AMO_TO_TYPE_NAME.get(amo_type, "String")
        # DictionaryStorage.Type=2 => VALUE encoding (no external .dictionary):
        # values reconstruct from raw index + BaseId + Magnitude.
        ds_type = col["DSType"] if "DSType" in col.keys() else None
        ds_base_id = col["DSBaseId"] if "DSBaseId" in col.keys() else None
        ds_magnitude = col["DSMagnitude"] if "DSMagnitude" in col.keys() else None

        # Find column files in ABF using multiple matching strategies
        idf_entry = None
        meta_entry = None
        dict_entry = None

        # Strategy 1: Match by column ID (real PBIX files use IDs in paths)
        # e.g., ".ColName (1442)." in the path
        col_id_pattern = f"({col_id})"

        # Strategy 2: Match by column name within table context
        # For files generated by our encoder: "column.ColName"

        for entry in file_log:
            path = entry["Path"]

            # Skip H$ (hierarchy) and R$ (relationship) system table files
            if path.startswith("H$") or path.startswith("R$"):
                continue

            # Check if this file belongs to the right table.
            #   Real PBIX:  "<sanitized name> (TableID).tbl\..."
            #   Our encoder: "TableName.tbl\..."
            # Match on the TableID token "(TableID).tbl" rather than the name:
            # Power BI sanitizes '_', '-', '#', etc. to spaces in ABF paths (so
            # 'fct_Orders' -> 'fct Orders (14).tbl'), and calc / field-parameter
            # tables get a generic 'Table (id)' / 'Parameter (id)' folder — a
            # name match misses all of these and silently returns 0 columns.
            # The numeric TableID is stable across every one of those cases.
            is_table_file = (
                f"({table_id}).tbl" in path
                or path.startswith(f"{table_name}.tbl")
            )

            if not is_table_file:
                continue

            # Match by column ID in path (real PBIX format)
            # The ID pattern "(1027)" is unique to this column, so the
            # extra name guard added nothing -- except skipping the
            # files of a user column named "RowNumber" (issue #55).
            if col_id_pattern in path:
                if path.endswith(".idfmeta"):
                    meta_entry = entry
                elif path.endswith(".idf"):
                    idf_entry = entry
                elif path.endswith(".dictionary"):
                    dict_entry = entry
                continue

            # Match by column name (our encoder format)
            if f"column.{col_name}" in path:
                if path.endswith("meta"):
                    meta_entry = entry
                elif path.endswith(".dict"):
                    dict_entry = entry
                elif "column." in path and not path.endswith("meta") and ".dict" not in path and ".hidx" not in path:
                    idf_entry = entry

        if meta_entry is None:
            # Column might not have VertiPaq data (calculated column, etc.)
            col_data.append((col_name, data_type, None))
            continue

        # Read IDFMETA to get row_count and bit_width
        meta_bytes = read_abf_file(abf_bytes, meta_entry)
        try:
            meta_info = decode_idfmeta(meta_bytes)
        except Exception as e:
            decode_errors.append((col_name, "idfmeta", f"{type(e).__name__}: {e}"))
            col_data.append((col_name, data_type, None))
            continue

        row_count = meta_info["row_count"]

        # Multi-segment columns (import tables beyond one VertiPaq segment,
        # ~1,048,576 rows) carry one CS/SS block per segment. decode_idfmeta
        # returns only the first; parse them all so we can decode every segment.
        try:
            seg_meta_list = decode_idfmeta_segments(meta_bytes)
        except Exception:
            seg_meta_list = []
        if len(seg_meta_list) > 1:
            row_count = sum(s["records"] for s in seg_meta_list)

        # Skip the RowNumber system column, decided from the MODEL METADATA
        # (AMO Column.Type 3, or the reserved name) rather than from the
        # IDFMETA's `is_row_number`.
        #
        # That flag is inferred from a uint64 the encoder writes as 1 for a data
        # column, but Power BI Desktop leaves it 0 on plenty of ordinary
        # columns, so it does not mean "this is a RowNumber". Trusting it
        # dropped the column ENTIRELY and silently, because a None-valued
        # column is filtered out at the end of this function. Measured across
        # the 24-file corpus: 126 of 1121 user data columns (11.2%) were
        # discarded this way, including key columns that relationships depend
        # on -- IT_Support dim_Date[Date], dim_Clusters[Cluster_ID],
        # fact_IT_Support[Similarity_Score] -- in a file every existing check
        # reported as clean. The metadata is authoritative and free of guesses.
        # Type 3 IS the system row-number column; the extra name test also
        # discarded a user column legitimately called "RowNumber" (#55).
        if col["Type"] == 3:
            col_data.append((col_name, data_type, None))
            continue

        # Read dictionary
        dict_values: list = []
        if dict_entry is not None:
            dict_bytes_raw = read_abf_file(abf_bytes, dict_entry)
            try:
                _, dict_values = decode_dictionary(dict_bytes_raw)
            except Exception as e:
                decode_errors.append((col_name, "dictionary", f"{type(e).__name__}: {e}"))
                col_data.append((col_name, data_type, None))
                continue

        # Read IDF
        if idf_entry is not None and row_count > 0:
            idf_bytes_raw = read_abf_file(abf_bytes, idf_entry)
            bit_width = meta_info["bit_width"]
            if bit_width == 0:
                # Try to infer bit width from dictionary size
                n_distinct = len(dict_values) + (1 if meta_info["has_nulls"] else 0)
                if n_distinct <= 2:
                    bit_width = 1
                elif n_distinct > 0:
                    bit_width = _align_bit_width(max(1, math.ceil(math.log2(n_distinct))))
                else:
                    bit_width = 1

            # Re-base RLE runs (absolute data_ids) onto the same relative scale
            # as bit-packed values, so single-value / low-cardinality columns
            # (RLE-encoded by Power BI Desktop) decode correctly.
            _null_offset = 1 if meta_info["has_nulls"] else 0
            _rle_base = meta_info["min_data_id"] - _null_offset
            # For a multi-segment column the dictionary is shared but each
            # segment stores values relative to its own min_data_id; build
            # per-segment (bit_width, rle_base, bitpacked_add) so every segment
            # lands on the same global scale as segment 0 (= meta_info min).
            _seg_params = None
            if len(seg_meta_list) > 1:
                _gmin = seg_meta_list[0]["min_data_id"]
                _seg_params = [
                    (s["bit_width"] or bit_width, _gmin - _null_offset,
                     s["min_data_id"] - _gmin, s["records"])
                    for s in seg_meta_list
                ]
            runs: "list | None" = [] if with_storage else None
            try:
                indices = decode_idf(
                    idf_bytes_raw, bit_width, row_count,
                    rle_base=_rle_base, segments=_seg_params, runs_out=runs,
                )
            except Exception as e:
                decode_errors.append((col_name, "idf", f"{type(e).__name__}: {e}"))
                col_data.append((col_name, data_type, None))
                continue
            if runs is not None:
                value_enc = dict_entry is None and ds_type == 2
                col_layout[col_name] = (
                    runs, "value" if value_enc else "hash",
                    float(ds_magnitude) if value_enc and ds_magnitude else 1.0,
                    # the dictionary, in data-ID order: the order the
                    # formula engine reads the column's values in (#243)
                    None if value_enc or dict_entry is None else dict_values,
                    data_type)
                if seg_records is None:
                    seg_records = (tuple(s["records"] for s in seg_meta_list)
                                   if len(seg_meta_list) > 1 else (row_count,))

            # VALUE-encoded column (no external dictionary, DictionaryStorage.
            # Type=2): reconstruct value = (data_id + BaseId) / Magnitude.
            # `indices` are on the re-based scale (data_id - min_data_id +
            # null_offset), so data_id = idx + _rle_base and the real value is
            # (idx + _rle_base + BaseId) / Magnitude — using _rle_base (not the
            # raw min_data_id) keeps bit-packed and RLE runs consistent for a
            # nullable column. Verified byte-for-byte against pbixray across the
            # corpus (Int64 keys/counts, DateTime OLE dates, currency mag=10000,
            # score mag=1e9).
            if dict_entry is None and ds_type == 2:
                base = ds_base_id if ds_base_id is not None else 0
                mag = ds_magnitude if ds_magnitude else 1.0
                # Convert each DISTINCT stored number once, then map the rows
                # through it in C (a 3.3M-row date column holds a few thousand
                # dates; converting per row built 17.6M datetimes on one model).
                conv = {idx: (None if _null_offset and idx == 0  # the reserved blank/NULL slot
                              else _reconstruct_value_encoded((idx + _rle_base + base) / mag, data_type))
                        for idx in set(indices)}
                values: list = list(map(conv.__getitem__, indices))
                col_data.append((col_name, data_type, values))
                continue

            # Map indices to values (hash / dictionary encoding): convert each
            # dictionary entry once into a lookup indexed like the stored ids
            # (slot 0 is the blank when the column has nulls), then map the rows.
            has_nulls = meta_info["has_nulls"]
            null_offset = 1 if has_nulls else 0
            lut = [None] * null_offset + _convert_dictionary(dict_values, data_type)
            if indices and min(indices) >= 0 and max(indices) < len(lut):
                values = list(map(lut.__getitem__, indices))
            else:  # ids outside the dictionary read as blank, as before
                n_lut = len(lut)
                values = [lut[i] if 0 <= i < n_lut else None for i in indices]
            col_data.append((col_name, data_type, values))
        elif row_count == 0:
            col_data.append((col_name, data_type, []))
        else:
            col_data.append((col_name, data_type, None))

    # Fail LOUD if any column's VertiPaq files existed but could not be decoded.
    # Returning here would silently drop those columns (they read back blank),
    # which is exactly the "large String column silently vanished" data-loss
    # class. Surface it instead so the caller sees which columns failed and why.
    if decode_errors:
        details = "; ".join(f"'{n}' ({stage} — {msg})" for n, stage, msg in decode_errors)
        hint = ""
        if any("xmhuffman" in msg.lower() for _, _, msg in decode_errors):
            hint = (" Reading Huffman-compressed string dictionaries requires the "
                    "'xmhuffman' package — install it with `pip install xmhuffman`.")
        raise InvalidPBIXError(
            f"Failed to decode {len(decode_errors)} column(s) in table "
            f"'{table_name}': {details}. Refusing to return partial data because "
            f"the affected column(s) would silently read as blank.{hint}"
        )

    # Filter out columns with no data (None means we couldn't read it)
    valid_cols = [(name, dt, vals) for name, dt, vals in col_data if vals is not None]

    if not valid_cols:
        return {"columns": [], "rows": []}

    # Determine row count from first valid column
    n_rows = len(valid_cols[0][2]) if valid_cols else 0

    # Build rows: one transpose in C when every column has all the rows
    # (the usual case); shorter columns pad with None as before.
    col_names = [name for name, _, _ in valid_cols]
    if all(len(vals) == n_rows for _, _, vals in valid_cols):
        rows = list(map(list, zip(*(vals for _, _, vals in valid_cols))))
    else:
        rows = []
        for i in range(n_rows):
            row = []
            for _, _, vals in valid_cols:
                if i < len(vals):
                    row.append(vals[i])
                else:
                    row.append(None)
            rows.append(row)

    out: dict = {"columns": col_names, "rows": rows}
    if with_storage and col_layout:
        storage = _storage_layout(col_layout, col_names, n_rows, seg_records)
        if storage is not None:
            out["storage"] = storage
    return out


def _storage_layout(col_layout: dict, col_names: list, n_rows: int,
                    seg_records: "tuple | None") -> "dict | None":
    """read_table_from_abf's ``storage``: per returned column its runs as
    compact arrays -- a column whose runs do not cover the ``n_rows`` rows
    exactly is left out -- and the segments, when their records add up to
    ``n_rows`` (one segment of ``n_rows`` otherwise). 1,801 runs for the 15
    columns of a 199,999-row fact table; 168k for 13 segments of 12.6M rows.
    A hash-encoded column keeps the dictionary list decode_dictionary made
    ('dict', with its type name 'dtype'): one reference per distinct value,
    the values themselves shared with the rows for text, Int64 and Float64."""
    from array import array
    cols: dict = {}
    for name in col_names:
        got = col_layout.get(name)
        if got is None:
            continue
        runs, enc, mag = got[:3]
        if not runs or runs[0][0] != 0:
            continue
        ok = True
        nxt = 0
        for s, n, _r in runs:
            if s != nxt or n <= 0:
                ok = False
                break
            nxt = s + n
        if not ok or nxt != n_rows:
            continue
        cols[name] = {"starts": array("q", [s for s, _n, _r in runs]),
                      "rle": bytes(1 if r else 0 for _s, _n, r in runs),
                      "enc": enc, "mag": mag}
        if len(got) > 4 and got[3] is not None:
            cols[name]["dict"] = got[3]
            cols[name]["dtype"] = got[4]
    if not cols:
        return None
    segs = seg_records if seg_records and sum(seg_records) == n_rows else (n_rows,)
    return {"rows": n_rows, "segments": tuple(segs), "columns": cols}
