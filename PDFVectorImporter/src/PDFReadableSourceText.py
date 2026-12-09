"""Round-trip source text through FreeCAD's PropertyString save filter.

FreeCAD 26 ``App::PropertyString::Save`` runs ``encodeAttribute`` and then
``Base::Persistence::validateXMLString``. That second step replaces every
code point XML 1.0 forbids or discourages with ``_``. The SHA-256 fingerprint
is hex, so it survives. The readable property does not.

Ordinary text is stored unchanged, including Unicode dingbats such as U+2713.
Only a string that contains a filtered code point, or that already begins with
the escape prefix, is rewritten. The rewrite is ASCII-safe and reversible.
"""
from __future__ import annotations

_PREFIX = "pdfsrc1:"


def _xml_property_safe(codepoint: int) -> bool:
    """Match FreeCAD 26 ``Persistence::validateXMLString`` keep/replace rules."""
    if codepoint in (0x9, 0xA, 0xD):
        return True
    allowed = (
        0x20 <= codepoint <= 0xD7FF
        or 0xE000 <= codepoint <= 0xFFFD
        or 0x10000 <= codepoint <= 0x10FFFF
    )
    if not allowed:
        return False
    if 0x7F <= codepoint <= 0x84 or 0x86 <= codepoint <= 0x9F:
        return False
    if 0xFDD0 <= codepoint <= 0xFDEF:
        return False
    if codepoint >= 0x10000 and (codepoint & 0xFFFF) >= 0xFFFE:
        return False
    return True


def _escape_payload(text: str) -> str:
    parts: list[str] = []
    for character in text:
        codepoint = ord(character)
        if character == "\\":
            parts.append("\\\\")
        elif not _xml_property_safe(codepoint):
            if codepoint <= 0xFFFF:
                parts.append("\\u%04x" % codepoint)
            else:
                parts.append("\\U%08x" % codepoint)
        else:
            parts.append(character)
    return "".join(parts)


def _unescape_payload(payload: str) -> str:
    characters: list[str] = []
    index = 0
    limit = len(payload)
    while index < limit:
        if payload[index] != "\\":
            characters.append(payload[index])
            index += 1
            continue
        if index + 1 >= limit:
            raise ValueError("readable source text escape is truncated")
        marker = payload[index + 1]
        if marker == "\\":
            characters.append("\\")
            index += 2
            continue
        if marker == "u" and index + 6 <= limit:
            digits = payload[index + 2 : index + 6]
            if len(digits) == 4 and all(ch in "0123456789abcdefABCDEF" for ch in digits):
                characters.append(chr(int(digits, 16)))
                index += 6
                continue
        if marker == "U" and index + 10 <= limit:
            digits = payload[index + 2 : index + 10]
            if len(digits) == 8 and all(ch in "0123456789abcdefABCDEF" for ch in digits):
                codepoint = int(digits, 16)
                if codepoint > 0x10FFFF:
                    raise ValueError("readable source text escape is out of range")
                characters.append(chr(codepoint))
                index += 10
                continue
        raise ValueError("readable source text escape is invalid")
    return "".join(characters)


def encode_readable_property_text(text: str) -> str:
    """Return text that survives FreeCAD's PropertyString save filter.

    Safe text, including Zapf Dingbat code points in U+2700–U+27BF, is
    returned unchanged. A control or XML-discouraged character is stored as
    a ``\\u`` / ``\\U`` escape under the ``pdfsrc1:`` prefix.
    """
    if not isinstance(text, str):
        raise TypeError("readable source text must be a string")
    needs_escape = text.startswith(_PREFIX) or any(
        not _xml_property_safe(ord(character)) for character in text
    )
    if not needs_escape:
        return text
    return _PREFIX + _escape_payload(text)


def decode_readable_property_text(text: str) -> str:
    """Reverse :func:`encode_readable_property_text`. Unprefixed text is original."""
    if not isinstance(text, str):
        raise TypeError("readable source text must be a string")
    if not text.startswith(_PREFIX):
        return text
    return _unescape_payload(text[len(_PREFIX) :])
