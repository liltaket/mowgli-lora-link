"""Provision one OSCORE base/robot context pair (``mowgli-lora-pair``).

Each run draws a new random 256-bit master secret and 64-bit master salt and
writes two aiocoap ``FilesystemSecurityContext`` directories with distinct
fixed sender IDs. Files are created ``0600`` inside ``0700`` directories. The
secret is never printed. Existing contexts are replaced only with
``--rotate``; a rotated pair starts fresh sequence numbers under a new key, so
no nonce can repeat. There is no default, factory, or repository key.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

from .secure import (
    ALGORITHM,
    KDF_HASH,
    ROLE_IDS,
    SALT_SIZE,
    SECRET_FILE,
    SECRET_SIZE,
    SETTINGS_FILE,
    validate_context_dir,
)


class PairingError(RuntimeError):
    pass


def _write_private(path: Path, document: dict[str, str]) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.chmod(path, 0o600)


def _stage(target: Path, role: str, secret: bytes, salt: bytes) -> Path:
    sender, recipient = ROLE_IDS[role]
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.new-", dir=target.parent))
    try:
        os.chmod(staging, 0o700)
        _write_private(
            staging / SETTINGS_FILE,
            {
                "algorithm": ALGORITHM,
                "kdf-hashfun": KDF_HASH,
                "recipient-id_hex": recipient.hex(),
                "sender-id_hex": sender.hex(),
            },
        )
        _write_private(
            staging / SECRET_FILE, {"salt_hex": salt.hex(), "secret_hex": secret.hex()}
        )
        validate_context_dir(staging, role)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staging


def _check_target(target: Path, rotate: bool) -> None:
    if not target.is_absolute():
        raise PairingError(f"{target} must be an absolute path")
    if not target.parent.is_dir():
        raise PairingError(f"parent directory of {target} does not exist")
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_dir():
            raise PairingError(f"{target} exists and is not a context directory")
        if not rotate:
            raise PairingError(f"{target} already exists; pass --rotate to replace it")


def generate_pair(base_dir: Path, robot_dir: Path, *, rotate: bool = False) -> None:
    base_dir, robot_dir = Path(base_dir), Path(robot_dir)
    if base_dir == robot_dir or base_dir in robot_dir.parents:
        raise PairingError("base and robot directories must be distinct")
    if robot_dir in base_dir.parents:
        raise PairingError("base and robot directories must be distinct")
    for target in (base_dir, robot_dir):
        _check_target(target, rotate)
    secret = secrets.token_bytes(SECRET_SIZE)
    salt = secrets.token_bytes(SALT_SIZE)
    staged: list[tuple[Path, Path]] = []
    try:
        for target, role in ((base_dir, "base"), (robot_dir, "robot")):
            staged.append((_stage(target, role, secret, salt), target))
    except BaseException:
        for staging, _ in staged:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    for staging, target in staged:
        retired = None
        if os.path.lexists(target):
            retired = Path(
                tempfile.mkdtemp(prefix=f".{target.name}.old-", dir=target.parent)
            )
            os.rename(target, retired / "context")
        os.rename(staging, target)
        if retired is not None:
            shutil.rmtree(retired)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create a new OSCORE context pair for base and robot. The master "
            "secret is written only to the two 0600 context directories."
        )
    )
    parser.add_argument("--base-dir", required=True, type=Path)
    parser.add_argument("--robot-dir", required=True, type=Path)
    parser.add_argument(
        "--rotate",
        action="store_true",
        help="replace existing context directories with a new key",
    )
    args = parser.parse_args(argv)
    try:
        generate_pair(args.base_dir, args.robot_dir, rotate=args.rotate)
    except (PairingError, OSError) as exc:
        print(f"mowgli-lora-pair: {exc}", file=sys.stderr)
        return 1
    print(f"base context:  {args.base_dir} (sender ID 01, recipient ID 02)")
    print(f"robot context: {args.robot_dir} (sender ID 02, recipient ID 01)")
    print(
        "Copy the robot context over SSH, install it for the service user with "
        "0700/0600 modes, then delete this local robot copy. See host/README.md. "
        "Never copy a context that has already been used; rotate instead."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
