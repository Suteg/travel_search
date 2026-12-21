"""Drop the parts of a public Google travel page that no check reads, as it downloads.

A flight results page is 2 to 4.5 MB decoded. About 1.4 MB is CSS, 0.3 MB is unrelated script and,
on a rendered one-way page, 2.4 MB is result-card markup whose data ``ds:1`` already holds.
The checks read the ``ds:1`` script, a few labelled controls and the selected-trip header.
The hotel search reads only its ``ds:0`` script and the block phrases.

An element is dropped only when it holds none of the text a check looks for, so a page that
echoes a second currency or a stray chip still shows it. Everything not recognised is kept.
"""

from __future__ import annotations

import re

_OPEN = re.compile(rb"<(style|script|li)[\s>]")
_LI = re.compile(rb"<li[\s>]|</li>")
# Everything google_flights_public, google_flights_page and google_hotels look for outside
# their data script, plus the block phrases and the consent form. Keep this in step with
# those checks. One literal or one literal prefix per entry: an alternation of whole words
# scans 10 times slower.
_READ_WORDS = (b"raffic", b"Selected", b"Choose return", b"round trip", b"/sorry/")
_READ_MARKUP = (
    re.compile(rb"<(?:form|input|script|style)"),
    re.compile(rb"role=[\"']?(?:combobox|heading)"),
    re.compile(rb"aria-(?:value|live|label=[\"']?\s*(?:Where|Number|Currency))"),
)
_SCRIPT_READ = (b"ds:0", b"ds:1", b"raffic", b"/sorry/", b"<!--")
# A result card is about 13 KB. Small list items stay, so header text keeps its spacing.
_CARD_BYTES = 4096
_DRAIN_BYTES = 262_144
_TAG_TAIL = 8


class PageFilter:
    """Feed it decoded body chunks; ``result`` is the reduced page."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._kept: list[bytes] = []
        self._drain_at = _DRAIN_BYTES
        self._in_style = False

    def feed(self, chunk: bytes) -> int:
        self._buffer += chunk
        if len(self._buffer) >= self._drain_at:
            self._drain(final=False)
        return len(chunk)

    def result(self) -> bytes:
        self._drain(final=True)
        page = b"".join(self._kept)
        self._kept = [page]
        return page

    def _drain(self, *, final: bool) -> None:
        data = bytes(self._buffer)
        keep = self._kept.append
        position = 0
        while True:
            if self._in_style:
                end = data.find(b"</style>", position)
                if end < 0:
                    # The close tag may be split across chunks.
                    position = len(data) if final else max(position, len(data) - _TAG_TAIL)
                    break
                self._in_style = False
                position = end + 8
            match = _OPEN.search(data, position)
            if match is None:
                end = len(data) if final else max(position, len(data) - _TAG_TAIL)
                keep(data[position:end])
                position = end
                break
            start = match.start()
            keep(data[position:start])
            position = start
            kind = match.group(1)
            if kind == b"style":
                self._in_style = True
                continue
            if kind == b"script":
                end = data.find(b"</script>", start)
                if end < 0:
                    if final:
                        keep(data[start:])
                        position = len(data)
                    break
                position = end + 9
                if any(data.find(word, start, position) >= 0 for word in _SCRIPT_READ):
                    keep(data[start:position])
                continue
            end = _li_end(data, start)
            if end < 0 and not final:
                break
            if end - start >= _CARD_BYTES and not _is_read(data, start, end):
                position = end
                continue
            # Keep this tag and look inside: a kept item may hold items that can go.
            position = match.end()
            keep(data[start:position])
        self._buffer = bytearray(data[position:])
        # An element still open waits for its end. Doubling keeps the rescans linear.
        self._drain_at = max(_DRAIN_BYTES, 2 * len(self._buffer))


def _is_read(data: bytes, start: int, end: int) -> bool:
    return any(data.find(word, start, end) >= 0 for word in _READ_WORDS) or any(
        pattern.search(data, start, end) for pattern in _READ_MARKUP
    )


def _li_end(data: bytes, start: int) -> int:
    """Index after the ``</li>`` that closes the item opened at ``start``, or -1."""
    depth = 0
    for match in _LI.finditer(data, start):
        depth += -1 if match.group() == b"</li>" else 1
        if depth == 0:
            return match.end()
    return -1


def filter_page(body: bytes) -> bytes:
    """The reduced page for a body already in hand."""
    page = PageFilter()
    page.feed(body)
    return page.result()
