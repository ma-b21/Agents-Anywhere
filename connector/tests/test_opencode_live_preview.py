"""Offline canonical-only codec: no service, runtime wiring or publication."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json

import pytest
from test_opencode_timeline import tool
from test_opencode_timeline_wire import notification, setup

from connector.runtime_protocol import RuntimeTimelineItem, timeline_content_hash
from connector.runtime_protocol.ingest_receipt import strict_ingest_request
from connector.runtimes.opencode import live_preview as codec
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import MAX_SAFE_INTEGER
from connector.runtimes.opencode.live_preview import (
    LIVE_PREVIEW_KEY,
    MAX_PREVIEW_TEXT_BYTES,
    LivePreview,
    attach_live_preview,
    preview_from_marker,
    preview_to_marker,
    strip_live_preview,
)
from connector.runtimes.opencode.timeline import MAX_ITEM_CONTENT_BYTES, _copy_content
from connector.runtimes.opencode.timeline_index import MAX_ORDER_SEQ
from connector.runtimes.opencode.timeline_wire import (
    PROJECTION_CONTENT_KEY,
    canonical_timeline_item,
)


@pytest.fixture
def projected():
    async def run():
        args, projection = await setup(
            {
                "id": "msg_preview_fixture",
                "type": "assistant",
                "time": {"created": 1},
                "content": [
                    {"type": "text", "text": "Canonical 中文"},
                    {"type": "reasoning", "text": "Canonical reasoning"},
                    tool(),
                ],
            }
        )
        return args, projection

    return asyncio.run(run())


@pytest.fixture
def items(projected):
    args, projection = projected
    return tuple(canonical_timeline_item(item, **args) for item in projection.items)


def rehash(item, **changes):
    value = dataclasses.replace(item, **changes)
    return dataclasses.replace(
        value,
        content_hash=timeline_content_hash(
            value.type, value.status, value.role, value.content
        ),
    )


def marked(item):
    return item.content[PROJECTION_CONTENT_KEY].get(LIVE_PREVIEW_KEY)


def assert_protocol_error(call):
    with pytest.raises(OpenCodeProtocolError) as caught:
        call()
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert "synthetic-secret" not in repr(caught.value)
    assert not caught.value.__dict__


@pytest.mark.parametrize("part", [1, 2])
@pytest.mark.parametrize("text", ["", "短", "non-prefix", 'a\n\t\x00"\\', "🙂汉字"])
def test_attach_replace_strip_only_change_marker_and_hash(items, part, text):
    base = items[part]
    original = copy.deepcopy(base)
    preview = LivePreview("opaque_Gen-1", 1, text)
    result = attach_live_preview(base, preview)
    assert result is not base and base == original
    expected = copy.deepcopy(base.content)
    expected[PROJECTION_CONTENT_KEY][LIVE_PREVIEW_KEY] = preview_to_marker(preview)
    assert result == rehash(base, content=expected)
    assert result.content["text"] == base.content["text"]
    assert preview_from_marker(marked(result)) == preview
    strict_ingest_request([notification(result)])
    replacement = LivePreview("opaque_Gen-2", 2, "replacement")
    second = attach_live_preview(result, replacement)
    assert marked(second) == preview_to_marker(replacement)
    assert marked(result) == preview_to_marker(preview)
    assert strip_live_preview(second) == base
    assert strip_live_preview(result) == base
    assert strip_live_preview(base) == base


def test_output_is_deeply_detached_even_for_arbitrary_other_content(items):
    base = items[1]
    content = {**base.content, "additional": {"nested": ["baseline"]}}
    base = rehash(base, content=content)
    result = attach_live_preview(base, LivePreview("gen", 1, "preview"))
    assert result.source is not base.source and result.metadata is not base.metadata
    assert result.content is not base.content
    assert result.content["additional"] is not base.content["additional"]
    assert (
        result.content[PROJECTION_CONTENT_KEY]
        is not base.content[PROJECTION_CONTENT_KEY]
    )
    result.content["additional"]["nested"].append("changed")
    result.source["runtimeId"] = "changed"
    result.metadata["changed"] = True
    result.content[PROJECTION_CONTENT_KEY][LIVE_PREVIEW_KEY]["text"] = "changed"
    assert base.content["additional"] == {"nested": ["baseline"]}
    assert base.source["runtimeId"] == "rti_fixture" and base.metadata == {}
    assert LIVE_PREVIEW_KEY not in base.content[PROJECTION_CONTENT_KEY]
    first = attach_live_preview(base, LivePreview("gen", 1, "preview"))
    stripped = strip_live_preview(first)
    stripped.content["additional"]["nested"].append("changed")
    assert first.content["additional"] == {"nested": ["baseline"]}


def test_marker_decode_encode_are_strict_and_detached():
    value = LivePreview("a" * 128, MAX_SAFE_INTEGER, "synthetic-secret")
    marker = preview_to_marker(value)
    decoded = preview_from_marker(marker)
    assert decoded == value and decoded is not value
    assert "synthetic-secret" not in repr(value)
    assert "synthetic-secret" not in repr(decoded)
    marker["text"] = "changed"
    assert decoded.text == "synthetic-secret"
    assert preview_to_marker(value) is not preview_to_marker(value)
    with pytest.raises(dataclasses.FrozenInstanceError):
        decoded.text = "changed"


@pytest.mark.parametrize(
    "preview_id",
    [None, True, 1, [], "", "a" * 129, "含中文", "a b", "a/b", "\n", "é", "\ud800"],
)
def test_invalid_preview_ids_are_rejected(preview_id):
    assert_protocol_error(lambda: LivePreview(preview_id, 1, "synthetic-secret"))


@pytest.mark.parametrize(
    "version", [None, False, True, 0, -1, 1.0, "1", [], MAX_SAFE_INTEGER + 1]
)
def test_invalid_key_versions_are_rejected(version):
    assert_protocol_error(lambda: LivePreview("gen", version, "synthetic-secret"))


@pytest.mark.parametrize(
    "text",
    [
        None,
        True,
        1,
        [],
        {},
        "\ud800",
        chr(0xDFFF),
        "a" * (MAX_PREVIEW_TEXT_BYTES + 1),
        "🙂" * 16385,
    ],
    ids=[
        "none",
        "bool",
        "int",
        "list",
        "dict",
        "high-surrogate",
        "low-surrogate",
        "ascii-overflow",
        "utf8-overflow",
    ],
)
def test_invalid_or_oversized_text_is_rejected_without_retaining_errors(text):
    assert_protocol_error(lambda: LivePreview("gen", 1, text))


@pytest.mark.parametrize(
    "text",
    ["a" * 65536, "🙂" * 16384, "汉" * 21845 + "x"],
    ids=["ascii", "emoji", "mixed"],
)
def test_strict_utf8_exact_body_limit(text):
    assert len(text.encode()) == MAX_PREVIEW_TEXT_BYTES
    preview = LivePreview("gen", 1, text)
    assert preview_from_marker(preview_to_marker(preview)) == preview
    assert_protocol_error(lambda: LivePreview("gen", 1, text + "x"))


@pytest.mark.parametrize(
    "value", [None, [], "synthetic-secret", LivePreview("gen", 1, "x")]
)
def test_non_dict_marker_rejected(value):
    assert_protocol_error(lambda: preview_from_marker(value))


@pytest.mark.parametrize(
    "key", ["version", "provisional", "previewId", "keyVersion", "text"]
)
def test_every_marker_field_required(key):
    value = preview_to_marker(LivePreview("gen", 1, "synthetic-secret"))
    del value[key]
    assert_protocol_error(lambda: preview_from_marker(value))


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"version": 1.0},
        {"version": 2},
        {"provisional": 1},
        {"provisional": False},
        {"provisional": "true"},
        {"extra": "synthetic-secret"},
        {"text": "\ud800"},
        {"keyVersion": True},
        {"previewId": "bad id"},
    ],
)
def test_marker_schema_rejects_extra_and_coercions(changes):
    value = {**preview_to_marker(LivePreview("gen", 1, "synthetic-secret")), **changes}
    assert_protocol_error(lambda: preview_from_marker(value))


@pytest.mark.parametrize("part", [0, 3])
def test_root_and_tool_are_not_preview_targets(items, part):
    assert_protocol_error(
        lambda: attach_live_preview(items[part], LivePreview("gen", 1, "x"))
    )
    assert_protocol_error(lambda: strip_live_preview(items[part]))


def test_pure_projection_is_not_canonical_input(projected):
    _, projection = projected
    for item in projection.items:
        assert_protocol_error(
            lambda item=item: attach_live_preview(item, LivePreview("gen", 1, "x"))
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "wrong"},
        {"session_id": "wrong"},
        {"session_id": "opencode-" + "a" * 64},
        {"type": "tool"},
        {"role": "user"},
        {"turn_id": "fake"},
        {"status": "inProgress"},
        {"order_seq": True},
        {"order_seq": -1},
        {"order_seq": MAX_ORDER_SEQ + 1},
        {"revision": 0},
        {"revision": True},
        {"revision": MAX_SAFE_INTEGER + 1},
        {"metadata": {"authority": True}},
        {"content_hash": "bad"},
        {"content": []},
        {"content": None},
        {"source": []},
        {"source": None},
    ],
)
def test_malformed_canonical_envelope_is_rejected(items, changes):
    item = dataclasses.replace(items[1], **changes)
    assert_protocol_error(lambda: strip_live_preview(item))


@pytest.mark.parametrize(
    "section,key,value",
    [
        ("source", "runtime", "codex"),
        ("source", "runtimeId", ""),
        ("source", "runtimeId", "x" * 129),
        ("source", "sessionId", "bad"),
        ("source", "itemId", "not-message"),
        ("source", "itemType", "tool"),
        ("source", "derivedKey", "not-json"),
        ("source", "derivedKey", "[" * 128),
        ("source", "derivedKey", '["text",true]'),
        ("source", "derivedKey", '["text",-1]'),
        ("source", "derivedKey", '["text",1.0]'),
        ("source", "derivedKey", '["text", 0]'),
        ("source", "derivedKey", '["reasoning",0]'),
        ("source", "derivedKey", '["text",1]'),
        ("source", "extra", "synthetic-secret"),
        ("content", "kind", "tool_call"),
        ("content", "text", None),
        ("content", "text", "\ud800"),
        ("content", "text", "x" * (MAX_ITEM_CONTENT_BYTES + 1)),
        ("content", "invalid_json", float("nan")),
    ],
    ids=lambda value: type(value).__name__,
)
def test_bad_canonical_content_or_source_rejected(items, section, key, value):
    base = items[1]
    changes = {section: {**getattr(base, section), key: value}}
    # No helper hashes malformed JSON/UTF8 first, so the codec must sanitize it.
    assert_protocol_error(
        lambda: strip_live_preview(dataclasses.replace(base, **changes))
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"version": True},
        {"version": 1.0},
        {"version": 2},
        {"hidden": True},
        {"hidden": 0},
        {"partial": True},
        {"partial": 0},
        {"sourceGeneration": "bad"},
        {"gap": "oversized_item"},
        {"extra": "synthetic-secret"},
        {LIVE_PREVIEW_KEY: None},
        {LIVE_PREVIEW_KEY: {"version": 1}},
    ],
)
def test_partial_hidden_unknown_or_bad_flags_are_rejected(items, changes):
    base = items[1]
    content = copy.deepcopy(base.content)
    content[PROJECTION_CONTENT_KEY].update(changes)
    assert_protocol_error(lambda: strip_live_preview(rehash(base, content=content)))


@pytest.mark.parametrize("value", [None, {}, [], "synthetic-secret"])
def test_non_item_and_non_preview_input_is_rejected(items, value):
    assert_protocol_error(lambda: strip_live_preview(value))
    assert_protocol_error(lambda: attach_live_preview(items[1], value))


def test_tampered_frozen_value_is_revalidated(items):
    preview = LivePreview("gen", 1, "valid")
    object.__setattr__(preview, "key_version", True)
    assert_protocol_error(lambda: preview_to_marker(preview))
    assert_protocol_error(lambda: attach_live_preview(items[1], preview))


@pytest.mark.parametrize("character", ["a", "汉", "🙂", "\x00", "\n", '"', "\\"])
def test_combined_content_budget_uses_final_json_not_body_size(items, character):
    base = items[1]
    preview = LivePreview(
        "gen", 1, character * min(20000, 65536 // len(character.encode()))
    )
    # Size the baseline so that the final merged content fits exactly.
    tiny = rehash(base, content={**base.content, "text": ""})
    initial = attach_live_preview(tiny, preview)
    if marked(initial) is None:
        # NUL expands sixfold: a valid <=64KiB body alone can exceed 96KiB JSON.
        assert character == "\x00"
        assert strip_live_preview(initial) == tiny
        return
    encoded = len(
        json.dumps(initial.content, ensure_ascii=False, separators=(",", ":")).encode()
    )
    padding = MAX_ITEM_CONTENT_BYTES - encoded
    assert padding >= 0
    exact = rehash(base, content={**base.content, "text": "b" * padding})
    accepted = attach_live_preview(exact, preview)
    assert marked(accepted) is not None
    assert _copy_content(accepted.content)[1] == MAX_ITEM_CONTENT_BYTES
    oversized = rehash(
        exact, content={**exact.content, "text": exact.content["text"] + "b"}
    )
    fallback = attach_live_preview(oversized, preview)
    assert fallback == oversized and marked(fallback) is None
    assert fallback is not oversized and fallback.content is not oversized.content


def test_replacement_overflow_removes_previous_marker(items):
    base = rehash(items[1], content={**items[1].content, "text": "b" * 50000})
    first = attach_live_preview(base, LivePreview("old", 1, "small"))
    assert marked(first) is not None
    result = attach_live_preview(first, LivePreview("new", 2, "p" * 60000))
    assert result == base and marked(result) is None
    assert marked(first)["previewId"] == "old"


def test_whole_item_exact_budget_and_overflow_use_new_hash(items, monkeypatch):
    base = items[1]
    preview = LivePreview("gen", 1, "full-prefix")
    result = attach_live_preview(base, preview)
    size = _copy_content(dataclasses.asdict(result), limit=128 * 1024)[1]
    monkeypatch.setattr(codec, "MAX_PREVIEW_ITEM_BYTES", size)
    assert attach_live_preview(base, preview) == result
    monkeypatch.setattr(codec, "MAX_PREVIEW_ITEM_BYTES", size - 1)
    assert attach_live_preview(base, preview) == base


def test_strip_does_not_silently_repair_invalid_incoming_hash(items):
    result = attach_live_preview(items[1], LivePreview("gen", 1, "synthetic-secret"))
    invalid = dataclasses.replace(result, content_hash=items[1].content_hash)
    assert_protocol_error(lambda: strip_live_preview(invalid))


@pytest.mark.parametrize("status", ["running", "done", "failed"])
def test_codec_does_not_claim_status_or_relative_freshness(items, status):
    base = rehash(items[1], status=status)
    result = attach_live_preview(base, LivePreview("gen", 1, "older or newer unknown"))
    assert result.status == status and result.content["text"] == base.content["text"]
    assert strip_live_preview(result) == base


def test_codec_does_not_validate_or_reorder_preview_generations(items):
    base = items[1]
    first = attach_live_preview(base, LivePreview("A", 9, "prefix"))
    second = attach_live_preview(first, LivePreview("B", 1, "short"))
    late = attach_live_preview(second, LivePreview("A", 2, "late"))
    assert marked(late)["previewId"] == "A" and marked(late)["keyVersion"] == 2
    assert strip_live_preview(late) == base
    # No generation/TTL gate lives in this pure codec; future consumers must own it.


def test_invalid_nested_json_is_refused_without_body_in_error(items):
    content = {**items[1].content, "synthetic-secret": None}
    content["synthetic-secret"] = content
    assert_protocol_error(
        lambda: strip_live_preview(dataclasses.replace(items[1], content=content))
    )


def test_no_publication_authority_and_no_mutation_of_pure_wire_gate(projected, items):
    args, _ = projected
    value = attach_live_preview(items[1], LivePreview("gen", 1, "synthetic-secret"))
    assert_protocol_error(lambda: canonical_timeline_item(value, **args))
    assert isinstance(value, RuntimeTimelineItem)
    assert value.revision == items[1].revision
    assert not hasattr(value, "accepted") and not hasattr(value, "synchronizationReady")
