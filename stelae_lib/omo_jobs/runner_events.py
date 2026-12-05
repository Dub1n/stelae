"""Project assistant text from runner JSONL without retaining raw events."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Final

from . import metadata
from .mailbox import RESULT_BYTES
from .progress import Tail, extend
from .wait import visible

LINE_BYTES: Final = 65_536


class RunnerEvents:
    """Accumulate one bounded input line and the latest safe terminal output."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self.emit = emit
        self.line = bytearray()
        self.discarding = False
        self.output = b""
        self.progress = Tail(blocks=[], gap=False, truncated=False)
        self.progress_tail: Tail | None = None
        self._metadata: metadata.Capture | None = None

    @property
    def terminal_metadata(self) -> metadata.Capture | None:
        return None if self.line or self.discarding else self._metadata

    def feed(self, chunk: bytes) -> None:
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            ended = index < len(parts) - 1
            if not self.discarding:
                if len(self.line) + len(part) + int(ended) > LINE_BYTES:
                    self.line.clear()
                    self.output = b""
                    self.progress = Tail(blocks=[], gap=True, truncated=False)
                    self.progress_tail = None
                    self._metadata = None
                    self.discarding = True
                else:
                    self.line.extend(part)
            if ended:
                if not self.discarding:
                    self.record(bytes(self.line))
                self.line.clear()
                self.discarding = False

    def record(self, line: bytes) -> None:
        if len(line) > LINE_BYTES:
            self.output = b""
            self._metadata = None
            return
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            self._metadata = None
            return
        if not isinstance(event, dict):
            return
        message = event.get("message")
        if event.get("type") == "message_update":
            if isinstance(message, dict) and message.get("role") != "assistant":
                return
            update = event.get("assistantMessageEvent")
            if isinstance(update, dict) and update.get("type") == "text_end" and isinstance(update.get("content"), str):
                self.emit(visible(update["content"])[0])
            return
        if event.get("type") != "message_end" or not isinstance(message, dict) or message.get("role") != "assistant":
            return
        self.output = b""
        self.progress_tail = None
        self._metadata = None
        if message.get("stopReason") not in ("stop", "length", "toolUse"):
            return
        content = message.get("content")
        if not isinstance(content, list):
            return
        blocks = [block["text"] for block in content if isinstance(block, dict)
                  and block.get("type") == "text" and isinstance(block.get("text"), str)]
        if message.get("stopReason") == "toolUse":
            self.progress = extend(self.progress, blocks)
        else:
            self.progress_tail = self.progress
            self.progress = Tail(blocks=[], gap=False, truncated=False)
        text = "\n".join(blocks)
        text, clipped = visible(text, RESULT_BYTES)
        if text.strip() and message.get("stopReason") != "toolUse":
            self._metadata = metadata.from_assistant(message)
        # Preserve the byte-based settle contract even if clipping split a codepoint.
        encoded = text.encode()
        self.output = encoded.ljust(RESULT_BYTES + 1, b" ") if clipped else encoded
