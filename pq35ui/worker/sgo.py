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


# MK60EC1 ABS SGOs use the same SGML container, carrying the RAM flash driver
# (0x000600), application (0x610000), ECC (0xA02000), metadata (0xDF8xxx), and
# commit marker (0xFFFF00).
MK60EC1_PART = re.compile(r"(?<![A-Z0-9])(1K0907379[A-Z0-9]{1,3})(?![A-Z0-9])", re.I)
MK60EC1_PART_VER = re.compile(r"(1K0907379[A-Z0-9]{1,3})[_ ]+([0-9]{4})", re.I)
MK60EC1_APP_BASE = 0x610000


def inspect_mk60ec1_sgo(path: str) -> dict:
    """Validate and describe an offline MK60EC1 SGO without modifying it.

    Verifies the SGO global checksum, per-block CRC16s, RAM driver CRC32
    residue, required H46 sections, and the joint main+ECC CRC32 trailer.
    """
    import zlib

    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise ValueError(f"Cannot read the selected SGO: {exc}") from exc
    if not data.startswith(MAGIC):
        raise ValueError("Selected file is not an SGO container.")
    if len(data) < 0x31:
        raise ValueError("Selected SGO file is truncated.")

    stored_global = _w32(data, 0x15)
    computed_global = ((sum(data[:0x15]) + sum(data[0x19:])) - 1) & 0xFFFFFFFF
    if stored_global != computed_global:
        raise ValueError(
            f"SGO global checksum mismatch: stored 0x{stored_global:08X} != computed 0x{computed_global:08X}")

    try:
        parts = sections(data, strict=True)
    except (IndexError, struct.error, ValueError) as exc:
        raise ValueError(f"The MK60EC1 SGO section table is invalid: {exc}") from exc
    if not parts:
        raise ValueError("The MK60EC1 SGO contains no firmware sections.")

    # Check stored per-block CRC16 (low 16 bits of CRC32 over decoded payload).
    pos = _w32(data, 0x29) + _w32(data, _w32(data, 0x29)) + 4
    for address, payload in parts:
        stored_crc16 = int.from_bytes(data[pos + 19:pos + 21], "big")
        enc_len = _w32(data, pos + 0x15)
        calc_crc16 = zlib.crc32(payload) & 0xFFFF
        if calc_crc16 != stored_crc16:
            raise ValueError(
                f"SGO block checksum mismatch at 0x{address:06X}: "
                f"stored 0x{stored_crc16:04X} != computed 0x{calc_crc16:04X}")
        pos += 0x19 + enc_len

    by_addr = {address: payload for address, payload in parts}
    for required, label in (
        (0x000600, "RAM flash driver (0x000600)"),
        (MK60EC1_APP_BASE, "main application (0x610000)"),
        (0xA02000, "ECC block (0xA02000)"),
        (0xFFFF00, "commit block (0xFFFF00)"),
    ):
        if required not in by_addr:
            raise ValueError(f"The MK60EC1 SGO is missing the {label} section.")

    ram_payload = by_addr[0x000600]
    if len(ram_payload) < 8 or (zlib.crc32(ram_payload) & 0xFFFFFFFF) != 0x2144DF1C:
        raise ValueError("The MK60EC1 SGO RAM driver CRC32 residue check failed.")

    main_payload = by_addr[MK60EC1_APP_BASE]
    ecc_payload = by_addr[0xA02000]
    if len(ecc_payload) < 8:
        raise ValueError("The MK60EC1 SGO ECC block is truncated.")
    joint_stored = int.from_bytes(ecc_payload[-4:], "little")
    joint_computed = zlib.crc32(main_payload + ecc_payload[:-4]) & 0xFFFFFFFF

    # Prefer the part/version embedded in the flashed 0xDF801E/0xDF8103 data
    # sections (which is what the ECU reports after flashing), then filename,
    # then the SGML IDENT header.
    ident_text = b"".join(by_addr.get(a, b"") for a in (0xDF801E, 0xDF8103)).decode("ascii", "ignore")
    decoded_header = bytes(b ^ 0xFF for b in data[:0x400]).decode("ascii", "ignore")
    part = version = None
    for text in (ident_text, source.name, decoded_header):
        match = MK60EC1_PART_VER.search(text)
        if match:
            part, version = match.group(1).upper(), match.group(2)
            break
    if not part:
        for text in (ident_text, source.name, decoded_header):
            match = MK60EC1_PART.search(text)
            if match:
                part = match.group(1).upper()
                break
    if not version:
        for text in (source.name, decoded_header):
            ver_match = re.search(r"1K0907379[A-Z0-9]{1,3}[_ ]+([0-9]{4})", text, re.I)
            if ver_match:
                version = ver_match.group(1)
                break
    if not part:
        raise ValueError("Selected SGO is not a recognized 1K0907379xx MK60EC1 file.")
    if not version:
        raise ValueError("The MK60EC1 SGO does not include a recognizable four-digit version.")

    header_match = MK60EC1_PART_VER.search(decoded_header)
    header_part = header_match.group(1).upper() if header_match else None
    header_version = header_match.group(2) if header_match else None

    regions = []
    for address, payload in parts:
        if address == 0x600:
            name = "ram_driver"
        elif address == MK60EC1_APP_BASE:
            name = "application"
        elif address == 0xA02000:
            name = "ecc"
        elif address == 0xFFFF00:
            name = "commit"
        else:
            name = "metadata"
        regions.append({"address": address, "length": len(payload), "region": name})

    return {
        "kind": "mk60ec1",
        "source_name": source.name,
        "part": part,
        "version": version,
        "header_part": header_part,
        "header_version": header_version,
        "size": len(data),
        "total_transfer_size": sum(len(payload) for _, payload in parts),
        "sha256": hashlib.sha256(data).hexdigest(),
        "app_base": MK60EC1_APP_BASE,
        "app_length": len(main_payload),
        "joint_crc32_valid": joint_stored == joint_computed,
        "joint_crc32_stored": joint_stored,
        "joint_crc32_computed": joint_computed,
        "sections": regions,
    }


MK60E1_PART = re.compile(r"(?<![A-Z0-9])(8J0(?:910|614)517[A-Z0-9]{0,3})(?![A-Z0-9])", re.I)
MK60E1_PART_VER = re.compile(r"(8J0(?:910|614)517[A-Z0-9]{0,3})[_ ]+([0-9]{4})", re.I)


def inspect_mk60e1_sgo(path: str) -> dict:
    """Validate and describe an offline MK60E1 SGO (8J0910517/8J0614517)."""
    from flasher.controllers.mk60e1.flash import (
        RAM_DRIVER_ADDR, SGO_APP_ADDR, SGO_EEPROM_MIN, SGO_HIGH_FLASH_MIN,
        SGO_HIGH_FLASH_MAX, SGO_LOW_FLASH_MIN, SGO_LOW_FLASH_MAX, parse_sgo,
    )

    source = Path(path)
    parsed = parse_sgo(source)
    blocks = parsed["blocks"]
    by_addr = {b["addr"]: b for b in blocks}

    # Ident metadata may sit in the SGML header/filename (e.g. 8J0910517A_0030)
    # and the calibration metadata block (0xDF8173, e.g. 8J0614517G).
    raw = source.read_bytes()
    decoded_header = bytes(b ^ 0xFF for b in raw[:0x400]).decode("ascii", "ignore")
    ident_text = b"".join(
        b["payload"] for b in blocks if 0xDF8000 <= b["addr"] <= 0xDFFFFF
    ).decode("ascii", "ignore")

    part = version = None
    for text in (source.name, parsed["header_filename"], decoded_header, ident_text):
        match = MK60E1_PART_VER.search(text)
        if match:
            part, version = match.group(1).upper(), match.group(2)
            break
    if not part:
        for text in (source.name, parsed["header_filename"], decoded_header, ident_text):
            match = MK60E1_PART.search(text)
            if match:
                part = match.group(1).upper()
                break
    if not version:
        sv = str(parsed.get("short_version", "")).strip()
        if re.fullmatch(r"[0-9]{4}", sv):
            version = sv
    if not part:
        raise ValueError("Selected SGO is not a recognized 8J0910517/8J0614517 MK60E1 file.")
    if not version:
        raise ValueError("The MK60E1 SGO does not include a recognizable four-digit version.")

    hw_match = MK60E1_PART.search(ident_text)
    hardware_part = hw_match.group(1).upper() if hw_match else None

    regions = []
    has_aux_encrypted = False
    for b in blocks:
        addr = b["addr"]
        if addr == RAM_DRIVER_ADDR:
            name = "ram_driver"
        elif addr == SGO_APP_ADDR:
            name = "application"
        elif (SGO_LOW_FLASH_MIN <= addr <= SGO_LOW_FLASH_MAX
              or SGO_HIGH_FLASH_MIN <= addr <= SGO_HIGH_FLASH_MAX
              or addr >= SGO_EEPROM_MIN):
            name = "aux_protected"
            has_aux_encrypted = True
        else:
            name = "metadata"
        regions.append({"address": addr, "length": len(b["payload"]), "region": name})

    app_payload = by_addr[SGO_APP_ADDR]["payload"]
    return {
        "kind": "mk60e1",
        "source_name": source.name,
        "part": part,
        "version": version,
        "hardware_part": hardware_part,
        "size": parsed["size"],
        "total_transfer_size": sum(len(b["payload"]) for b in blocks),
        "sha256": parsed["sha256"],
        "sa2": parsed["sa2"],
        "app_base": 0x10000,
        "app_length": len(app_payload),
        "has_aux_encrypted": has_aux_encrypted,
        "sections": regions,
    }
