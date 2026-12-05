"""A PDF fill closes every subpath; only the stroke follows the close flag.

PDF's f, F, f*, B and B* operators fill each subpath as if it were closed
(ISO 32000-1, 8.5.3.3), while S and the stroke half of B stroke only what is
explicitly closed. Exporters often end a curve-only boundary exactly at its
start without ``h``. Such a fill used to step down to an outline (and was
reported as "not closed"). Geometry here is fictional; the host is the shared
page fixture, so this checks classification, not OCC face building.
"""
from __future__ import annotations

import copy
import json
import math

import pytest

import test_clip_fill_degrade_fc as fixture
import test_source_repeated_endpoint_fill_fc as repeated

core = fixture.core


class V(fixture.Vector):
    """The fixture point, with the arithmetic cubic flattening needs."""

    def __add__(self, other):
        return V(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other):
        return V(self.x - other.x, self.y - other.y, self.z - other.z)

    def __mul__(self, factor):
        return V(self.x * factor, self.y * factor, self.z * factor)

    __rmul__ = __mul__


class CurveEdge(tuple):
    def __new__(cls, poles):
        return tuple.__new__(cls, ("c", list(poles)))

    def isNull(self): return False
    def isValid(self): return True


class Bezier:
    def setPoles(self, poles):
        self.poles = list(poles)

    def toShape(self):
        return CurveEdge(self.poles)


def host(monkeypatch):
    styles = repeated.page_host(monkeypatch)
    monkeypatch.setattr(core, "_to_fc", lambda point, page_h, opts, scale: V(
        float(point[0]), page_h - float(point[1])))
    monkeypatch.setattr(core.Part, "BezierCurve", Bezier, raising=False)
    return styles


def arc_cubics(center, radius, start_deg, sweep_deg, count):
    """Cubic Bezier arc segments; consecutive segments share exact endpoints."""
    cx, cy = center
    step = math.radians(sweep_deg) / count
    k = 4.0 / 3.0 * math.tan(step / 4.0)
    angles = [math.radians(start_deg) + i * step for i in range(count + 1)]
    ends = [(cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in angles]
    if sweep_deg == 360:
        ends[-1] = ends[0]
    items = []
    for i in range(count):
        a0, a1 = angles[i], angles[i + 1]
        p0, p3 = ends[i], ends[i + 1]
        p1 = (p0[0] - k * radius * math.sin(a0), p0[1] + k * radius * math.cos(a0))
        p2 = (p3[0] + k * radius * math.sin(a1), p3[1] - k * radius * math.cos(a1))
        items.append(("c", core.fitz.Point(*p0), core.fitz.Point(*p1),
                      core.fitz.Point(*p2), core.fitz.Point(*p3)))
    return items


def path(items, *, kind="fs", close=False, seq=41):
    return dict(type=kind, fill=None if kind == "s" else (1.0, 1.0, 0.0), fill_opacity=1.0,
                color=None if kind == "f" else (1.0, 0.0, 0.0), width=1.0, stroke_opacity=1.0,
                closePath=close, even_odd=False, seqno=seq, items=items)


def scalloped_boundary():
    # 120 cubics that end exactly where they start, with no closepath. The
    # exact closed-fill proof gives up on this many curves (its separation
    # budget), so the page's ordinary route has to handle the fill.
    return arc_cubics((100.0, 50.0), 30.0, 0.0, 360, 120)


def edge_points(shape):
    """(start, end) of every edge, for lines and cubic Bezier edges alike."""
    return [((points[0].x, points[0].y), (points[-1].x, points[-1].y))
            for _kind, points in shape.edges]


def run(rows, **changes):
    opts = fixture.options(hatch_to_faces=True, make_faces=True, compound_batch_size=0,
                           min_seg_len=0.0, **changes)
    return fixture.import_page(rows, opts)


def test_premise_the_exact_proofs_do_not_certify_the_fictional_boundary():
    row = path(scalloped_boundary())
    assert core._source_closed_fill_boundary(row)[1] is None
    assert core._source_implicit_fill_boundary(row)[1] is None
    assert core._source_fill_without_retraced_bridge(row)[1] is None


@pytest.mark.parametrize("kind", ["f", "fs"])
def test_filled_curve_boundary_ending_at_its_start_without_closepath_is_painted(monkeypatch, kind):
    styles = host(monkeypatch)
    row = path(scalloped_boundary(), kind=kind)
    before = copy.deepcopy(row)
    document, opts, _ = run([row])
    assert row == before
    faces = document.named("Face")
    assert len(faces) == 1, [obj.Name for obj in document.Objects]
    assert not document.named("Wire")
    assert opts._report_extra.get("geometry_items_degraded") is None
    edges = edge_points(faces[0].Shape)
    # No closing edge was invented: the boundary already ends at its start.
    assert edges[0][0] == edges[-1][1]
    assert all(a != b for a, b in edges)
    style = next(style for obj, style in styles if obj is faces[0])
    assert style[1] == (1.0, 1.0, 0.0)
    assert style[0] == ((1.0, 0.0, 0.0) if kind == "fs" else None)


def test_filled_boundary_keeps_the_same_stroke_edges_as_its_explicitly_closed_twin(monkeypatch):
    host(monkeypatch)
    open_doc, _, _ = run([path(scalloped_boundary(), close=False)])
    closed_doc, _, _ = run([path(scalloped_boundary(), close=True)])
    assert edge_points(open_doc.named("Face")[0].Shape) == edge_points(closed_doc.named("Face")[0].Shape)


def test_filled_open_path_not_returning_to_its_start_closes_the_fill_but_not_the_stroke(monkeypatch):
    # A 270 degree arc: PDF fills it with the straight closing chord, but its
    # stroke stays open. The source-proof route builds the fill alone and
    # keeps the original open stroke as a separate wire.
    styles = host(monkeypatch)
    items = arc_cubics((100.0, 50.0), 30.0, 0.0, 270, 3)
    document, opts, _ = run([path(items)])
    assert opts._report_extra.get("geometry_items_degraded") is None
    face, = document.named("Face")
    wire, = document.named("Wire")
    proof = json.loads(face.PDFSourceFillBoundaryJSON)
    assert proof["policy"] == "close_connected_pdf_fill"
    start = (items[0][1].x, 100.0 - items[0][1].y)
    end = (items[-1][4].x, 100.0 - items[-1][4].y)
    assert (end, start) in edge_points(face.Shape)
    assert (end, start) not in edge_points(wire.Shape)
    assert json.loads(wire.PDFSourceFillBoundaryJSON)["policy"] == "retain_open_pdf_stroke"
    assert next(style for obj, style in styles if obj is face)[0] is None
    assert next(style for obj, style in styles if obj is wire)[0] == (1.0, 0.0, 0.0)


def test_unproved_open_fill_still_gains_no_closing_stroke_edge(monkeypatch):
    # The same open arc, but passing through one of its own corners again, so
    # no source proof applies. Closing it here would draw the chord as part
    # of the stroke, so it stays an outline and is reported (unchanged).
    host(monkeypatch)
    items = arc_cubics((100.0, 50.0), 30.0, 0.0, 270, 3)
    corner = items[1][1]
    items = items + [("l", items[-1][4], corner), ("l", corner, core.fitz.Point(60.0, 90.0))]
    document, opts, _ = run([path(items)])
    assert not document.named("Face")
    wire, = document.named("Wire")
    edges = edge_points(wire.Shape)
    start = (items[0][1].x, 100.0 - items[0][1].y)
    assert edges[-1][1] != start and all(b != start for _a, b in edges)
    degraded = opts._report_extra["geometry_items_degraded"]
    assert degraded["total"] == 1 and "not closed" in degraded["items"][0]["reason"]


@pytest.mark.parametrize("returns", [True, False])
def test_stroke_only_open_path_is_unchanged(monkeypatch, returns):
    # make_faces turns explicitly closed wires into faces; an open stroke that
    # happens to end at its start is still an open stroke, never a face.
    host(monkeypatch)
    items = scalloped_boundary() if returns else arc_cubics((100.0, 50.0), 30.0, 0.0, 270, 3)
    row = path(items, kind="s")
    document, opts, _ = run([row])
    assert not document.named("Face")
    wire, = document.named("Wire")
    edges = edge_points(wire.Shape)
    assert len(edges) == sum(1 for a, b in edges if a != b)
    if not returns:
        start = (items[0][1].x, 100.0 - items[0][1].y)
        assert all(b != start for _a, b in edges)
    assert opts._report_extra.get("geometry_items_degraded") is None


def test_return_to_start_needs_a_painted_fill_and_endpoint_coincidence():
    a, b = V(0.0, 0.0), V(0.0, 1e-7)
    assert core._fill_subpath_returns_to_start((1, 1, 0), ["edge"], a, V(0.0, 0.0))
    assert core._fill_subpath_returns_to_start((1, 1, 0), ["edge"], a, V(0.0, 5e-7))
    assert not core._fill_subpath_returns_to_start((1, 1, 0), ["edge"], a, V(0.0, 1e-5))
    assert not core._fill_subpath_returns_to_start(None, ["edge"], a, b)
    assert not core._fill_subpath_returns_to_start((1, 1, 0), [], a, b)
    assert not core._fill_subpath_returns_to_start((1, 1, 0), ["edge"], None, b)
    assert not core._fill_subpath_returns_to_start((1, 1, 0), ["edge"], a, None)
