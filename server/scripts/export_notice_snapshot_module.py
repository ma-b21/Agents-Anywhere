"""Ship the standalone snapshot validator in two independent packages."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path


def connector_module(root: Path) -> bytes:
    source = "server/agent_server/core/notice_snapshot_contract.py"
    body = (root / source).read_text(encoding="utf-8").replace("\r\n", "\n")
    digest = hashlib.sha256(body.encode()).hexdigest()
    return (
        "# Generated; do not edit. Run: python -m scripts.export_notice_snapshot_module\n"
        f"# Source: {source}\n# Source SHA256 (LF): {digest}\n" + body
    ).encode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    target = root / "connector/connector/runtime_protocol/notice_snapshot_contract.py"
    expected = connector_module(root)
    if args.check:
        if (
            not target.exists()
            or target.read_bytes().replace(b"\r\n", b"\n") != expected
        ):
            parser.exit(
                1, "Connector notice_snapshot_contract.py is missing or stale\n"
            )
    else:
        target.write_bytes(expected)


if __name__ == "__main__":
    main()
