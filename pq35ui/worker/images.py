"""Offline image checks and flash-range planning. Never touches CAN."""
import hashlib
import os
import re
from pathlib import Path

from flasher.controllers.registry import get_family

HALDEX = "haldex-gen4"
EPS = "pq-eps"
BCM = "pq-bcm"
ABS = "mk60ec1"
ABS_E1 = "mk60e1"
MED17 = "engine"  # Bosch MED17.5 engine ECU (module 0x01); its own checksum/geometry module

# (key, label, start, end, hint).
PRESETS = {
    HALDEX: (
        ("tables", "Tuning tables only (B0F6)", 0x30000, 0x3FFFF,
         "Only the calibration block. Anti-brick patches are not re-sent."),
        ("full", "Full application", 0x18000, 0x4FFFF,
         "All four blocks, with the anti-brick patches."),
    ),
    EPS: (  # in order of preference; the first one allowed is the default
        ("dataset", "0x5E steer dataset", 0x5E000, 0x5EFFF,
         "Steering assist dataset only."),
        ("config", "0x5D configuration block", 0x5D000, 0x5DFFF,
         "Where the HCA patch and most settings live."),
        ("full", "Full firmware", 0x0A000, 0x5FFFF,
         "Firmware, configuration and dataset."),
    ),
}
# The BCM application window (0x780000..0x7FBFFF) did not move; only the image
# geometry grew to a full 1 MiB (0x700000-based). guess_family keys off the
# whole-file size, so a 1 MiB file is the BCM.
FULL = {HALDEX: (0x18000, 0x4FFFF), EPS: (0x0A000, 0x5FFFF), BCM: (0x780000, 0x7FBFFF)}
SIZES = {0x50000: HALDEX, 0x60000: EPS, 0x1000: EPS, 0x100000: BCM}
HALDEX_BLOCKS = ((0x18000, 0x1FFFF), (0x20000, 0x2FFFF), (0x30000, 0x3FFFF), (0x40000, 0x4FFFF))


def _prepare(family: str, data: bytes, start: int, end: int, *, correct_checksum=False,
             simulator_mode=False) -> dict:
    patches = get_family(family).patches()
    return patches.prepare_image(data, start, end, simulator_mode=simulator_mode,
                                 correct_checksums=correct_checksum)


def _summary(metadata: dict) -> dict:
    keep = ("start_addr", "end_addr", "size", "checksum", "source_kind", "end_marker",
            "known_patches", "selection_policy", "simulator_mode", "bench_only",
            "correct_checksums", "input_checksum_mismatches", "dataset_crcs", "sectors")
    summary = {key: metadata[key] for key in keep if key in metadata}
    summary["patches"] = metadata.get("patches", [])
    summary["prepared_sha256"] = metadata.get("prepared_sha256", "").upper()
    return summary


def _part_numbers(data: bytes) -> list:
    found = re.findall(rb"(?:0BR|0AY|0BS|1K0|8J0|8P0)[0-9]{6}[A-Z]{0,2}", data)
    return sorted({part.decode() for part in found})


def guess_family(data: bytes):
    return SIZES.get(len(data))


DATASET_CRC_MARKER = bytes.fromhex("78563412")


def inspect_image(path: str, family: str = None, ecu_part: str = None,
                  ecu_version: str = None, driver: str = None) -> dict:
    """What is this file, is it intact, and does it belong to the connected ECU?"""
    if family == ABS:
        return _inspect_abs_sgo(path, ecu_part)
    if family == ABS_E1:
        return _inspect_abs_e1(path, ecu_part)
    if family == MED17:
        return _inspect_med17(path, ecu_part)
    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    guessed = guess_family(data)
    result = {
        "path": str(Path(path).resolve()),
        "name": Path(path).name,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest().upper(),
        "guessed_family": guessed,
        "part_numbers": _part_numbers(data),
        "checks": [],
    }
    checks = result["checks"]

    def check(key, ok, label, detail="", level=None):
        checks.append({"key": key, "ok": ok, "label": label, "detail": detail,
                       "level": level or ("ok" if ok else "error")})

    if guessed is None:
        check("size", False, "Unknown file size",
              f"{len(data)} bytes doesn't match any supported module image.")
        return result
    check("size", True, "Size OK", f"{len(data) // 1024} KiB")
    if family and guessed != family:
        check("family", False, "Wrong module",
              f"This looks like a {_family_label(guessed)} image, not {_family_label(family)}.")
        return result
    family = family or guessed

    if family == BCM:
        return _inspect_bcm(result, data, check, ecu_part, image_path=path, driver=driver)

    dataset_file = family == EPS and len(data) == 0x1000
    if dataset_file and data[-8:-4] == DATASET_CRC_MARKER:
        # Gen2 layout: the CRC marker ends the 0x5E block. Those racks (below
        # 3000) don't take 4 KiB datasets.
        check("dataset", False, "Dataset for firmware below 3000",
              "Gen2 steer datasets aren't flashed as a 4 KiB block. Datasets work on racks "
              "with firmware 3000 or newer.")
        return result
    start, end = FULL[family]
    if dataset_file:
        start, end = 0x5E000, 0x5EFFF
    try:
        prepared = _prepare(family, data, start, end)
        check("checksums", True, "Internal checksums valid")
        result["metadata"] = _summary(prepared["metadata"])
    except ValueError as exc:
        message = str(exc)
        if "checksum" in message.lower() or "crc" in message.lower():
            check("checksums", False, "Internal checksums wrong", message)
            try:
                prepared = _prepare(family, data, start, end, correct_checksum=True)
                result["metadata"] = _summary(prepared["metadata"])
                result["correctable"] = True
            except ValueError:
                pass
        else:
            check("checksums", False, "Image rejected", message)
    if family == EPS:
        firmware = eps_firmware(data)
        ids = eps_dataset_ids(data)
        if firmware:
            result["firmware"] = {"part": firmware[0], "version": firmware[1]}
            check("firmware", True, f"Firmware {firmware[1]}", firmware[0], level="info")
        if ids:
            result["dataset_ids"] = ids
            if all(i == "000" for i in ids):
                check("dataset", True, "Placeholder dataset 000",
                      "Factory firmware without a real steer dataset.", level="warning")
            else:
                check("dataset", True, f"Dataset {ids[0]}", "", level="info")
        known = (result.get("metadata") or {}).get("known_patches") or {}
        for name, status in known.items():
            if status not in ("stock", "mismatch"):
                label = f"Patch: {name}" + ("" if status == "applied" else f" ({status})")
                check("patch:" + name, True, label, status, level="info")

    if dataset_file:
        # A dataset carries no part number; what matters is the rack's firmware.
        module = _version(ecu_version)
        if module is not None and module >= 3000:
            check("ecu", True, f"Fits this rack (firmware {module})", "Datasets need 3000+.")
        elif module is not None:
            check("ecu", False, "Needs firmware 3000 or newer",
                  f"This rack runs {module}; 0x5E datasets need 3000 or newer.")
        return result

    if ecu_part:
        _part_check(check, family, data, result["part_numbers"], ecu_part)
    return result


def _base(part: str) -> str:
    """'1K0909144R' -> '1K0909144': the hardware part without the version suffix."""
    return part[:9]


def _part_check(check, family, data, found, ecu_part):
    """Same base part number: fine (a suffix is just another version).
    Different base: a crossflash, which needs further steps and is blocked unless
    explicitly allowed on the Flash page."""
    ecu = ecu_part.replace(" ", "").upper()
    image = None
    if family == EPS:
        firmware = eps_firmware(data)  # the identity in the 0x5D block, not code strings
        image = firmware[0] if firmware else None
    if image is None:
        candidates = [p for p in found if _base(p) == _base(ecu)] or found
        image = candidates[0] if candidates else None
    if image is None:
        check("ecu", False, "Part number not found in image",
              "Can't confirm this image belongs to the connected ECU.", level="warning")
    elif image == ecu:
        check("ecu", True, "Matches connected ECU", ecu)
    elif _base(image) == _base(ecu):
        check("ecu", True, f"Same part, version {image[9:] or '-'} (ECU {ecu[9:] or '-'})",
              f"Image is {image}, the connected ECU is {ecu}. Same hardware, different "
              "software version.")
    else:
        check("crossflash", False, f"Crossflash: {image} onto {ecu}",
              f"This image is for {image}; the connected ECU is {ecu}. Flashing a different "
              "part number needs further steps and is blocked unless you allow a crossflash "
              "under advanced options.")


def _family_label(family: str) -> str:
    return {HALDEX: "Haldex Gen4", EPS: "EPS rack", BCM: "BCM"}.get(family, family)


def _bcm():
    from flasher.controllers.pq_bcm import flash as bcm_flash
    return bcm_flash


def _bcm_sectors_present(bcm, data: bytes) -> list:
    """Sector starts in the full-span image that hold non-blank (non-0xFF) data."""
    present = []
    for start in bcm.pflash_sector_starts():
        off = start - bcm.BCM_IMAGE_BASE
        if any(b != 0xFF for b in data[off:off + bcm.PFLASH_SECTOR]):
            present.append(start)
    return present


def _looks_like_driver_name(name: str) -> bool:
    """Filenames that name the known-good RAM driver (tried before any .bin)."""
    low = name.lower()
    return "driver" in low and ("003800" in low or "ram" in low)


def _driver_search_folders(image_path):
    """Folders to auto-discover a RAM driver in, in priority order.

    The image's own folder comes first (the driver usually ships beside the
    image). PQ35_BCM_DRIVER may name an extra driver file or a module folder to
    search as well (the operator's standing driver location)."""
    folders = []
    if image_path:
        parent = Path(image_path).resolve().parent
        if parent.is_dir():
            folders.append(parent)
    extra = os.environ.get("PQ35_BCM_DRIVER", "").strip()
    if extra:
        candidate = Path(extra)
        if candidate.is_dir():
            folders.append(candidate.resolve())
        elif candidate.parent.is_dir():
            folders.append(candidate.parent.resolve())
    unique, seen = [], set()
    for folder in folders:
        key = str(folder).lower()
        if key not in seen:
            seen.add(key)
            unique.append(folder)
    return unique


def _bcm_driver_candidates(bcm, image_path):
    """Driver-sized .bin files worth trying, driver-named ones first.

    Only files of exactly DRIVER_LEN bytes are considered, so prepare_driver
    never has to read a 1 MiB image to reject it."""
    extra = os.environ.get("PQ35_BCM_DRIVER", "").strip()
    candidates = []
    if extra and Path(extra).is_file():
        candidates.append(Path(extra).resolve())
    for folder in _driver_search_folders(image_path):
        try:
            found = sorted(folder.glob("*.bin"))
        except OSError:
            continue
        for path in found:
            try:
                if path.is_file() and path.stat().st_size == bcm.DRIVER_LEN:
                    candidates.append(path.resolve())
            except OSError:
                continue
    unique, seen = [], set()
    for path in candidates:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            unique.append(path)
    unique.sort(key=lambda p: (not _looks_like_driver_name(p.name), str(p).lower()))
    return unique


def _resolve_bcm_driver(bcm, image_path, driver) -> dict:
    """Locate and verify the separate RAM-driver .bin a BCM flash needs.

    An explicit selection always wins (and is reported even when it fails to
    verify); otherwise the image folder and the configured driver folder are
    searched for a file prepare_driver accepts. Returns a dict the UI threads
    back through as the flash `driver` parameter."""
    if driver:
        path = Path(driver)
        if not path.is_file():
            return {"found": False, "explicit": True, "path": str(driver),
                    "error": f"The chosen driver file does not exist: {driver}"}
        try:
            prepared = bcm.prepare_driver(str(path))
        except Exception as exc:
            return {"found": False, "explicit": True, "path": str(path.resolve()),
                    "error": str(exc)}
        return {"found": True, "explicit": True, "path": str(path.resolve()),
                "sha256": bcm.DRIVER_SHA256, "size": prepared["metadata"]["size"]}
    for path in _bcm_driver_candidates(bcm, image_path):
        try:
            prepared = bcm.prepare_driver(str(path))
        except Exception:
            continue
        return {"found": True, "explicit": False, "path": str(path),
                "sha256": bcm.DRIVER_SHA256, "size": prepared["metadata"]["size"]}
    return {"found": False, "explicit": False, "path": None}


def _inspect_bcm(result, data, check, ecu_part, image_path=None, driver=None) -> dict:
    """BCM images are full-span (0x700000..0x7FFFFF, 0x100000 bytes / 1 MiB,
    boot-block padded; the application lives at 0x780000..0x7FBFFF). We can
    validate size/layout and the part number, but not recompute the module's
    CRC32 table here; the patch tooling owns that. We also confirm the separate
    RAM-driver .bin (download #1) is present and verified, since the loader
    cannot flash a single application page without it."""
    bcm = _bcm()
    present = _bcm_sectors_present(bcm, data)
    result["metadata"] = {
        "start_addr": bcm.PFLASH_REGION[0], "end_addr": bcm.PFLASH_REGION[1],
        "size": bcm.PFLASH_REGION[1] - bcm.PFLASH_REGION[0] + 1,
        "image_base": bcm.BCM_IMAGE_BASE, "image_size": bcm.BCM_IMAGE_SIZE,
        "present_sectors": ["0x%06X" % s for s in present],
        "sector_count": len(bcm.pflash_sector_starts()),
    }
    if present:
        check("sectors", True, f"{len(present)} programmable sector(s) with data",
              "Only the application P-Flash is written; the boot block is never touched.",
              level="info")
    parts = result["part_numbers"]
    if ecu_part:
        want = ecu_part.replace(" ", "").upper()
        if any(p.replace(" ", "").upper().startswith(want[:10]) for p in parts):
            check("ecu", True, "Matches connected BCM", ecu_part)
        elif parts:
            check("ecu", False, f"Image part {parts[0]} vs ECU {ecu_part}",
                  "Different part number; confirm this image belongs to this BCM.",
                  level="warning")

    driver_info = _resolve_bcm_driver(bcm, image_path, driver)
    result["driver"] = driver_info
    if driver_info["found"]:
        check("driver", True, "RAM driver found and verified",
              f"{Path(driver_info['path']).name} "
              f"({driver_info['size']} bytes), staged as download #1 before the first "
              "application page.", level="ok")
    elif driver_info.get("explicit"):
        check("driver", False, "Driver file failed verification",
              driver_info.get("error")
              or "The chosen file is not the known-good BCM RAM driver.", level="error")
    else:
        check("driver", False, "RAM driver missing",
              "This image cannot be flashed without the separate driver .bin. Put the "
              "known-good 918-byte driver (driver_ram_003800.bin) next to this image, or "
              "choose it on the Flash page.", level="error")
    return result


def _plan_bcm(data, reference) -> dict:
    """Plan a BCM flash by sector. The recommended option is "changed sectors
    only" when a reference (prior full-span image / backup) is supplied; the
    full application (all 31 sectors) is always offered. The boot block is never
    programmed."""
    bcm = _bcm()
    options = []
    notes = ["Only application P-Flash sectors are written. The boot block "
             "(0x7FC000..0x7FFFFF) is protected by the loader and never touched."]
    changes = None
    reference_path = None

    ref = Path(reference).read_bytes() if reference and Path(reference).is_file() else None
    if ref is not None and len(ref) == len(data):
        reference_path = str(reference)
        changed = bcm.changed_sectors(data, ref, base=bcm.BCM_IMAGE_BASE)
        changes = [{"start": s, "end": s + bcm.PFLASH_SECTOR - 1} for s in changed]
        if changed:
            lo, hi = changed[0], changed[-1] + bcm.PFLASH_SECTOR - 1
            options.append({
                "key": "changed", "label": "Changed sectors only",
                "start": lo, "end": hi, "size": len(changed) * bcm.PFLASH_SECTOR,
                "hint": f"Just the {len(changed)} sector(s) that differ from your backup.",
                "valid": True, "sectors": list(changed),
                "metadata": {"sectors": ["0x%06X" % s for s in changed]}})

    # We never flash padding. The boot block is refused outright; blank (all-0xFF)
    # sectors are never written (that would just erase the module). Normal use
    # writes only the pages the patch changed. "Every data sector" exists only to
    # restore a blank/bricked module from a known-good full image, and is never
    # recommended because it rewrites unchanged pages too.
    present = _bcm_sectors_present(bcm, data)
    recovery = {
        "key": "recovery", "label": f"Full recovery — every data sector ({len(present)})",
        "start": present[0] if present else bcm.PFLASH_REGION[0],
        "end": (present[-1] + bcm.PFLASH_SECTOR - 1) if present else bcm.PFLASH_REGION[1],
        "size": len(present) * bcm.PFLASH_SECTOR,
        "hint": "Only for restoring a blank/bricked module from a known-good full image. "
                "Rewrites unchanged pages too; blank padding and the boot block are still skipped.",
        "valid": bool(present), "sectors": present, "recovery_only": True,
        "metadata": {"sectors": [f"0x{s:06X}" for s in present]}}

    if any(o["key"] == "changed" for o in options):
        recommended, reason = "changed", (
            f"Writes only the {len(changes)} page(s) that differ from the stock reference.")
        options.append(recovery)
    elif changes == []:
        recommended, reason = None, "This image is identical to the reference; flashing changes nothing."
        recovery.update(valid=False, reason="No sectors differ from the reference.")
        options.append(recovery)
    else:
        # No reference: never auto-pick a whole-image write. Patched pages only.
        recommended = None
        reason = ("Choose the stock full-span image the BCM currently runs as the reference, and "
                  "only the pages your patch changed are written. No reference? Pick the patched "
                  "pages yourself with the command line (--bcm-sector). Padding is never flashed.")
        options.append(recovery)
        notes.append("The BCM can't be read back, so there's no on-module diff. Normal flashing "
                     "writes only changed pages; 'Full recovery' is just for a blank module.")
    return {"family": BCM, "options": options, "reference": reference_path,
            "changes": changes, "recommended": recommended, "reason": reason,
            "notes": notes, "needs_dataset": False}


def _changed_ranges(new: bytes, old: bytes, low: int, high: int) -> list:
    ranges = []
    index = low
    while index <= high:
        if new[index] == old[index]:
            index += 1
            continue
        first = index
        while index <= high and new[index] != old[index]:
            index += 1
        ranges.append((first, index - 1))
    return ranges


def known_patches(data: bytes):
    if len(data) != 0x60000:
        return {}
    return get_family(EPS).patches().known_patches(data)


def eps_firmware(data: bytes):
    """(part, version) a full EPS image was built for, from the identity string
    in its 0x5D block (code region as a fallback). None for a dataset file."""
    if len(data) != 0x60000:
        return None
    pattern = rb"([0-9A-Z]{3}909144[A-Z]{0,2}) ?\x00?(\d{4})"
    match = re.search(pattern, data[0x5D000:0x5E000]) or re.search(pattern, data)
    return (match.group(1).decode(), match.group(2).decode()) if match else None


def eps_dataset_ids(data: bytes):
    """The three dataset ID strings of a gen3 0x5E dataset ("000" = factory placeholder)."""
    offset = 0x794 if len(data) == 0x1000 else 0x5E794 if len(data) == 0x60000 else None
    if offset is None:
        return None
    ids = data[offset:offset + 12].split(b"\x00")[:3]
    if len(ids) != 3 or not all(len(i) == 3 and i.isdigit() for i in ids):
        return None
    return [i.decode() for i in ids]


def _version(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _option(family, data, preset, correct_checksum, simulator_mode):
    key, label, start, end, hint = preset
    option = {"key": key, "label": label, "start": start, "end": end, "hint": hint,
              "size": end - start + 1}
    try:
        prepared = _prepare(family, data, start, end, correct_checksum=correct_checksum,
                            simulator_mode=simulator_mode)
        option.update(valid=True, metadata=_summary(prepared["metadata"]))
    except ValueError as exc:
        option.update(valid=False, reason=str(exc))
    return option


def _inspect_abs_sgo(path, ecu_part):
    from .sgo import inspect_mk60ec1_sgo

    if Path(path).suffix.lower() != ".sgo":
        raise ValueError("Choose an MK60EC1 .sgo package.")
    sgo = inspect_mk60ec1_sgo(path)
    part, version = sgo["part"], sgo["version"]
    checks = [
        {"key": "family", "ok": True, "label": "MK60EC1 SGO",
         "detail": f"{part} · {version} ({len(sgo['sections'])} sections)", "level": "ok"},
    ]
    correctable = False
    if sgo["joint_crc32_valid"]:
        checks.append({"key": "checksums", "ok": True, "label": "Internal checksums valid",
                       "detail": f"Joint main+ECC CRC32 0x{sgo['joint_crc32_stored']:08X} OK",
                       "level": "ok"})
    else:
        correctable = True
        checks.append({
            "key": "checksums", "ok": False, "label": "Internal checksums wrong",
            "detail": (f"H46 joint main+ECC CRC32 is stale (stored 0x{sgo['joint_crc32_stored']:08X}, "
                       f"computed 0x{sgo['joint_crc32_computed']:08X})."),
            "level": "error",
        })
    if sgo.get("header_part") and (
            sgo["header_part"] != part or sgo.get("header_version") != version):
        checks.append({
            "key": "donor_header", "ok": True, "label": "Custom SGO build",
            "detail": (f"SGML header names {sgo['header_part']} {sgo.get('header_version') or ''}; "
                       f"flashed data carries {part} {version}."),
            "level": "info",
        })
    checks.append({
        "key": "scope", "ok": True, "label": "Full SGO package",
        "detail": "Stages RAM driver, erases and flashes application + ECC + metadata.",
        "level": "info",
    })
    if ecu_part and ecu_part.upper() != part:
        checks.append({"key": "crossflash", "ok": False, "label": f"Crossflash: {part} onto {ecu_part}",
                       "detail": f"This package is for {part}; the connected ECU is {ecu_part}.",
                       "level": "error"})
    return {"path": str(Path(path).resolve()), "name": Path(path).name,
            "size": sgo["size"], "sha256": sgo["sha256"].upper(), "guessed_family": ABS,
            "part_numbers": [part], "checks": checks, "metadata": sgo,
            "correctable": correctable,
            "firmware": {"part": part, "version": version}}


def _inspect_abs_e1(path, ecu_part):
    from flasher.controllers.mk60e1.flash import (
        APPLICATION_START, DEFAULT_LOADER, is_sgo_file, prepare_image,
    )
    from .sgo import inspect_mk60e1_sgo

    src = Path(path)
    if is_sgo_file(src):
        sgo = inspect_mk60e1_sgo(str(src))
        part, version = sgo["part"], sgo["version"]
        checks = [
            {"key": "family", "ok": True, "label": "MK60E1 SGO",
             "detail": f"{part} · {version} ({len(sgo['sections'])} sections, SA2 {sgo['sa2'] or 'none'})",
             "level": "ok"},
            {"key": "checksums", "ok": True, "label": "SGO checksums valid",
             "detail": "Global container checksum and per-section CRC-16 checks passed.",
             "level": "ok"},
        ]
        if sgo.get("hardware_part"):
            checks.append({
                "key": "hw_part", "ok": True, "label": f"Embedded metadata: {sgo['hardware_part']}",
                "detail": f"0xDF8xxx metadata names {sgo['hardware_part']} · package {part} {version}.",
                "level": "info",
            })
        if sgo.get("has_aux_encrypted"):
            checks.append({
                "key": "aux_sections", "ok": True, "label": "Contains auxiliary protected blocks",
                "detail": "Includes 0x604000/0x608000/0x6B0000/0x6B4000/0xE00004 alongside plaintext 0x610000 app and 0x000388 driver.",
                "level": "info",
            })
        if not DEFAULT_LOADER.confirmed:
            checks.append({
                "key": "loader_gate", "ok": True, "label": "Live flash gated (TS1BAA00020 unconfirmed)",
                "detail": DEFAULT_LOADER.note, "level": "warning",
            })
        if ecu_part:
            ecu_prefix = ecu_part.replace(" ", "").upper()[:9]
            if ecu_prefix not in ("8J0910517", "8J0614517"):
                checks.append({"key": "crossflash", "ok": False,
                               "label": f"Crossflash: {part} onto {ecu_part}",
                               "detail": f"This package is for MK60E1 ({part}); the connected ECU is {ecu_part}.",
                               "level": "error"})
        hw_part = sgo.get("hardware_part")
        part_nums = [part] + ([hw_part] if hw_part and hw_part != part else [])
        return {"path": str(src.resolve()), "name": src.name,
                "size": sgo["size"], "sha256": sgo["sha256"].upper(), "guessed_family": ABS_E1,
                "part_numbers": part_nums,
                "checks": checks, "metadata": sgo, "correctable": False,
                "firmware": {"part": part, "version": version}}

    data = src.read_bytes()
    prepared = prepare_image(data, APPLICATION_START)
    meta = prepared["metadata"]
    checks = [
        {"key": "size", "ok": True, "label": "Size OK",
         "detail": f"{len(data) // 1024} KiB MK60E1 CPU image (0x10000..0x{meta['end_addr']:05X})",
         "level": "ok"},
    ]
    if not DEFAULT_LOADER.confirmed:
        checks.append({
            "key": "loader_gate", "ok": True, "label": "Live flash gated (TS1BAA00020 unconfirmed)",
            "detail": DEFAULT_LOADER.note, "level": "warning",
        })
    return {"path": str(src.resolve()), "name": src.name,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest().upper(),
            "guessed_family": ABS_E1, "part_numbers": _part_numbers(data),
            "checks": checks, "metadata": meta}


def _inspect_med17(path, ecu_part):
    """Validate a 2 MiB MED17.5 image (geometry + the on-ECU checksum gate the
    Customer Bootloader re-checks) without modifying it. No patches module: the
    offline medc17 tool owns the four checksum layers; this only validates."""
    from flasher.controllers.med17 import checksums as cs

    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    checks = []

    def add(key, ok, label, detail="", level=None):
        checks.append({"key": key, "ok": ok, "label": label, "detail": detail,
                       "level": level or ("ok" if ok else "error")})

    result = {"path": str(Path(path).resolve()), "name": Path(path).name,
              "size": len(data), "sha256": hashlib.sha256(data).hexdigest().upper(),
              "guessed_family": MED17, "part_numbers": _part_numbers(data), "checks": checks}
    if len(data) != cs.IMAGE_SIZE:
        add("size", False, "Wrong size",
            f"{len(data)} bytes; a MED17 image is {cs.IMAGE_SIZE // 1024} KiB (2 MiB).")
        return result
    add("size", True, "Size OK", f"{len(data) // 1024} KiB (2 MiB)")

    results = cs.validate_checksums(data)
    if not results:
        add("checksums", False, "Not a MED17 image", "No Bosch block anchors found.")
        return result
    bad = [c for c in results if not c.valid]
    if bad:
        add("checksums", False, "Internal checksums wrong",
            f"{len(bad)} of {len(results)} structures invalid: "
            + ", ".join(f"{c.block_name}/{c.algorithm}" for c in bad))
        result["correctable"] = True  # the medc17 tool / --correct-checksum can repair these
    else:
        add("checksums", True, "Internal checksums valid",
            f"{len(results)} block structures OK (the bootloader will accept this)")

    # A MED17 image carries both the hardware/base number (e.g. 8P0907115Q) and
    # the vehicle part (e.g. 8J0907115AE). Report every one; the real flash gate
    # (med17.flash.validate_controller) enforces the 8J0907115xx match on the ECU.
    parts = []
    for m in re.finditer(rb"[0-9A-Z]{3}907115[0-9A-Z]{0,3}", data):
        found = m.group().decode()
        if found not in parts:
            parts.append(found)
    part = parts[-1] if parts else None
    if parts:
        add("part", True, "ECU part " + ", ".join(parts), level="info")
        result["part_numbers"] = parts
        if ecu_part:
            ecu = ecu_part.replace(" ", "").upper()
            if not any(_base(ecu) == _base(p) for p in parts):
                add("crossflash", False, "Different part number",
                    f"Connected ECU {ecu_part} · image {', '.join(parts)}")
    result["metadata"] = {"part": part, "parts": parts, "size": len(data), "sha256": cs.sha256(data),
                          "image_base": cs.IMAGE_BASE,
                          "blocks_ok": len(results) - len(bad), "blocks_total": len(results)}
    return result


def _plan_med17(data):
    """Flash options for a MED17 image. Ranges are CPU addresses (0x800xxxxx);
    the resident loader expands a range to the whole OBD sectors it covers, so
    every option is sector-aligned. FBL / reserved / blank are not OBD-flashable
    (BSL/BDM only) and are never offered."""
    from flasher.controllers.med17 import checksums as cs

    def opt(key, label, start, end, hint):
        return {"key": key, "label": label, "start": start, "end": end,
                "size": end - start + 1, "valid": True, "hint": hint}

    cal_lo, cal_hi = cs.CALIBRATION_REGION
    options = [
        # ASW#1 + cal + ASW#0 — the full flashable application (covers code + tune).
        opt("application", "Full application (ASW#1 + cal + ASW#0)", 0x80020000, 0x80177FFF,
            "Every OBD application sector — covers all code and calibration changes."),
        opt("calibration", "Calibration only", cal_lo, cal_hi,
            "Just the tuning dataset (file 0x40000–0x7FFFF)."),
    ]
    for sector in cs.SECTORS:
        if sector.obd and sector.name != "cal":
            options.append(opt(
                f"sector:{sector.name}", f"Sector: {sector.name}", sector.start, sector.end,
                f"{sector.region} — file 0x{sector.start - cs.IMAGE_BASE:06X}"
                f"..0x{sector.end - cs.IMAGE_BASE:06X}"))
    return {"family": MED17, "recommended": "application",
            "reason": "The resident loader erases/flashes whole OBD sectors; the full "
                      "application covers ASW#1, calibration and ASW#0.",
            "options": options}


def plan_flash(path: str, family: str, reference: str = None, correct_checksum=False,
               simulator_mode=False, ecu_version=None, patched_from: str = None,
               recovery=False) -> dict:
    if family == ABS:
        sgo = _inspect_abs_sgo(path, None)["metadata"]
        size = sgo["app_length"]
        total = sgo.get("total_transfer_size") or size
        return {"family": ABS, "recommended": "full",
                "reason": "Flashes all sections from the H46 SGO (RAM driver, application, ECC, metadata).",
                "options": [{"key": "full", "label": "Full SGO package",
                             "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                             "valid": True,
                             "hint": f"Programs all {len(sgo['sections'])} SGO sections in sequence."}]}
    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    if family == MED17:
        return _plan_med17(data)
    if family == BCM:
        return _plan_bcm(data, reference)
    if family == EPS:
        source = Path(patched_from).read_bytes() if patched_from and Path(patched_from).is_file() else None
        return _plan_eps(data, ecu_version, correct_checksum, source, recovery)
    return _plan_haldex(data, reference, correct_checksum, simulator_mode)


def _patched_blocks(data: bytes, source) -> set:
    """Blocks the patches in ``data`` live in: from the diff against the image it
    was patched from when known, else from the patches it has applied."""
    if source is not None and len(source) == len(data):
        return set(_changed_blocks(data, source, 0x5E000 if len(data) == 0x1000 else 0))
    if len(data) != 0x60000:
        return set()
    gain_presets = getattr(get_family(EPS).patches(), "GAIN_PRESETS", {})
    return {0x5E000 if name in gain_presets else 0x5D000
            for name, status in (known_patches(data) or {}).items() if status == "applied"}


def _plan_eps(data, ecu_version, correct_checksum, source=None, recovery=False) -> dict:
    """EPS racks can't be read back, so there is no diff. Which blocks may be
    written depends on the module's firmware:
      0x5E dataset   firmware 3000+, and not the factory placeholder dataset
      0x5D config    firmware 3000+, and only onto the exact version it was built for
      full firmware  modules on 2901 or newer (older upgrades aren't understood yet)
    Patches pick the block that carries them; ``source`` is the image they were
    applied to, when the Flash page patched it.
    """
    module = _version(ecu_version)
    firmware = eps_firmware(data)
    image_version = _version(firmware[1]) if firmware else None
    ids = eps_dataset_ids(data)
    placeholder = bool(ids) and all(i == "000" for i in ids)
    presets = {p[0]: p for p in PRESETS[EPS]}
    options = []
    notes = []

    dataset = _option(EPS, data, presets["dataset"], correct_checksum, False)
    if dataset["valid"]:
        if module is None:
            dataset.update(valid=False, reason="The module's firmware is unknown (not identified).")
        elif module < 3000:
            dataset.update(valid=False, reason=f"0x5E datasets need firmware 3000 or newer; "
                                               f"this module runs {module}.")
        elif placeholder:
            dataset.update(valid=False, reason="This image's dataset is the factory placeholder "
                                               "(000), not a real steer dataset.")
    if ids and not placeholder:
        dataset["hint"] += f" Dataset {ids[0]}."
    options.append(dataset)

    if len(data) == 0x60000:
        config = _option(EPS, data, presets["config"], correct_checksum, False)
        if config["valid"]:
            if image_version is None:
                config.update(valid=False, reason="Can't tell which firmware this image's 0x5D "
                                                  "block was built for.")
            elif module is None:
                config.update(valid=False, reason="The module's firmware is unknown (not identified).")
            elif module < 3000:
                # The flasher refuses partial-region flashes below 3000.
                config.update(valid=False, reason=(
                    f"This module runs {module}; below 3000 only full firmware can be flashed."))
            elif module != image_version:
                config.update(valid=False, reason=(
                    f"0x5D blocks only fit the firmware they were built for: this image is "
                    f"{image_version}, the module runs {module}."))
        options.append(config)

        full = _option(EPS, data, presets["full"], correct_checksum, False)
        if full["valid"] and module is not None and module < 2901:
            full.update(valid=False, reason=(
                f"This module runs {module}. Upgrading from firmware below 2901 needs more "
                "investigation and isn't supported yet."))
        if full["valid"] and module is None:
            full["hint"] += " The module's current firmware is unknown (recovery)."
        options.append(full)
        if full["valid"] and placeholder:
            notes.append("This is a factory firmware with the placeholder 000 dataset. After a "
                         "full flash the rack still needs a real steer dataset: flash one straight "
                         "after (a 4 KiB dataset file, or the 0x5E block of a full image).")

    recommended = next((o for o in options if o["valid"]), None)
    applied = [name for name, status in (known_patches(data) or {}).items() if status == "applied"]
    blocks = _patched_blocks(data, source)
    by_key = {o["key"]: o for o in options}
    covers = {"dataset": {0x5E000}, "config": {0x5D000}}
    if blocks:
        # Patches are only delivered by writing the block that carries them.
        fits = [o for o in options if o["valid"] and blocks <= covers.get(o["key"], blocks)]
        if fits:
            recommended = fits[0]
        for key, block in covers.items():
            option = by_key.get(key)
            missing = sorted(blocks - block)
            if option and option["valid"] and missing:
                option["hint"] += (" Leaves out the patched "
                                   + " and ".join(f"0x{b >> 12:X}" for b in missing)
                                   + " block: write that too, in a second flash.")
    if recommended is None:
        reason = "Nothing in this image can be written to this module."
    elif source is not None and not blocks:
        reason = "The patches didn't change anything in this image."
    elif blocks and len(blocks) > 1 and recommended["key"] == "full":
        reason = ("Your patches change both the 0x5D configuration block and the 0x5E dataset. "
                  "The full firmware writes both in one flash. You can also write the 0x5D block "
                  "and the 0x5E dataset one after the other.")
    elif blocks and recommended["key"] == "full":
        reason = ("The patched " + " and ".join(f"0x{b >> 12:X}" for b in sorted(blocks))
                  + " block can't be written on its own to this module (see below), so the whole "
                    "firmware is written.")
    elif blocks and not blocks <= covers.get(recommended["key"], blocks):
        reason = ("Your patches change " + " and ".join(f"0x{b >> 12:X}" for b in sorted(blocks))
                  + f", but {recommended['label']} is the only option this module allows. "
                  "Check the hints below.")
    elif recommended["key"] == "dataset" and blocks:
        reason = "The patches are in the 0x5E dataset, so only the steer dataset is written."
    elif recommended["key"] == "dataset":
        reason = "Only the steer dataset is written. Firmware and configuration stay as they are."
    elif recommended["key"] == "config" and blocks:
        reason = ("The patches are in the 0x5D block" + (f" ({', '.join(applied)})" if applied else "")
                  + ", so that block is written.")
    elif recommended["key"] == "config":
        reason = "Same firmware as the module, so only the 0x5D configuration block is written."
    else:
        reason = "The whole firmware is written."
    return {"family": EPS, "options": options, "reference": None, "changes": None,
            "recommended": recommended["key"] if recommended else None, "reason": reason,
            "notes": notes,
            "needs_dataset": placeholder and any(o["key"] == "full" and o["valid"] for o in options),
            "firmware": {"part": firmware[0], "version": firmware[1]} if firmware else None,
            "dataset_ids": ids}


def _plan_haldex(data, reference, correct_checksum, simulator_mode) -> dict:
    """The full application is always the default. Smaller ranges are offered
    (under advanced options in the UI) only when they cover every byte that
    differs from the module's last known image."""
    options = [_option(HALDEX, data, p, correct_checksum, simulator_mode)
               for p in PRESETS[HALDEX]]
    full = next(o for o in options if o["key"] == "full")
    plan = {"family": HALDEX, "options": options, "reference": None, "changes": None,
            "notes": [], "needs_dataset": False}
    reason = "The full application is written."
    ref_data = Path(reference).read_bytes() if reference and Path(reference).is_file() else None
    if ref_data is not None and len(ref_data) == len(data):
        low, high = FULL[HALDEX]
        new = data
        if full["valid"]:
            new = _prepare(HALDEX, data, low, high, correct_checksum=correct_checksum,
                           simulator_mode=simulator_mode)["image"]
        changes = _changed_ranges(new, ref_data, low, high)
        plan["reference"] = str(reference)
        plan["changes"] = [{"start": a, "end": b} for a, b in changes]
        if not changes:
            reason = "This image is identical to what's on the module. Flashing it changes nothing."
        else:
            first, last = changes[0][0], changes[-1][1]
            lo = max(a for a, _ in HALDEX_BLOCKS if a <= first)
            hi = min(b for _, b in HALDEX_BLOCKS if b >= last)
            if not any(o["start"] == lo and o["end"] == hi for o in options):
                options.insert(0, _option(
                    HALDEX, data, ("minimal", "Changed blocks only", lo, hi,
                                   "Just the blocks that differ from your backup."),
                    correct_checksum, simulator_mode))
            for option in options:
                if option["valid"] and not (option["start"] <= first and last <= option["end"]):
                    option.update(valid=False, reason=(
                        "Doesn't cover every change "
                        f"(changes span 0x{first:05X}-0x{last:05X})."))
            total = sum(b - a + 1 for a, b in changes)
            reason = (f"{total} byte(s) differ from your backup, inside "
                      f"0x{first:05X}-0x{last:05X}. The full application is written.")
    plan["recommended"] = "full" if full["valid"] else None
    plan["reason"] = reason
    return plan


def eps_patch_options(path: str, current: str = None) -> dict:
    """What can be patched in ``path``. ``current`` is the image the user has
    open now (an earlier patch of ``path``); its state preselects the dialog."""
    patches = get_family(EPS).patches()
    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    result = patches.patch_options(data)
    firmware = eps_firmware(data)
    result.update(name=Path(path).name, size=len(data),
                  firmware={"part": firmware[0], "version": firmware[1]} if firmware else None)
    now = Path(current).read_bytes() if current and Path(current).is_file() else data
    same = len(now) == len(data)
    trip = getattr(patches, "hca_torque_trip", lambda _: None)
    result["current"] = {"known_patches": patches.known_patches(now) if same else {},
                         "gains": patches.hca_gains(now) if same else None,
                         "torque_trip": trip(now) if same else None}
    return result


def _changed_blocks(new: bytes, old: bytes, base: int = 0) -> list:
    """4 KiB blocks (by load address) where ``new`` differs from ``old``. The EPS
    end marker sits outside every block a partial flash writes, so it is left out."""
    return sorted({(base + i) & ~0xFFF for i in range(len(new))
                   if new[i] != old[i] and base + i < EPS_END_MARKER})


EPS_END_MARKER = 0x5FFFC


def eps_apply_patches(path: str, out: str, features=(), gains=None, torque_trip=None) -> dict:
    """Patch ``path`` into a new file ``out``; the source is never changed."""
    patches = get_family(EPS).patches()
    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    if Path(out).resolve() == Path(path).resolve():
        raise ValueError("Write the patched image to a new file, not over its source")
    extra = {"torque_trip": torque_trip} if torque_trip is not None else {}
    patched = patches.apply_patches(data, list(features), gains, **extra)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_bytes(patched)
    base = 0x5E000 if len(data) == 0x1000 else 0
    changes = [{"address": base + i, "before": data[i], "after": patched[i]}
               for i in range(len(data)) if data[i] != patched[i]]
    return {"out": str(Path(out).resolve()), "source": str(Path(path).resolve()),
            "sha256": hashlib.sha256(patched).hexdigest().upper(),
            "features": list(features), "gains": patches.hca_gains(patched), "torque_trip": torque_trip,
            "changes": changes, "blocks": _changed_blocks(patched, data, base),
            "known_patches": patches.known_patches(patched)}


def compose_state(path: str, family: str, start: int, end: int, out: str, reference: str = None,
                  correct_checksum=False, simulator_mode=False) -> dict:
    """After a verified flash: the ECU now holds the previous state with the
    flashed range replaced. Without a previous state only a full flash tells
    us what is on the ECU."""
    if family == BCM:
        # The BCM can't be read back and has no patches module; there is no
        # full-image on-module state to compose.
        return {"written": False, "reason": "BCM has no full-image state to compose"}
    if family == ABS_E1:
        from flasher.controllers.mk60e1.flash import is_sgo_file
        info = _inspect_abs_e1(path, None)["metadata"]
        if is_sgo_file(path):
            size = info["app_length"]
            total = info.get("total_transfer_size") or size
            return {"family": ABS_E1, "recommended": "full",
                    "reason": "Packages all sections from the MK60E1 SGO (0x000388 driver, 0x610000 app, calibration, auxiliary blocks).",
                    "options": [{"key": "full", "label": "Full SGO package",
                                 "start": 0x10000, "end": 0x10000 + size - 1, "size": total,
                                 "valid": True,
                                 "hint": f"Covers all {len(info['sections'])} SGO sections (dry-run ready; live flash gated)."}]}
        return {"family": ABS_E1, "recommended": "application",
                "reason": "MK60E1 CPU-linear application window (0x10000..end, before upper 0xA4000 bootloader).",
                "options": [{"key": "application", "label": "Application region",
                             "start": info["start_addr"], "end": info["end_addr"], "size": info["size"],
                             "valid": True,
                             "hint": f"0x{info['start_addr']:05X}..0x{info['end_addr']:05X}"}]}
    data = Path(path).read_bytes()
    prepared = _prepare(family, data, start, end, correct_checksum=correct_checksum,
                        simulator_mode=simulator_mode)
    region = prepared["region"]
    if family == EPS and len(data) == 0x1000:
        if not (reference and Path(reference).is_file()):
            return {"written": False, "reason": "No previous state to place the dataset into"}
        base = bytearray(Path(reference).read_bytes())
    elif reference and Path(reference).is_file() and Path(reference).stat().st_size == len(data):
        base = bytearray(Path(reference).read_bytes())
    elif (start, end) == FULL[family]:
        base = bytearray(prepared["image"])
    else:
        return {"written": False, "reason": "Partial flash without a previous state"}
    base[start:end + 1] = region
    Path(out).write_bytes(bytes(base))
    return {"written": True, "out": str(out), "sha256": hashlib.sha256(base).hexdigest().upper()}
