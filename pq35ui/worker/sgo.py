"""Convert an EPS SGO (SGML Object File) into a 384 KiB CPU-linear image.

Container layout and decoding follow unpack_firmware_sgos.py in
DSparks156x/pq-flasher (a fork of Willem Melching's pq-flasher, MIT License,
Copyright (c) 2021 Willem Melching): a header,
a metadata block, then sections of (24-bit address, 24-bit length, payload)
whose payload is XORed with 0xFF and optionally run-length coded ("BCB").
Areas no section covers stay 0xFF, exactly as that converter produces.

Steer-dataset SGOs (a 0x5E block, no code) become a 4 KiB dataset file; any 0x5D
block or low-address records they carry are left out. Gen2 (<3000) datasets
are refused. Only PQ35 EPS racks are accepted. Other controllers' SGOs (for example
5N1909144 PQ46 racks, whose sections lie above 0x60000) are refused.
"""
import hashlib
import re
import struct
from pathlib import Path

MAGIC = b"SGML Object File"
EPS_IMAGE_SIZE = 0x60000
PQ35_EPS_PART = re.compile(rb"(?:1K0|8J0|1K1|1T0|3C0)909144[A-Z]{0,2}")


def is_sgo(path) -> bool:
    try:
        with open(path, "rb") as stream:
            return stream.read(len(MAGIC)) == MAGIC
    except OSError:
        return False


def _w32(data, pos):
    return struct.unpack_from("<I", data, pos)[0]


def _w24(data, pos):
    return int.from_bytes(data[pos:pos + 3], "big")


def _bcb(payload: bytes, length: int) -> bytes:
    start = payload.find(b"\x1A\x01")
    if start < 0:
        return payload[:length]
    pos = start + 2
    out = bytearray()
    while pos + 2 <= len(payload):
        word = struct.unpack_from(">H", payload, pos)[0]
        pos += 2
        kind, count = word >> 14, word & 0x3FFF
        if kind == 0:  # literal run
            out += payload[pos:pos + count]
            pos += count
        elif kind == 1:  # repeated byte
            out += payload[pos:pos + 1] * count
            pos += 1
        elif kind == 3:  # end
            break
    return bytes(out[:length])


def sections(data: bytes, *, strict=False) -> list:
    if not data.startswith(MAGIC):
        raise ValueError("Not an SGO file")
    meta_start = _w32(data, 0x29)
    total = _w32(data, 0x2D)
    pos = meta_start + _w32(data, meta_start) + 4
    if strict and not (0x31 <= meta_start < pos <= total <= len(data)):
        raise ValueError("Invalid SGO metadata bounds")
    result = []
    while pos < min(total, len(data)):
        if strict and pos + 0x19 > total:
            raise ValueError("Truncated SGO section header")
        address, length, packed = _w24(data, pos), _w24(data, pos + 4), data[pos + 3]
        size = _w32(data, pos + 0x15)
        if strict and (not length or pos + 0x19 + size > total):
            raise ValueError(f"Invalid SGO section bounds at {address:#x}")
        blob = bytes(b ^ 0xFF for b in data[pos + 0x19:pos + 0x19 + size])
        payload = _bcb(blob, length) if packed == 1 else blob[:length]
        if strict and len(payload) != length:
            raise ValueError(f"Truncated SGO section at {address:#x}")
        result.append((address, payload))
        pos += 0x19 + size
        if len(result) > 512:
            raise ValueError("Implausible SGO: too many sections")
    return result


def header_name(data: bytes) -> str:
    text = bytes(b ^ 0xFF for b in data[:0x200])
    names = re.findall(rb"[\x20-\x7e]{6,}", text)
    return names[0].decode() if names else ""


DATASET_START, DATASET_SIZE = 0x5E000, 0x1000
CONFIG_START = 0x5D000
FLASH_START = 0x0A000
CRC_MARKER = bytes.fromhex("78563412")


def _dataset_only(parts) -> bool:
    """A steer-dataset SGO: a 0x5E block and no firmware code. Some (v074N...)
    also carry a 0x5D block and two small low-address records; only 0x5E is used."""
    has_dataset = any(a == DATASET_START and len(p) == DATASET_SIZE for a, p in parts)
    code = [a for a, _ in parts if FLASH_START <= a < EPS_IMAGE_SIZE
            and a not in (DATASET_START, CONFIG_START)]
    return has_dataset and not code


def convert_eps(path: str, out: str) -> dict:
    data = Path(path).read_bytes()
    parts = sections(data)
    if _dataset_only(parts):
        dataset = next(p for a, p in parts if a == DATASET_START)
        if dataset[-8:-4] == CRC_MARKER:
            raise ValueError(
                "This is a steer dataset for firmware below 3000 (its CRC marker sits at the "
                "end of the block). 0x5E datasets are only flashed onto 3000+ firmware.")
        Path(out).write_bytes(dataset)
        ignored = [f"0x{a:05X}" for a, _ in parts if a != DATASET_START]
        return {"out": str(Path(out).resolve()), "sections": len(parts), "kind": "dataset",
                "source_name": header_name(data), "part": "0x5E steer dataset",
                "ignored_sections": ignored}
    image = bytearray(b"\xFF" * EPS_IMAGE_SIZE)
    for address, payload in parts:
        if address + len(payload) > EPS_IMAGE_SIZE:
            raise ValueError(
                f"This SGO writes to 0x{address:06X}, outside a PQ35 EPS rack's 384 KiB. "
                "It's for a different controller.")
        image[address:address + len(payload)] = payload
    part = PQ35_EPS_PART.search(bytes(image))
    if not part:
        covered = sum(len(p) for a, p in parts if a >= FLASH_START)
        if covered < 0x10000:
            spans = ", ".join(f"{len(p)} bytes at 0x{a:05X}" for a, p in parts if a >= FLASH_START)
            raise ValueError(f"This SGO only patches part of the firmware ({spans}). "
                             "Partial firmware SGOs aren't supported; use a full one.")
        raise ValueError("This SGO doesn't contain a PQ35 EPS rack (1K0/8J0 909 144) firmware.")
    Path(out).write_bytes(bytes(image))
    return {"out": str(Path(out).resolve()), "sections": len(parts),
            "source_name": header_name(data), "part": part.group().decode()}


# MK60EC1 ABS SGOs use the same SGML container, but their sections are in a
# different address space from EPS firmware. This reader only reports metadata;
# it deliberately does not produce a flattened image or write the input.
MK60EC1_PART = re.compile(r"(?<![A-Z0-9])1K0907379(BS|CC)(?![A-Z0-9])", re.I)
MK60EC1_APP_BASE = 0x610000


def inspect_mk60ec1_sgo(path: str) -> dict:
    """Validate and describe an offline MK60EC1 BS/CC SGO without modifying it.

    `sections` reports the original address ranges. `app_*` describes the main
    application section at 0x610000; other regions remain independently listed.
    Raises ValueError with a user-facing explanation for unsuitable input.
    """
    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise ValueError(f"Cannot read the selected SGO: {exc}") from exc
    if not data.startswith(MAGIC):
        raise ValueError("Selected file is not an SGO container.")

    # The XOR-decoded header carries the canonical SGML filename and version.
    # Also inspect the user-supplied basename as fallback for stripped headers.
    decoded_header = bytes(b ^ 0xFF for b in data[:0x400]).decode("ascii", "ignore")
    candidates = [decoded_header, source.name]
    matches = [MK60EC1_PART.search(candidate.upper()) for candidate in candidates]
    matches = [match for match in matches if match]
    if not matches:
        raise ValueError("Selected SGO is not a recognized 1K0907379BS/CC MK60EC1 file.")
    variants = {match.group(1).upper() for match in matches}
    if len(variants) != 1:
        raise ValueError("SGO filename and embedded part number disagree.")
    variant = variants.pop()
    version_match = re.search(r"1K0907379(?:BS|CC)_([0-9]{4})", decoded_header, re.I)
    if not version_match:
        version_match = re.search(r"1K0907379(?:BS|CC)_([0-9]{4})", source.name, re.I)
    if not version_match:
        raise ValueError("The MK60EC1 SGO does not include a recognizable four-digit version.")

    try:
        parts = sections(data, strict=True)
    except (IndexError, struct.error, ValueError) as exc:
        raise ValueError(f"The MK60EC1 SGO section table is invalid: {exc}") from exc
    if not parts:
        raise ValueError("The MK60EC1 SGO contains no firmware sections.")
    app_parts = [(address, payload) for address, payload in parts
                 if address == MK60EC1_APP_BASE]
    if len(app_parts) != 1:
        raise ValueError("The MK60EC1 SGO must contain one main application section at 0x610000.")

    regions = []
    for address, payload in parts:
        if address == 0x600:
            name = "ram_driver"
        elif address == MK60EC1_APP_BASE:
            name = "application"
        elif address == 0xA02000:
            name = "data_flash"
        else:
            name = "metadata"
        regions.append({"address": address, "length": len(payload), "region": name})

    return {
        "kind": "mk60ec1",
        "source_name": source.name,
        "part": f"1K0907379{variant}",
        "version": version_match.group(1),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "app_base": MK60EC1_APP_BASE,
        "app_length": len(app_parts[0][1]),
        "sections": regions,
    }
