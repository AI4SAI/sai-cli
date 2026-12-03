"""Read one native squeue JSON document, releasing each raw job after projection."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Callable, Iterable
from typing import Any

from .errors import UnavailableError
from .native_values import invalid_native, native_header


_SPACE = re.compile(r"[ \t\r\n]*")


class _JSONInput:
    def __init__(self, chunks: Iterable[bytes], limit: int):
        self.chunks = codecs.iterdecode(chunks, "utf-8")
        self.limit = limit
        self.decoder = json.JSONDecoder()
        self.text = ""
        self.pos = 0

    def peek(self) -> str:
        while True:
            self.pos = _SPACE.match(self.text, self.pos).end()
            if self.pos < len(self.text):
                return self.text[self.pos]
            self.text = next(self.chunks, "")
            self.pos = 0
            if not self.text:
                return ""

    def take(self, token: str) -> None:
        if self.peek() != token:
            raise invalid_native()
        self.pos += 1

    def check_size(self, end: int) -> None:
        if (end - self.pos > self.limit // 4
                and len(self.text[self.pos:end].encode("utf-8")) > self.limit):
            raise UnavailableError("a single native queue record is too large",
                                   code="native_response_too_large")

    def value(self) -> Any:
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.text, self.pos)
            except json.JSONDecodeError:
                pass
            else:
                # A number at a chunk boundary can still gain digits or an exponent.
                if end < len(self.text) and self.text[end] in " \t\n\r,:]}":
                    self.check_size(end)
                    self.pos = end
                    return value
            self.check_size(len(self.text))
            tail = self.text[self.pos:]
            parts = [tail]
            # Grow geometrically so a large individual job is not repeatedly
            # copied and decoded for every pipe read.
            needed = max(1, min(len(tail), self.limit - len(tail) + 1))
            for chunk in self.chunks:
                parts.append(chunk)
                needed -= len(chunk)
                if needed <= 0:
                    break
            if len(parts) == 1:
                raise invalid_native()
            self.text = "".join(parts)
            self.pos = 0


def read_job_document(chunks: Iterable[bytes], add_job: Callable[[Any], None], *,
                      max_record_bytes: int) -> tuple[str, int]:
    source = _JSONInput(chunks, max_record_bytes)
    header = {}
    saw_jobs = False
    try:
        source.take("{")
        while True:
            key = source.value()
            if not isinstance(key, str):
                raise invalid_native()
            source.take(":")
            if key == "jobs":
                if saw_jobs:
                    raise invalid_native()
                saw_jobs = True
                source.take("[")
                if source.peek() != "]":
                    while True:
                        add_job(source.value())
                        if source.peek() == "]":
                            break
                        source.take(",")
                source.take("]")
            else:
                value = source.value()
                if key in ("meta", "warnings", "errors"):
                    header[key] = value
            if source.peek() == "}":
                break
            source.take(",")
        source.take("}")
        # Exhaust stdout, including the native exit status, before publishing.
        if source.peek():
            raise invalid_native()
        observation = native_header(header)
        if not saw_jobs:
            raise invalid_native()
    except (ValueError, RecursionError) as exc:
        raise invalid_native() from exc
    return observation
