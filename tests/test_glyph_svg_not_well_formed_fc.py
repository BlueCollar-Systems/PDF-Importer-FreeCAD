"""Glyphs and geometry text modes on a page whose glyph SVG is not well-formed XML.

PyMuPDF's glyph SVG (text_as_path) copies each glyph's source text into a
data-text attribute. A control character such as U+0014 becomes a character
reference that XML 1.0 forbids, so the SVG cannot be parsed. ET.ParseError is a
SyntaxError. The per-item text ladder catches any exception and falls back, but
the narrower handlers (RuntimeError, ValueError, TypeError, OSError,
ImportError, AttributeError; for example _render_requested_svg_text) let it
escape. Every glyph SVG reader now declines with a ValueError and a stated
reason. Text here is fictional; the control character comes from a synthetic
font.
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import fitz
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "PDFVectorImporter" / "src"))
import PDFGlyphFill as glyph_fill  # noqa: E402
import PDFSvgTextRenderer as renderer  # noqa: E402
from test_image_paint_order_fc import _control_character_text  # noqa: E402

# What PDFImporterCore._render_requested_svg_text treats as a declined
# representation; anything else escapes it.
TEXT_MODE_FALLBACK_CATCHES = (RuntimeError, ValueError, TypeError, OSError, ImportError, AttributeError)


def glyph_svg_with_control_character():
    doc = fitz.open()
    page = doc.new_page(width=200, height=100)
    page.insert_text((20, 40), "PLAIN TEXT", fontsize=10)
    _control_character_text(doc, page, 20, 70)
    return doc, page.get_svg_image(text_as_path=1)


def test_premise_the_glyph_svg_is_unreadable_but_its_placements_are_found():
    doc, svg = glyph_svg_with_control_character()
    with pytest.raises(ET.ParseError):
        ET.fromstring(svg)
    assert not issubclass(ET.ParseError, TEXT_MODE_FALLBACK_CATCHES)
    # Placements are read with a regular expression, so glyphs mode does get
    # as far as the glyph fill rules on such a page.
    assert renderer._parse_use_placements(svg)
    doc.close()


def test_glyph_fill_rules_decline_an_unreadable_svg_as_unsupported_paint():
    doc, svg = glyph_svg_with_control_character()
    ids = [row[0] for row in renderer._parse_use_placements(svg)]
    for kwargs in ({}, {"with_clips": True}, {"with_clips": True, "defer_errors": True}):
        with pytest.raises(ValueError, match="not well-formed XML") as caught:
            glyph_fill.placement_fill_rules(svg, ids, **kwargs)
        assert isinstance(caught.value, TEXT_MODE_FALLBACK_CATCHES)
        assert isinstance(caught.value.__cause__, ET.ParseError)
    doc.close()


def test_filtered_glyph_source_check_declines_an_unreadable_svg_too():
    doc, svg = glyph_svg_with_control_character()
    with pytest.raises(ValueError, match="not well-formed XML") as caught:
        renderer._svg_filtered_glyph_sources(svg)
    assert isinstance(caught.value, TEXT_MODE_FALLBACK_CATCHES)
    doc.close()


def test_readable_glyph_svg_is_unchanged():
    doc = fitz.open()
    page = doc.new_page(width=200, height=100)
    page.insert_text((20, 40), "PLAIN TEXT", fontsize=10)
    svg = page.get_svg_image(text_as_path=1)
    ids = [row[0] for row in renderer._parse_use_placements(svg)]
    assert ids
    assert len(glyph_fill.placement_fill_rules(svg, ids, with_clips=True)) == len(ids)
    assert renderer._svg_filtered_glyph_sources(svg) == []
    doc.close()
