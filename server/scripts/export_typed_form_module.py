"""Ship the same standalone contract in two independently distributed packages."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path


def connector_module(repository_root: Path) -> bytes:
    source = repository_root / "server/agent_server/core/typed_forms.py"
    # Normalize checkout line endings for deterministic generation on Windows.
    body = source.read_text(encoding="utf-8").replace("\r\n", "\n")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    banner = (
        "# Generated; do not edit. Run: python -m scripts.export_typed_form_module\n"
        "# Source: server/agent_server/core/typed_forms.py\n"
        f"# Source SHA256 (LF): {digest}\n"
    )
    return (banner + body).encode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    target = root / "connector/connector/runtime_protocol/typed_forms.py"
    expected = connector_module(root)
    if args.check:
        if (
            not target.exists()
            or target.read_bytes().replace(b"\r\n", b"\n") != expected
        ):
            parser.exit(1, "Connector typed_forms.py is missing or stale\n")
    else:
        target.write_bytes(expected)


if __name__ == "__main__":
    main()
