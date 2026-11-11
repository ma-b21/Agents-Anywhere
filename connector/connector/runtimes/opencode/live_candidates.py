"""Pure bounded live candidates, NOT history mappings or publication authority.

The future stream adapter must supply ordered, exactly-once semantic facts and
own source/epoch/owner/fresh-baseline checks. This store does not parse events,
read native state, allocate timeline slots, publish, or create tasks. A handle
only protects this store's current step from stale callers, never certifies a
native runner, layout, sealed proof or canonical text's relative freshness.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.sessions import _text


@dataclass(frozen=True, slots=True)
class CandidateLimits:
    max_sessions: int = 4
    max_keys_per_session: int = 64
    max_chunks_per_key: int = 4096
    max_chunks_per_session: int = 8192
    max_chunks: int = 32768
    max_key_bytes: int = 64 * 1024
    max_session_bytes: int = 256 * 1024
    max_bytes: int = 1024 * 1024

    def __post_init__(self):
        for value, ceiling in (
            (self.max_sessions, 4),
            (self.max_keys_per_session, 64),
            (self.max_chunks_per_key, 4096),
            (self.max_chunks_per_session, 8192),
            (self.max_chunks, 32768),
            (self.max_key_bytes, 64 * 1024),
            (self.max_session_bytes, 256 * 1024),
            (self.max_bytes, 1024 * 1024),
        ):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid OpenCode live candidate budget")


@dataclass(frozen=True, slots=True, eq=False)
class CandidateStep:
    """Original-object store handle only, not a native/publication capability."""

    session_id: str = field(repr=False)
    message_id: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PartCandidate:
    kind: str
    ordinal: int
    text: str = field(repr=False)
    ended: bool
    version: int


@dataclass(frozen=True, slots=True, weakref_slot=True)
class StepCandidate:
    step: CandidateStep = field(repr=False)
    parts: tuple[PartCandidate, ...]
    version: int
    provisional: bool = field(default=True, init=False)


@dataclass(slots=True)
class _Part:
    chunks: list[str] = field(default_factory=list, repr=False)
    bytes: int = 0
    ended: bool = False
    version: int = 1


@dataclass(slots=True)
class _Step:
    handle: CandidateStep = field(repr=False)
    parts: dict[tuple[str, int], _Part] = field(default_factory=dict, repr=False)
    next_text: int = 0
    next_reasoning: int = 0
    bytes: int = 0
    chunks: int = 0
    version: int = 0


class LiveCandidateStore:
    """Single-owner synchronous store; invalid facts retire the target handle.

    Returned snapshots are immutable values owned by the consumer, not retained
    here. Byte budgets count UTF-8 bodies, not RSS; independent key/chunk bounds
    also constrain Python object overhead. No rejected-ID/tombstone table grows
    with history. Missing prefixes are never silently reconstructed from ends.
    """

    def __init__(self, limits: CandidateLimits | None = None):
        self.limits = CandidateLimits() if limits is None else limits
        if not isinstance(self.limits, CandidateLimits):
            raise TypeError("Invalid OpenCode live candidate budget")
        self._steps: dict[str, _Step] = {}
        self._bytes = self._chunks = 0

    @property
    def session_count(self):
        return len(self._steps)

    @property
    def key_count(self):
        return sum(len(step.parts) for step in self._steps.values())

    @property
    def buffered_bytes(self):
        return self._bytes

    @property
    def buffered_chunks(self):
        return self._chunks

    def start_step(self, session_id: str, message_id: str) -> CandidateStep | None:
        """Caller must separately authorize fresh/empty baseline admission.

        A repeated start retires the old step but does NOT automatically admit a
        replacement. A subsequent explicit call requires caller revalidation.
        At capacity the new session is refused without evicting existing ones.
        """
        try:
            if type(session_id) is not str:
                return None
            OpenCodeClient._session_path(session_id)
        except RuntimeInvalidRequestError:
            return None
        existing = self._steps.get(session_id)
        if existing is not None:
            self.release(existing.handle)
            return None
        try:
            if type(message_id) is not str or not _text(message_id).startswith("msg_"):
                return None
        except OpenCodeProtocolError:
            return None
        if len(self._steps) >= self.limits.max_sessions:
            return None
        handle = CandidateStep(session_id, message_id)
        self._steps[session_id] = _Step(handle)
        return handle

    def _step(self, handle) -> _Step | None:
        if not isinstance(handle, CandidateStep) or type(handle.session_id) is not str:
            return None
        current = self._steps.get(handle.session_id)
        return current if current is not None and current.handle is handle else None

    @staticmethod
    def _key(kind, ordinal):
        if (
            type(kind) is str
            and kind in ("text", "reasoning")
            and type(ordinal) is int
            and 0 <= ordinal < 64
        ):
            return kind, ordinal
        return None

    def start_part(self, handle: CandidateStep, kind: str, ordinal: int) -> bool:
        step = self._step(handle)
        if step is None:
            return False
        key = self._key(kind, ordinal)
        expected = step.next_text if kind == "text" else step.next_reasoning
        if (
            key is None
            or ordinal != expected
            or key in step.parts
            or len(step.parts) >= self.limits.max_keys_per_session
        ):
            self.release(handle)
            return False
        step.parts[key] = _Part()
        step.version += 1
        if kind == "text":
            step.next_text += 1
        else:
            step.next_reasoning += 1
        return True

    def _part(self, handle, kind, ordinal):
        step = self._step(handle)
        if step is None:
            return None
        key = self._key(kind, ordinal)
        part = step.parts.get(key) if key is not None else None
        if part is None or part.ended:
            self.release(handle)
            return None
        return step, part

    def _text_size(self, value):
        if type(value) is not str or len(value) > self.limits.max_key_bytes:
            return None
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            return None
        return size if size <= self.limits.max_key_bytes else None

    def append_delta(
        self, handle: CandidateStep, kind: str, ordinal: int, delta: str
    ) -> bool:
        pair = self._part(handle, kind, ordinal)
        if pair is None:
            return False
        step, part = pair
        size = self._text_size(delta)
        if size is None:
            self.release(handle)
            return False
        if not size:
            return True  # No chunk or version churn from empty fragments.
        if (
            part.bytes + size > self.limits.max_key_bytes
            or step.bytes + size > self.limits.max_session_bytes
            or self._bytes + size > self.limits.max_bytes
            or len(part.chunks) >= self.limits.max_chunks_per_key
            or step.chunks >= self.limits.max_chunks_per_session
            or self._chunks >= self.limits.max_chunks
        ):
            self.release(handle)
            return False
        part.chunks.append(delta)
        part.bytes += size
        step.bytes += size
        self._bytes += size
        step.chunks += 1
        self._chunks += 1
        part.version += 1
        step.version += 1
        return True

    def end_part(
        self, handle: CandidateStep, kind: str, ordinal: int, text: str
    ) -> bool:
        """Native end is a full replacement, not an append or persistence proof."""
        pair = self._part(handle, kind, ordinal)
        if pair is None:
            return False
        step, part = pair
        size = self._text_size(text)
        old_chunks = len(part.chunks)
        new_chunks = int(bool(size))
        if (
            size is None
            or step.bytes - part.bytes + size > self.limits.max_session_bytes
            or self._bytes - part.bytes + size > self.limits.max_bytes
            or step.chunks - old_chunks + new_chunks
            > self.limits.max_chunks_per_session
            or self._chunks - old_chunks + new_chunks > self.limits.max_chunks
        ):
            self.release(handle)
            return False
        step.bytes += size - part.bytes
        self._bytes += size - part.bytes
        step.chunks += new_chunks - old_chunks
        self._chunks += new_chunks - old_chunks
        part.chunks = [text] if size else []
        part.bytes = size
        part.ended = True
        part.version += 1  # Ending an unchanged/empty body still changes state.
        step.version += 1
        return True

    def snapshot(self, handle: CandidateStep) -> StepCandidate | None:
        step = self._step(handle)
        if step is None:
            return None
        return StepCandidate(
            step=handle,
            parts=tuple(
                PartCandidate(
                    kind, ordinal, "".join(part.chunks), part.ended, part.version
                )
                for (kind, ordinal), part in step.parts.items()
            ),
            version=step.version,
        )

    def version(self, handle: CandidateStep) -> int | None:
        step = self._step(handle)
        return None if step is None else step.version

    def release(self, handle: CandidateStep) -> bool:
        """Late cleanup of an old handle cannot retire its successor."""
        step = self._step(handle)
        if step is None:
            return False
        self._bytes -= step.bytes
        self._chunks -= step.chunks
        del self._steps[handle.session_id]
        return True

    def reset(self) -> None:
        """Caller uses this for stream/source/epoch change, never cross-stream join."""
        self._steps.clear()
        self._bytes = self._chunks = 0
