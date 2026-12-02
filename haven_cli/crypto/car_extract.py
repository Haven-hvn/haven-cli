"""CARv1 extraction and reassembly for Filecoin piece downloads.

When ``haven download`` fetches a piece by ``pieceCid`` (``bafkzcib…``) from
Filecoin Onchain Cloud (Synapse / FilBeam), the storage provider returns the
CARv1 archive created during upload rather than the raw FEE file:

  * Files <= 32 MiB are packed as a single raw block (``0x55``) in a CARv1
    envelope (``js-services/single-block-car.ts``).
  * Files > 32 MiB are chunked into a UnixFS DAG-PB (``0x70``) + raw-leaf
    (``0x55``) CARv1 archive (``filecoin-pin/core/unixfs``).

This module detects CARv1 archives and stream-extracts / reassembles the
underlying file payload to disk so ``fee.py`` always operates on the raw
FEE (FRC-0120) ciphertext stream with bounded memory.
"""

from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

import cbor2

_CODEC_DAG_PB = 0x70
_CODEC_RAW = 0x55
_UNIXFS_TYPE_DIRECTORY = 1


class CarExtractionError(ValueError):
    """Raised when a CARv1 archive is malformed or cannot be reassembled."""


def _read_uvarint_stream(fh: BinaryIO) -> tuple[int, int] | None:
    """Read an unsigned LEB128 varint from *fh*.

    Returns ``None`` on clean EOF at the first byte, or ``(value, byte_len)``.
    """
    value = 0
    shift = 0
    count = 0
    while True:
        b = fh.read(1)
        if not b:
            if count == 0:
                return None
            raise CarExtractionError("Truncated varint in CAR stream")
        byte = b[0]
        count += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value, count
        shift += 7
        if count >= 10:
            raise CarExtractionError("Varint exceeds 64-bit bound in CAR stream")


def _read_uvarint_bytes(buf: bytes, offset: int) -> tuple[int, int]:
    """Decode an unsigned LEB128 varint from *buf* at *offset*.

    Returns ``(value, next_offset)``.
    """
    value = 0
    shift = 0
    pos = offset
    n = len(buf)
    while pos < n:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value, pos
        shift += 7
        if pos - offset >= 10:
            raise CarExtractionError("Varint exceeds 64-bit bound")
    raise CarExtractionError("Truncated varint in buffer")


def _parse_cid_prefix(buf: bytes, offset: int = 0) -> tuple[bytes, int, int]:
    """Parse a CIDv0 or CIDv1 at ``buf[offset:]``.

    Returns ``(cid_bytes, codec, next_offset)``.
    """
    if offset + 2 <= len(buf) and buf[offset] == 0x12 and buf[offset + 1] == 0x20:
        end = offset + 34
        if end > len(buf):
            raise CarExtractionError("Truncated CIDv0 in CAR block")
        return bytes(buf[offset:end]), _CODEC_DAG_PB, end

    version, pos = _read_uvarint_bytes(buf, offset)
    if version != 1:
        raise CarExtractionError(f"Unsupported CID version in CAR: {version}")
    codec, pos = _read_uvarint_bytes(buf, pos)
    _mh_code, pos = _read_uvarint_bytes(buf, pos)
    mh_len, pos = _read_uvarint_bytes(buf, pos)
    if mh_len < 0 or pos + mh_len > len(buf):
        raise CarExtractionError("Truncated multihash in CIDv1")
    end = pos + mh_len
    return bytes(buf[offset:end]), codec, end


def _decode_tag42_cid(item: object) -> bytes:
    """Extract raw CID bytes from a DAG-CBOR Tag(42) root entry."""
    if not isinstance(item, cbor2.CBORTag) or item.tag != 42:
        raise CarExtractionError("CAR root is not a CBOR Tag(42) CID")
    raw = item.value
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 2 or raw[0] != 0x00:
        raise CarExtractionError("Invalid multibase prefix in CAR Tag(42) CID")
    cid_bytes, _codec, end = _parse_cid_prefix(bytes(raw), 1)
    if 1 + len(cid_bytes) != len(raw) or end != len(raw):
        raise CarExtractionError("Trailing bytes in CAR Tag(42) CID")
    return cid_bytes


def is_car_v1_prefix(prefix: bytes) -> bool:
    """Return True if *prefix* begins with a valid CARv1 header."""
    if len(prefix) < 10:
        return False
    try:
        header_len, pos = _read_uvarint_bytes(prefix, 0)
        if header_len <= 0 or header_len > 65536 or pos + header_len > len(prefix):
            return False
        header_bytes = prefix[pos:pos + header_len]
        fp = io.BytesIO(header_bytes)
        header = cbor2.CBORDecoder(fp).decode()
        if fp.tell() != len(header_bytes):
            return False
        if not isinstance(header, dict) or header.get("version") != 1:
            return False
        roots = header.get("roots")
        if not isinstance(roots, list) or len(roots) == 0:
            return False
        for r in roots:
            _decode_tag42_cid(r)
        return True
    except Exception:
        return False


def _decode_protobuf_fields(data: bytes) -> list[tuple[int, int, int | bytes]]:
    """Minimal protobuf wire decoder returning ``(field_number, wire_type, value)``."""
    fields: list[tuple[int, int, int | bytes]] = []
    pos = 0
    n = len(data)
    while pos < n:
        tag, pos = _read_uvarint_bytes(data, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise CarExtractionError("Invalid protobuf field number 0")
        if wire_type == 0:  # varint
            val, pos = _read_uvarint_bytes(data, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == 2:  # length-delimited
            length, pos = _read_uvarint_bytes(data, pos)
            if pos + length > n:
                raise CarExtractionError("Truncated protobuf length-delimited field")
            fields.append((field_num, wire_type, bytes(data[pos:pos + length])))
            pos += length
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise CarExtractionError("Truncated protobuf 64-bit field")
            fields.append((field_num, wire_type, bytes(data[pos:pos + 8])))
            pos += 8
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise CarExtractionError("Truncated protobuf 32-bit field")
            fields.append((field_num, wire_type, bytes(data[pos:pos + 4])))
            pos += 4
        else:
            raise CarExtractionError(f"Unsupported protobuf wire type {wire_type}")
    return fields


def _decode_dag_pb_node(block: bytes) -> tuple[list[bytes], bytes | None]:
    """Decode a DAG-PB ``PBNode`` into ``(child_cid_bytes_list, unixfs_data_or_none)``.

    PBNode schema:
      * field 2 (repeated PBLink): ``Hash`` = field 1 (bytes)
      * field 1 (optional bytes): ``Data`` (UnixFS Data protobuf)
    """
    links: list[bytes] = []
    node_data: bytes | None = None
    for field_num, wire_type, val in _decode_protobuf_fields(block):
        if field_num == 2 and wire_type == 2:
            assert isinstance(val, bytes)
            link_hash: bytes | None = None
            for lf_num, lf_wt, lf_val in _decode_protobuf_fields(val):
                if lf_num == 1 and lf_wt == 2:
                    assert isinstance(lf_val, bytes)
                    cid_b, _codec, end = _parse_cid_prefix(lf_val, 0)
                    if end != len(lf_val):
                        raise CarExtractionError("Invalid CID inside DAG-PB PBLink")
                    link_hash = cid_b
            if link_hash is None:
                raise CarExtractionError("DAG-PB PBLink missing Hash")
            links.append(link_hash)
        elif field_num == 1 and wire_type == 2:
            assert isinstance(val, bytes)
            node_data = val
    return links, node_data


def _decode_unixfs_data(data: bytes) -> tuple[int, bytes]:
    """Decode UnixFS ``Data`` protobuf into ``(data_type, inline_bytes)``.

    UnixFS Data schema:
      * field 1 (varint): ``Type`` (0=Raw, 1=Directory, 2=File, ...)
      * field 2 (bytes): ``Data`` (inline payload bytes, if any)
    """
    data_type = 2  # default File
    inline = b""
    for field_num, wire_type, val in _decode_protobuf_fields(data):
        if field_num == 1 and wire_type == 0:
            assert isinstance(val, int)
            data_type = val
        elif field_num == 2 and wire_type == 2:
            assert isinstance(val, bytes)
            inline = val
    return data_type, inline


def extract_car_file(car_path: str | Path, output_path: str | Path) -> bool:
    """If *car_path* is a CARv1 archive, extract its root file payload to *output_path*.

    Supports both single-block raw CARs and multi-block UnixFS DAG-PB CARs
    while streaming block payloads from disk (never buffering the full CAR in RAM).
    Atomically replaces *output_path* (which may equal *car_path*).

    Returns ``True`` if *car_path* was a CARv1 archive and was extracted,
    or ``False`` if *car_path* is not a CARv1 archive (left untouched).
    """
    src_path = Path(car_path)
    dst_path = Path(output_path)

    with src_path.open("rb") as probe:
        prefix = probe.read(4096)
    if not is_car_v1_prefix(prefix):
        return False

    # Index block positions in the CAR file: cid_bytes -> (codec, data_offset, data_length)
    block_index: dict[bytes, tuple[int, int, int]] = {}
    with src_path.open("rb") as fh:
        hdr_varint = _read_uvarint_stream(fh)
        if hdr_varint is None:
            raise CarExtractionError("Empty CAR file")
        hdr_len, _ = hdr_varint
        hdr_bytes = fh.read(hdr_len)
        if len(hdr_bytes) != hdr_len:
            raise CarExtractionError("Truncated CAR header")
        header = cbor2.loads(hdr_bytes)
        roots = [_decode_tag42_cid(r) for r in header["roots"]]
        root_cid = roots[0]

        while True:
            blk_varint = _read_uvarint_stream(fh)
            if blk_varint is None:
                break
            section_len, _ = blk_varint
            if section_len <= 0:
                raise CarExtractionError("Zero-length block section in CAR")
            section_start = fh.tell()
            cid_probe = fh.read(min(128, section_len))
            if not cid_probe:
                raise CarExtractionError("Truncated block CID in CAR")
            cid_bytes, codec, cid_len = _parse_cid_prefix(cid_probe, 0)
            data_offset = section_start + cid_len
            data_len = section_len - cid_len
            if data_len < 0:
                raise CarExtractionError("Negative block payload length in CAR")
            block_index[cid_bytes] = (codec, data_offset, data_len)
            fh.seek(data_offset + data_len)
            if fh.tell() > src_path.stat().st_size:
                raise CarExtractionError("Truncated block payload in CAR")

    if root_cid not in block_index:
        raise CarExtractionError("CAR archive is missing its root block")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dst_path.parent), prefix=dst_path.name + ".car-extract.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)

    def _copy_range(src_fh: BinaryIO, dst_fh: BinaryIO, offset: int, length: int) -> None:
        src_fh.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = src_fh.read(min(262_144, remaining))
            if not chunk:
                raise CarExtractionError("Unexpected EOF while reading CAR block payload")
            dst_fh.write(chunk)
            remaining -= len(chunk)

    def _walk(cid_b: bytes, src_fh: BinaryIO, dst_fh: BinaryIO, visited: set[bytes]) -> None:
        if cid_b in visited:
            raise CarExtractionError("Cycle detected in UnixFS DAG")
        if cid_b not in block_index:
            raise CarExtractionError(f"CAR missing referenced block {cid_b.hex()[:16]}…")
        codec, data_offset, data_len = block_index[cid_b]
        if codec == _CODEC_RAW:
            _copy_range(src_fh, dst_fh, data_offset, data_len)
            return
        if codec != _CODEC_DAG_PB:
            # Treat unknown leaf codecs as raw bytes if no DAG-PB structure applies
            _copy_range(src_fh, dst_fh, data_offset, data_len)
            return

        if data_len > 4 * 1024 * 1024:
            raise CarExtractionError("DAG-PB node exceeds 4 MiB safety limit")
        src_fh.seek(data_offset)
        node_bytes = src_fh.read(data_len)
        if len(node_bytes) != data_len:
            raise CarExtractionError("Truncated DAG-PB node in CAR")

        links, unixfs_raw = _decode_dag_pb_node(node_bytes)
        next_visited = visited | {cid_b}

        if unixfs_raw:
            ufs_type, inline_data = _decode_unixfs_data(unixfs_raw)
            if ufs_type == _UNIXFS_TYPE_DIRECTORY:
                if not links:
                    raise CarExtractionError("UnixFS directory node in CAR has no links")
                for child in links:
                    _walk(child, src_fh, dst_fh, next_visited)
                return
            if inline_data:
                dst_fh.write(inline_data)

        for child in links:
            _walk(child, src_fh, dst_fh, next_visited)

    try:
        with src_path.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
            _walk(root_cid, src_fh, dst_fh, set())
        os.replace(tmp_path, dst_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise

    return True


def extract_car_bytes(data: bytes) -> bytes:
    """If *data* is a CARv1 archive in memory, return its reassembled file bytes; else return *data*."""
    if not is_car_v1_prefix(data[:4096]):
        return data
    with tempfile.TemporaryDirectory() as tmpdir:
        p = Path(tmpdir) / "blob.car"
        p.write_bytes(data)
        extract_car_file(p, p)
        return p.read_bytes()


__all__ = [
    "CarExtractionError",
    "is_car_v1_prefix",
    "extract_car_file",
    "extract_car_bytes",
]
