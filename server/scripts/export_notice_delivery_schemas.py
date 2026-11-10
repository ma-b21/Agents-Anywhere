"""Deterministic Connector-only wire schemas and shared packet example."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agent_server.core.notice_delivery import (
    NoticeDeliveryRequest,
    NoticeDeliveryResponse,
    delivery_digest,
)

ROOT = Path(__file__).resolve().parents[2] / "contracts" / "notice-delivery" / "1"


def artifacts() -> dict[str, bytes]:
    item = {
        "deliveryId": "example-upsert-7",
        "operation": "upsert",
        "runtime": "opencode",
        "runtimeId": "rti_example",
        "sessionId": "session_example",
        "sourceNamespace": "connector:opencode:source",
        "leaseId": "a" * 64,
        "notice": {
            "noticeId": "form_example",
            "sessionId": "session_example",
            "source": {"runtime": "opencode"},
            "type": "interaction",
            "title": "选择 Choose",
            "status": "resolved",
            "revision": 7,
            "responseRequired": False,
            "actions": [],
        },
    }
    example = {
        "request": {"deliveryVersion": 1, "items": [item]},
        "response": {
            "deliveryVersion": 1,
            "results": [
                {
                    "index": 0,
                    "deliveryId": item["deliveryId"],
                    "requestDigest": delivery_digest(item),
                    "outcome": "published",
                    "leaseId": item["leaseId"],
                }
            ],
        },
    }
    values = {
        "request.schema.json": NoticeDeliveryRequest.model_json_schema(),
        "response.schema.json": NoticeDeliveryResponse.model_json_schema(),
        "example.json": example,
    }
    return {
        name: (
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        for name, value in values.items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for name, content in artifacts().items():
        path = ROOT / name
        if args.check:
            if not path.is_file() or path.read_bytes() != content:
                raise SystemExit(f"stale notice delivery contract: {name}")
        else:
            ROOT.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)


if __name__ == "__main__":
    main()
