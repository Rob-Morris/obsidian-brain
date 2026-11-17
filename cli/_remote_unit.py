"""Explicit root-only system-unit entry; no sudo, installation or selected app imports."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys


_MAX_BYTES = 65536


def _protected(path, *, directory=False):
    info = path.stat(follow_symlinks=False)
    if (path.is_symlink() or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or info.st_uid != 0 or info.st_mode & 0o022 or not directory and info.st_nlink != 1):
        raise ValueError("Trusted root-owned system CLI installation is required.")


def privileged_unit_command(distribution):
    """Read-only installed-path proof; safe for an unprivileged public wrapper."""
    distribution = Path(distribution)
    if not distribution.is_absolute() or distribution.resolve() != distribution:
        raise ValueError("A canonical trusted system CLI installation is required.")
    interpreter = Path("/usr/bin/python3").resolve(strict=True)
    for item in (interpreter, *interpreter.parents):
        _protected(item, directory=item != interpreter)
    for item in (distribution, *distribution.parents):
        _protected(item, directory=True)
    for item in distribution.rglob("*"):
        if not item.is_symlink():
            _protected(item, directory=item.is_dir())
            continue
        # Packaged file aliases have 0777 link modes; target authority comes
        # from the protected parent and a canonical protected regular file.
        information, target = item.lstat(), item.readlink()
        if (information.st_uid != 0 or information.st_nlink != 1
                or target.is_absolute() or ".." in target.parts):
            raise ValueError("Trusted root-owned system CLI installation is required.")
        target = item.parent / target
        if target.resolve(strict=True) != target:
            raise ValueError("Trusted root-owned system CLI installation is required.")
        _protected(target)
    entry = distribution / "cli/_remote_unit.py"
    _protected(entry)
    return ["/usr/bin/python3", "-I", "-S", "-B", str(entry)]


def _system_distribution(distribution):
    """Revalidate the actual isolated root process before importing private code."""
    if (sys.platform != "linux" or sys.version_info < (3, 12) or os.geteuid() != 0 or not sys.flags.isolated
            or not sys.flags.no_site or not sys.flags.dont_write_bytecode):
        raise ValueError("Explicit root execution on Linux via the fixed isolated no-site entry is required.")
    entry = Path(__file__).absolute()
    if entry.resolve() != entry or entry != distribution / "cli/_remote_unit.py":
        raise ValueError("A canonical trusted system CLI installation is required.")
    expected = privileged_unit_command(distribution)
    if Path(sys.executable).resolve(strict=True) != Path(expected[0]).resolve(strict=True):
        raise ValueError("Use the fixed protected system interpreter for this root component.")
    _protected(Path(sys.base_prefix), directory=True)


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate private request field.")
        result[name] = value
    return result


def _invalid_constant(_value):
    raise ValueError("Nonfinite private request field.")


def main():
    if sys.argv[1:]:
        print("brain: fixed privileged unit helper accepts private stdin only", file=sys.stderr)
        return 2
    unit_error_class = None
    applying = False
    try:
        distribution = Path(__file__).absolute().parents[1]
        _system_distribution(distribution)
        sys.path[:0] = [str(distribution / "cli"), str(distribution / "src/brain-core/scripts")]
        from _distribution import verify_distribution
        verify_distribution(distribution)
        from _command_interface.remote_managed import UnitInstallationPlan
        from _bootstrap.remote_unit import preview_unit, apply_unit, PrivilegedUnitError
        unit_error_class = PrivilegedUnitError
        raw = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("Private request exceeds its bound.")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
        if not isinstance(value, dict) or value.get("mode") not in {"preview", "apply"}:
            raise ValueError("Fixed unit request is invalid.")
        fields = {"mode", "plan", "operator_key_file"} | ({"expected_revision"} if value["mode"] == "apply" else set())
        if set(value) != fields or not isinstance(value["operator_key_file"], str):
            raise ValueError("Fixed unit request fields are invalid.")
        plan = UnitInstallationPlan.from_wire(value["plan"])
        if value["mode"] == "preview":
            result = preview_unit(plan, operator_key_file=Path(value["operator_key_file"]))
            reply = {"status": "ok", "kind": "unit-preview", "result": result.to_wire()}
        else:
            applying = True
            result = apply_unit(plan, operator_key_file=Path(value["operator_key_file"]),
                expected_revision=value["expected_revision"])
            reply = {"status": "ok", "kind": "unit-transition", "result": result.to_wire()}
        encoded = json.dumps(reply, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode("utf-8")) > _MAX_BYTES:
            raise ValueError("Native result exceeds its bound.")
        print(encoded, flush=True)
        return 0
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, RecursionError) as error:
        # Fixed facts only; the operator key and selected implementation's raw
        # response/stderr must never enter diagnostics or process framing.
        known = error if unit_error_class is not None and isinstance(error, unit_error_class) else None
        reply = {"status": "error", "code": "invalid" if known is None else known.code,
            "message": "Privileged unit action refused or unconfirmed; use a verified root-owned system CLI/interpreter, inspect this exact unit and preview again. No automatic elevation or installation is performed.",
            "completed": [] if known is None else known.completed,
            "possible": (["inspect-unit-file-and-manager"] if applying else []) if known is None else known.possible,
            "inspection_required": applying if known is None else known.inspection_required,
            "surviving_paths": [] if known is None else [str(path) for path in known.surviving_paths]}
        print(json.dumps(reply, separators=(",", ":")), flush=True)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
