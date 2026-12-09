"""Readable source text must survive FreeCAD's PropertyString save filter."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "PDFVectorImporter" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PDFReadableSourceText import (  # noqa: E402
    decode_readable_property_text,
    encode_readable_property_text,
)


# FreeCAD 26 Persistence::validateXMLString, including the discouraged ranges.
def _freecad_property_save(text: str) -> str:
    kept: list[str] = []
    for character in text:
        codepoint = ord(character)
        allowed = codepoint in (0x9, 0xA, 0xD) or (
            0x20 <= codepoint <= 0xD7FF
            or 0xE000 <= codepoint <= 0xFFFD
            or 0x10000 <= codepoint <= 0x10FFFF
        )
        discouraged = (
            0x7F <= codepoint <= 0x84
            or 0x86 <= codepoint <= 0x9F
            or 0xFDD0 <= codepoint <= 0xFDEF
            or (codepoint >= 0x10000 and (codepoint & 0xFFFF) >= 0xFFFE)
        )
        kept.append(character if allowed and not discouraged else "_")
    return "".join(kept)


def test_zapf_dingbat_unicode_stays_readable_and_survives_the_host_filter():
    """U+2713 is a Zapf Dingbats check mark and is legal XML."""
    text = "MARK \u2713"
    stored = encode_readable_property_text(text)
    assert stored == text
    assert _freecad_property_save(stored) == text
    assert decode_readable_property_text(_freecad_property_save(stored)) == text


def test_control_and_discouraged_symbol_codes_round_trip_instead_of_underscore():
    """Raw ZapfDingbats bytes often arrive as C0/C1 codes, which FreeCAD stores as '_'."""
    text = "A\u0014\u007f\u0095\U0001fffe"
    raw_saved = _freecad_property_save(text)
    assert raw_saved == "A____"
    stored = encode_readable_property_text(text)
    assert stored.startswith("pdfsrc1:")
    assert "_" not in stored
    assert _freecad_property_save(stored) == stored
    assert decode_readable_property_text(stored) == text
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() != hashlib.sha256(
        stored.encode("utf-8")
    )


def test_ordinary_text_and_a_literal_prefix_round_trip():
    assert encode_readable_property_text(" W12x30 ") == " W12x30 "
    assert encode_readable_property_text("path\\to\\note") == "path\\to\\note"
    # U+0085 is the XML gap FreeCAD keeps between the two C1 discouraged ranges.
    assert encode_readable_property_text("kept\u0085") == "kept\u0085"
    prefixed = "pdfsrc1:already"
    stored = encode_readable_property_text(prefixed)
    assert stored != prefixed
    assert decode_readable_property_text(stored) == prefixed
    assert decode_readable_property_text("MARK \u2713") == "MARK \u2713"


def test_a_dingbat_beside_a_control_character_keeps_the_dingbat_visible():
    text = "\u2713\u0014"
    stored = encode_readable_property_text(text)
    assert stored == "pdfsrc1:\u2713\\u0014"
    assert decode_readable_property_text(_freecad_property_save(stored)) == text


def test_invalid_escape_is_rejected():
    with pytest.raises(ValueError, match="invalid"):
        decode_readable_property_text("pdfsrc1:\\u12")


def test_persisted_3d_text_keeps_the_original_fingerprint():
    import PDFImporterCore as core

    class Host:
        def __init__(self):
            self.PropertiesList = []

        def addProperty(self, _kind, name, _group):
            self.PropertiesList.append(name)
            setattr(self, name, None)

        def setEditorMode(self, _name, _mode):
            return None

    def persist(text: str) -> Host:
        host = Host()
        core._persist_text3d_source_metadata(
            host,
            source_text=text,
            font_path="C:/fonts/SyntheticDingbats.ttf",
            font_sha256="",
            depth=0.2,
            target_advance_fc=4.0,
            horizontal_scale=1.0,
        )
        return host

    plain = persist(" W12x30 ")
    assert plain.PDFSourceText == " W12x30 "
    symbol = persist("\u2713")
    assert symbol.PDFSourceText == "\u2713"
    assert symbol.PDFSourceTextSHA256 == hashlib.sha256(
        "\u2713".encode("utf-8")
    ).hexdigest()
    control = persist("\u0014")
    assert control.PDFSourceText == "pdfsrc1:\\u0014"
    assert _freecad_property_save(control.PDFSourceText) == control.PDFSourceText
    assert core.decode_readable_property_text(control.PDFSourceText) == "\u0014"
    assert control.PDFSourceTextSHA256 == hashlib.sha256(
        "\u0014".encode("utf-8")
    ).hexdigest()
