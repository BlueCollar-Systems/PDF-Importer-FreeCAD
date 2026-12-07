# -*- coding: utf-8 -*-
# markup_annotations.py -- what a page's PDF markups painted, measured
# BlueCollar Systems -- BUILT. NOT BOUGHT.
"""Find the drawing rows, text spans and pictures a page's markup annotations painted.

Approval drawings come back with markups made in a PDF viewer: clouds, callouts,
text boxes, ink, stamps and lines. In the PDF these are annotations, not page
content, but MuPDF paints their appearances into the same ``get_drawings()`` and
``get_text()`` results as the page's own lines and text, and nothing in those
results tells the two apart. Hosts put markups on their own layer,
``PDF MARKUPS``; this module only says which items are markups. It never
changes an item.

The method is measured, never guessed:

* MuPDF paints a page in a fixed order: the page's content stream, then its
  annotations in /Annots order, then its form fields. Whatever an annotation
  painted is therefore at the END of every extraction result.
* A twin of the document, opened again from the same file, has that page's
  content stream removed and only a chosen run of annotations left in /Annots.
  The same extraction on the twin page returns exactly what those annotations
  paint, with the same appearance MuPDF uses for the real page (including the
  one it synthesises for an annotation without an appearance stream).
* The real result is compared with the twin's from the end, entry for entry.
  Only entries that are equal in every key are attributed to annotations
  (drawing rows may differ only in their paint order, by one constant offset
  per run). The first entry that differs ends the attribution: it and
  everything before it stay page content exactly as before and are counted as
  unproven. That is where MuPDF can join an annotation's first text to the
  page's last text line.

Annotations that paint nothing on the real page (Hidden, NoView, optional
content switched off) paint nothing on the twin either, so nothing is moved
for them. Flattened markups are page content: the twin never runs the content
stream, so they are never attributed. Link, Widget (form field) and Popup
annotations are not markups, and neither are the other types the PDF
specification does not list as markup annotations (Watermark, Screen,
PrinterMark, TrapNet, 3D, Movie, RichMedia); what they paint stays page content.

A page without markup annotations costs one read of its /Annots array and is
returned untouched.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MARKUP_LAYER = "PDF MARKUPS"
# Drawing-row key set (to True) on every row a markup annotation painted.
MARKUP_KEY = "bcs_markup"

# PDF 32000-1 table 169/170 (and ISO 32000-2 Projection): the annotation types
# whose "Markup" column is yes.
MARKUP_SUBTYPES = frozenset({
    "Text", "FreeText", "Line", "Square", "Circle", "Polygon", "PolyLine",
    "Highlight", "Underline", "Squiggly", "StrikeOut", "Stamp", "Caret", "Ink",
    "FileAttachment", "Sound", "Redact", "Projection",
})
# MuPDF never paints these: Link is not loaded as an annotation and Popup is
# skipped by the renderer. They are left out of the runs so that the Popup
# Bluebeam writes after every markup does not split one run into many.
_NEVER_PAINTED = frozenset({"Link", "Popup"})

STATUS_NONE = "none"                # no markup annotation on the page
STATUS_PROVEN = "proven"            # every twin entry matched
STATUS_PARTIAL = "partial"          # some twin entries could not be matched
STATUS_UNAVAILABLE = "unavailable"  # the page could not be measured

_MISMATCH = object()


@dataclass
class MarkupMatch:
    """Which entries of one extraction result markup annotations painted."""

    status: str = STATUS_NONE
    annotations: Tuple[Tuple[int, str], ...] = ()   # (xref, subtype), /Annots order
    indices: Tuple[int, ...] = ()                  # positions in the real result
    unproven: int = 0                              # markup entries left as content
    reason: str = ""

    @property
    def by_subtype(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for _, subtype in self.annotations:
            counts[subtype] = counts.get(subtype, 0) + 1
        return dict(sorted(counts.items()))


@dataclass
class _Run:
    markup: bool
    xrefs: List[int] = field(default_factory=list)


def _subtype(doc, xref: int) -> str:
    try:
        kind, value = doc.xref_get_key(xref, "Subtype")
    except Exception:  # noqa: BLE001 - an unreadable entry is not a markup
        return ""
    return value[1:] if kind == "name" and value.startswith("/") else ""


def page_annotations(page) -> Tuple[List[Tuple[int, str]], List[_Run], str]:
    """Return (markup annotations, paint runs, reason) for one page.

    Runs follow MuPDF's paint order: annotations in /Annots order, then form
    fields in /Annots order. Consecutive annotations of the same kind (markup or
    not) share one run so the twin is opened once per run, not per annotation.
    """
    annot_xrefs = getattr(page, "annot_xrefs", None)
    doc = getattr(page, "parent", None)
    if not callable(annot_xrefs) or doc is None or not hasattr(doc, "xref_get_key"):
        return [], [], ""
    entries = []
    for row in annot_xrefs() or ():
        xref = int(row[0])
        entries.append((xref, _subtype(doc, xref) if xref > 0 else ""))
    markups = [(xref, subtype) for xref, subtype in entries if subtype in MARKUP_SUBTYPES]
    if not markups:
        return [], [], ""
    painted = [entry for entry in entries if entry[1] not in _NEVER_PAINTED]
    ordered = ([entry for entry in painted if entry[1] != "Widget"]
               + [entry for entry in painted if entry[1] == "Widget"])
    runs: List[_Run] = []
    reason = ""
    for xref, subtype in ordered:
        if xref <= 0:
            # A direct annotation dictionary cannot be referenced from a twin's
            # /Annots, so the runs after it cannot be reproduced.
            reason = "an annotation is a direct object and cannot be isolated"
            runs = []
            continue
        is_markup = subtype in MARKUP_SUBTYPES
        if not runs or runs[-1].markup != is_markup:
            runs.append(_Run(is_markup))
        runs[-1].xrefs.append(xref)
    return markups, runs, reason


def _open_twin(doc):
    """A second, independent copy of ``doc``; the caller closes it."""
    name = str(getattr(doc, "name", "") or "")
    if name and os.path.isfile(name):
        twin = type(doc)(name)
    else:
        twin = type(doc)(stream=doc.tobytes(), filetype="pdf")
    if getattr(twin, "needs_pass", False):
        twin.close()
        raise ValueError("the document twin needs a password")
    return twin


def _twin_results(page, runs: Sequence[_Run], extract: Callable[[Any], Sequence]) -> List[List]:
    """``extract`` of the page painted with no content and only one run's annotations."""
    results = []
    page_xref = int(page.xref)
    page_index = int(page.number)
    for run in runs:
        twin = _open_twin(page.parent)
        try:
            twin.xref_set_key(page_xref, "Contents", "null")
            twin.xref_set_key(page_xref, "Annots",
                              "[" + " ".join("%d 0 R" % xref for xref in run.xrefs) + "]")
            results.append(list(extract(twin.load_page(page_index)) or ()))
        finally:
            twin.close()
    return results


def _match_runs(full: Sequence, runs: Sequence[_Run], twin: Sequence[Sequence],
                same: Callable[[Any, Any], bool],
                offset: Optional[Callable[[Any, Any], Any]] = None):
    """Attribute the tail of ``full`` to ``runs``, last run first.

    Returns (markup indices, unproven markup entries). ``offset`` gives the
    value that must stay constant across one run (paint order difference).
    """
    position = len(full)
    indices: List[int] = []
    unproven = 0
    for run_index in range(len(runs) - 1, -1, -1):
        entries = twin[run_index]
        count = 0
        constant = None
        while count < len(entries) and position - count - 1 >= 0:
            real, wanted = full[position - count - 1], entries[len(entries) - count - 1]
            if not same(real, wanted):
                break
            if offset is not None:
                step = offset(real, wanted)
                if step is _MISMATCH or (constant is not None and step is not None
                                         and step != constant):
                    break
                if step is not None:
                    constant = step
            count += 1
        if runs[run_index].markup:
            indices.extend(range(position - count, position))
        position -= count
        if count < len(entries):
            unproven = sum(len(twin[i]) for i in range(run_index + 1) if runs[i].markup) - (
                count if runs[run_index].markup else 0)
            break
    return tuple(sorted(indices)), unproven


def _measure(page, full: Sequence, extract, same, offset=None) -> MarkupMatch:
    try:
        markups, runs, reason = page_annotations(page)
    except Exception as exc:  # noqa: BLE001 - measuring must never cost the page
        return MarkupMatch(STATUS_UNAVAILABLE, reason="%s: %s" % (type(exc).__name__, exc))
    if not markups:
        return MarkupMatch()
    result = MarkupMatch(STATUS_UNAVAILABLE, annotations=tuple(markups), reason=reason)
    if not runs:
        return result
    try:
        twin = _twin_results(page, runs, extract)
        indices, unproven = _match_runs(full, runs, twin, same, offset)
    except Exception as exc:  # noqa: BLE001 - one unreadable twin leaves the page as it was
        result.reason = "%s: %s" % (type(exc).__name__, exc)
        return result
    result.indices = indices
    result.unproven = unproven
    result.status = STATUS_PARTIAL if unproven or reason else STATUS_PROVEN
    if unproven and not result.reason:
        result.reason = "the first markup entries could not be told apart from page content"
    return result


def _without_seqno(row) -> Dict[str, Any]:
    return {key: value for key, value in row.items() if key != "seqno"}


def _rows_same(real, wanted) -> bool:
    return _without_seqno(real) == _without_seqno(wanted)


def _seqno_offset(real, wanted):
    """How far the real paint order is ahead of the twin's (content painted first)."""
    left, right = real.get("seqno"), wanted.get("seqno")
    if left is None and right is None:
        return None
    if type(left) is not int or type(right) is not int or left < right:
        return _MISMATCH
    return left - right


def tag_markup_rows(page, rows: List[dict], *, extended: bool = True) -> MarkupMatch:
    """Set ``row[MARKUP_KEY] = True`` on every drawing row a markup painted.

    ``rows`` must be exactly what ``page.get_drawings(extended=extended)``
    returned; they are tagged in place and nothing else about them changes.
    """
    match = _measure(page, rows,
                     lambda twin_page: twin_page.get_drawings(extended=extended),
                     _rows_same, _seqno_offset)
    for index in match.indices:
        rows[index][MARKUP_KEY] = True
    return match


def flat_text_spans(tdict) -> List[Tuple[Tuple[int, int, int], dict]]:
    """((block, line, span), span) for every text span, in extraction order."""
    spans = []
    for block_index, block in enumerate((tdict or {}).get("blocks", ()) or ()):
        if not isinstance(block, dict) or block.get("type") != 0:
            continue
        for line_index, line in enumerate(block.get("lines", ()) or ()):
            for span_index, span in enumerate(line.get("spans", ()) or ()):
                spans.append(((block_index, line_index, span_index), span))
    return spans


def markup_text_spans(page, tdict, extract: Callable[[Any], dict]) -> Tuple[frozenset, MarkupMatch]:
    """(block, line, span) keys of ``tdict`` spans a markup painted.

    ``tdict`` must be ``extract(page)`` before anything rewrote its spans;
    ``extract`` is run on the twin page to produce the comparison spans.
    """
    full = flat_text_spans(tdict)
    match = _measure(page, [span for _, span in full],
                     lambda twin_page: [span for _, span in flat_text_spans(extract(twin_page))],
                     lambda real, wanted: real == wanted)
    return frozenset(full[index][0] for index in match.indices), match


def _image_same(real, wanted) -> bool:
    return ({k: v for k, v in real.items() if k != "number"}
            == {k: v for k, v in wanted.items() if k != "number"})


def markup_image_infos(page, infos: List[dict], **kwargs) -> MarkupMatch:
    """Positions in ``page.get_image_info(**kwargs)`` of pictures a markup painted."""
    return _measure(page, infos, lambda twin_page: twin_page.get_image_info(**kwargs),
                    _image_same)


def summarize(match: Optional[MarkupMatch]) -> Dict[str, Any]:
    """Plain, JSON-ready record of one measurement."""
    match = match or MarkupMatch()
    record: Dict[str, Any] = {
        "status": match.status,
        "annotations": len(match.annotations),
        "by_subtype": match.by_subtype,
        "items": len(match.indices),
        "unproven": int(match.unproven),
    }
    if match.reason:
        record["reason"] = str(match.reason)[:300]
    return record
