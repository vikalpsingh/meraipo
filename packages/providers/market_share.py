"""Shared editorial copy must be corroborated by the verified daily brief."""

import asyncio
import re
from html.parser import HTMLParser

import httpx

URL = "https://chatgpt.com/share/6b2bf8f7-7ca0-83ec-858f-61a2d3b9760c"


class Section(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "noscript"):
            self.hidden += 1
        if not self.hidden and tag in ("h1", "h2", "h3", "h4", "p", "li", "br", "pre", "article"):
            self.lines.append("\n## " if tag.startswith("h") else "\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template", "noscript"):
            self.hidden = max(0, self.hidden - 1)
        if tag in ("article", "footer"):
            self.lines.append("\n## END\n")

    def handle_data(self, data):
        if not self.hidden:
            self.lines.append(data)


def extract(html, day):
    parser = Section()
    parser.feed(html)
    sections = re.split(r"(?m)^## ", "".join(parser.lines))
    for section in reversed(sections):
        lines = [line.strip() for line in section.splitlines() if line.strip()]
        if len(lines) < 2 or not re.fullmatch(
            r"MeraIPO\s*[—–-]\s*Single X Premium post", lines[0], re.I
        ):
            continue
        if not re.fullmatch(
            r"(?:📊\s*)?MeraIPO Morning Market Brief\s*[|—–-]\s*0?"
            + str(day.day)
            + day.strftime(" %b %Y"),
            lines[1],
            re.I,
        ):
            continue
        text = "\n".join(lines[1:])
        if 100 <= len(text) <= 25000 and "Nifty" in text and "Sensex" in text:
            return {
                "status": "Dated section found. Publication requires matching verified figures.",
                "text": text,
            }
    return {
        "status": "No matching dated Premium section found. The share may be stale or require rendering."
    }


async def preview(day):
    from packages.shared.config import settings

    if settings().environment == "test":
        return {"status": "Offline test"}
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(timeout=4, follow_redirects=False) as client,
        ):
            async with client.stream("GET", URL) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 2000000:
                        return {"status": "Share exceeded the preview size limit."}
                    body.extend(chunk)
                return extract(body.decode("utf-8", "replace"), day)
    except (TimeoutError, httpx.HTTPError, ValueError):
        return {"status": "Public share unavailable. Research continues independently."}


def matches_verified(candidate, canonical):
    """Allow editorial formatting, never extra claims or changed signs."""
    from packages.shared.x_publishing import weighted_length

    if not candidate or weighted_length(candidate) > 25000:
        return False

    def lines(text):
        for line in text.splitlines():
            line = line.strip().replace("−", "-")
            line = re.sub(r"^[•📊]\s*", "", line)
            line = re.sub(r"(?<=\D):(?=\s)", "", line)
            line = re.sub(r"\s+", " ", line).casefold()
            if line:
                yield line

    actual, expected = list(lines(candidate)), list(lines(canonical))
    if not actual or actual[0] != expected[0]:
        return False
    # Keep context intact. A shorter post may omit complete optional blocks, never
    # a date, a caveat or a line inside the Indian benchmark section.
    cursor = 0
    included_india = False
    for block in canonical.split("\n\n"):
        group = list(lines(block))
        if group and actual[cursor : cursor + len(group)] == group:
            cursor += len(group)
            if "India Market Update" in block:
                included_india = True
    return included_india and cursor == len(actual)
