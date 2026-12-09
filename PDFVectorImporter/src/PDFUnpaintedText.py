"""Bind unpainted structured text to ignored glyphs in the original PDF."""
from collections import Counter, defaultdict


def _has_no_text_paint(span):
    # MuPDF char_flags bits 3 and 4 are filled and stroked. Alpha alone can
    # also be zero for clipping text, or for a painted transparent glyph.
    if not isinstance(span, dict):
        return False
    flags = span.get("char_flags")
    return type(flags) is int and not flags & (8 | 16) and span.get("alpha") == 0


def original_unpainted_text_records(page, items):
    candidates = [item for item in items if _has_no_text_paint(item.get("span"))]
    if not candidates:
        return {}
    try:
        # Use the same default extraction flags as the canonical DICT so text
        # blocks keep their original indices even when images precede them.
        blocks = page.get_text("rawdict")["blocks"]
        traces = page.get_texttrace()
        paint_log = page.get_bboxlog()
        return _match_ignored_glyphs(candidates, blocks, traces, paint_log)
    except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError):
        # Missing or incompatible source evidence leaves the usual delivery
        # path in control. Never suppress a glyph on one signal alone.
        return {}


def _match_ignored_glyphs(candidates, blocks, traces, paint_log):
    occurrences = defaultdict(list)
    for trace in traces:
        sequence = trace["seqno"]
        if (trace["type"] != 3 or not 0 <= sequence < len(paint_log)
                or paint_log[sequence][0] != "ignore-text"):
            continue
        for codepoint, _glyph, origin, _bounds in trace["chars"]:
            occurrences[trace["font"], codepoint, tuple(origin)].append(sequence)

    consumed = Counter()
    records = {}
    for item in candidates:
        try:
            line = blocks[item["block_index"]]["lines"][item["line_index"]]
            span = line["spans"][item["span_index"]]
        except (IndexError, KeyError):
            continue
        chars = span["chars"]
        if (not _has_no_text_paint(span) or span["font"] != item["span"]["font"]
                or tuple(span["origin"]) != item["origin"] or tuple(span["bbox"]) != item["bbox"]
                or tuple(line["dir"]) != item["line_direction"]
                or "".join(char["c"] for char in chars) != item["text"]):
            continue
        matched = Counter()
        sequences = set()
        for char in chars:
            # A layout-inserted space never has a source paint operation.
            if char["c"] == " " and char.get("synthetic") is True:
                continue
            if len(char["c"]) != 1:
                break
            key = span["font"], ord(char["c"]), tuple(char["origin"])
            offset = consumed[key] + matched[key]
            available = occurrences.get(key, ())
            if offset >= len(available):
                break
            sequences.add(available[offset])
            matched[key] += 1
        else:
            if not matched:
                continue
            consumed.update(matched)
            source_id = item["source_item_id"]
            records[source_id] = {
                "source_item_id": source_id, "source_text": item["text"],
                "pdf_sha256": item["pdf_sha256"], "page_number": item["page_number"],
                "requested_type": item["requested_type"], "final_type": None,
                "created_entity_ids": [], "no_visible_ink": True,
                "outcome": "source_unpainted_text_preserved",
                "source_origin": list(item["origin"]), "source_bbox": list(item["bbox"]),
                "source_direction": list(item["line_direction"]), "source_font": span["font"],
                "source_glyph_count": sum(matched.values()), "ignore_text_seqnos": sorted(sequences),
            }
    return records
