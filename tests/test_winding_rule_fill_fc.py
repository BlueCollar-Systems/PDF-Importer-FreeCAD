"""Self-crossing PDF fills painted by their fill rule (fictional geometry, fake host).

The real OCC split/merge is exercised by the opt-in host test in
test_host_one_bad_item_fc.py; here the counting, the cell selection and every
refusal are checked against a small fake plane splitter.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "PDFVectorImporter" / "src"))
import PDFWindingFill as winding  # noqa: E402


class P(SimpleNamespace):
    def __init__(self, x, y, z=0.0):
        super().__init__(x=float(x), y=float(y), z=float(z))


class Edge:
    def __init__(self, a, b, reverse=False):
        self.a, self.b, self.reverse = P(*a), P(*b), reverse

    def discretize(self, Deflection):  # noqa: N803 - FreeCAD keyword
        points = [self.a, P((self.a.x + self.b.x) / 2, (self.a.y + self.b.y) / 2), self.b]
        return points[::-1] if self.reverse else points


def chain_edges(corners, reverse_at=()):
    return [Edge(corners[i], corners[i + 1], reverse=i in reverse_at)
            for i in range(len(corners) - 1)]


BOW_TIE = [(0, 0), (10, 8), (10, 0), (0, 8), (0, 0)]       # crosses at (5, 4)
TWICE = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]


def test_winding_counter_counts_bow_tie_lobes_with_opposite_signs():
    count = winding._WindingCounter(winding.boundary_polyline(chain_edges(BOW_TIE), 0.01))
    left, right, outside = count(1, 4), count(9, 4), count(20, 4)
    assert {left, right} == {1, -1} and outside == 0
    twice = winding._WindingCounter(winding.boundary_polyline(chain_edges(TWICE), 0.01))
    assert abs(twice(2, 2)) == 2 and twice(6, 2) == 0


def test_boundary_chain_follows_path_order_even_when_a_native_edge_runs_backwards():
    forward = winding.boundary_polyline(chain_edges(BOW_TIE), 0.01)
    mixed = winding.boundary_polyline(chain_edges(BOW_TIE, reverse_at={1, 3}), 0.01)
    first_backwards = winding.boundary_polyline(chain_edges(BOW_TIE, reverse_at={0, 2}), 0.01)
    assert forward == mixed == first_backwards


class CellEdge:
    """A fake arrangement edge; two cells hold the same edge object where they meet."""

    def __init__(self, owner, name):
        self.owner, self.name = owner, name

    def hashCode(self):
        return hash(self.name) % 7          # collisions on purpose: isSame decides

    def isSame(self, other):
        return self is other


def box_loop(x0, y0, x1, y1):
    corners = [P(x0, y0), P(x1, y0), P(x1, y1), P(x0, y1), P(x0, y0)]
    return SimpleNamespace(discretize=lambda Deflection: corners)  # noqa: N803


class Cell:
    """A fake arrangement cell: a box (with an optional box hole) and one mesh
    triangle centred on ``sample``. Clearance is measured to the outer box only."""

    def __init__(self, x0, y0, x1, y1, sample=None, valid=True, meshable=True, wires=True, hole=None):
        self.BoundBox = SimpleNamespace(XMin=x0, YMin=y0, XMax=x1, YMax=y1)
        self.Area = (x1 - x0) * (y1 - y0)
        self.sample = sample or ((x0 + x1) / 2, (y0 + y1) / 2)
        self.valid, self.meshable = valid, meshable
        self.Edges = [CellEdge(self, "%s:%d" % (id(self), side)) for side in range(4)]
        loops = [box_loop(x0, y0, x1, y1)] + ([box_loop(*hole)] if hole else [])
        self.Wires = loops if wires else []

    def isValid(self):
        return self.valid

    def tessellate(self, _tolerance):
        if not self.meshable:
            return [], []
        x, y, r = self.sample[0], self.sample[1], 0.1
        return [P(x - r, y - r), P(x + 2 * r, y - r), P(x - r, y + 2 * r)], [(0, 1, 2)]

    def clearance(self, x, y):
        b = self.BoundBox
        return max(0.0, min(x - b.XMin, b.XMax - x, y - b.YMin, b.YMax - y))


class Region:
    def __init__(self, faces, area=None, valid=True):
        self.Faces = list(faces)
        self.Area = sum(c.Area for c in self.Faces) if area is None else area
        self.valid = valid

    def isValid(self):
        return self.valid

    def isNull(self):
        return False


def fake_part(cells, outline="ok", compound_valid=True):
    """A fake Part module. ``outline``: "ok", "refused" or "wrong_area"."""
    seen = SimpleNamespace(split_by=[], outline_edges=None)

    def make_compound(shapes):
        shapes = list(shapes)
        if shapes and isinstance(shapes[0], CellEdge):
            return SimpleNamespace(clearance=shapes[0].owner.clearance)
        if shapes and isinstance(shapes[0], Cell):
            return Region(shapes, valid=compound_valid)
        xs = [p.x for e in shapes for p in (e.a, e.b)]
        ys = [p.y for e in shapes for p in (e.a, e.b)]
        return SimpleNamespace(BoundBox=SimpleNamespace(
            XMin=min(xs), YMin=min(ys), XLength=max(xs) - min(xs), YLength=max(ys) - min(ys),
            ZLength=0.0, ZMin=0.0))

    def general_fuse(edges):
        seen.split_by[:] = list(edges)
        return SimpleNamespace(Faces=list(cells)), []

    def sort_edges(edges):
        seen.outline_edges = list(edges)
        groups = {}
        for edge in edges:
            groups.setdefault(id(edge.owner), []).append(edge)
        return list(groups.values())

    def make_face(wires, maker):
        assert maker == "Part::FaceMakerBullseye"
        if outline == "refused":
            raise RuntimeError("synthetic refusal of the outline faces")
        owners = [wire.owner for wire in wires]
        return Region(owners, area=1.0 if outline == "wrong_area" else None)

    return SimpleNamespace(
        makeCompound=make_compound,
        makePlane=lambda _w, _h, _base: SimpleNamespace(generalFuse=general_fuse),
        LineSegment=lambda a, b: SimpleNamespace(toShape=lambda: ("closing segment", (a.x, a.y), (b.x, b.y))),
        Vertex=lambda point: SimpleNamespace(
            distToShape=lambda edges: (edges.clearance(point.x, point.y), [], [])),
        sortEdges=sort_edges,
        Wire=lambda group: SimpleNamespace(owner=group[0].owner),
        makeFace=make_face,
        seen=seen)


def bow_tie_cells():
    # The outer cell is the split plane (the bow tie's box plus its margin)
    # with the bow tie's box as its hole; each lobe is a box around its lobe.
    # Spans across the middle of each sample the margin and the two lobes.
    return [Cell(-1.5, -1.5, 11.5, 9.5, sample=(-1.0, 4.0), hole=(0.0, 0.0, 10.0, 8.0)),
            Cell(0.0, 0.0, 5.0, 8.0, sample=(1.0, 4.0)),
            Cell(5.0, 0.0, 10.0, 8.0, sample=(9.0, 4.0))]


@pytest.mark.parametrize("even_odd", [False, True])
def test_both_bow_tie_lobes_are_painted_and_the_outside_is_not(even_odd):
    cells = bow_tie_cells()
    region, receipt = winding.painted_region(chain_edges(BOW_TIE), even_odd, fake_part(cells), P)
    assert region.Faces == cells[1:]
    assert receipt["painted_cell_count"] == 2 and receipt["arrangement_cell_count"] == 3
    assert receipt["cell_winding_histogram"] == {"-1": 1, "0": 1, "1": 1}
    assert receipt["fill_rule"] == ("even_odd" if even_odd else "nonzero")
    assert receipt["delivery"] == "outline_faces" and receipt["region_face_count"] == 2


def test_edges_two_painted_cells_share_are_not_part_of_the_outline():
    cells = bow_tie_cells()
    shared = cells[1].Edges[1]
    cells[2].Edges[3] = shared                 # the lobes meet along one edge here
    part = fake_part(cells)
    winding.painted_region(chain_edges(BOW_TIE), False, part, P)
    assert shared not in part.seen.outline_edges and len(part.seen.outline_edges) == 6


@pytest.mark.parametrize("outline", ["refused", "wrong_area"])
def test_without_a_trustworthy_outline_the_painted_cells_themselves_are_delivered(outline):
    cells = bow_tie_cells()
    region, receipt = winding.painted_region(chain_edges(BOW_TIE), False, fake_part(cells, outline), P)
    assert region.Faces == cells[1:] and region.Area == cells[1].Area + cells[2].Area
    assert receipt["delivery"] == "painted_cells" and receipt["native_area"] == region.Area


def test_a_closed_boundary_returning_to_its_start_splits_the_plane_with_its_own_edges_only():
    part, edges = fake_part(bow_tie_cells()), chain_edges(BOW_TIE)
    _, receipt = winding.painted_region(edges, False, part, P)
    assert part.seen.split_by == edges and receipt["implicit_closing_segment"] is False


def test_a_boundary_stopping_short_of_its_start_is_split_with_its_closing_segment():
    # Explicitly closed (h) but its last point is not its first: the fill's
    # closing segment must split the plane too, or the lobe behind the gap
    # would leak into the outside cell.
    part, edges = fake_part(bow_tie_cells()), chain_edges(BOW_TIE[:-1])
    region, receipt = winding.painted_region(edges, False, part, P)
    assert part.seen.split_by[:-1] == edges
    assert part.seen.split_by[-1] == ("closing segment", (0.0, 8.0), (0.0, 0.0))
    assert receipt["implicit_closing_segment"] is True and receipt["painted_cell_count"] == 2


def test_doubly_wound_area_is_painted_by_nonzero_but_not_by_even_odd():
    cells = [Cell(-1.2, -1.2, 5.2, 5.2, sample=(-1.0, 2.0), hole=(0.0, 0.0, 4.0, 4.0)),
             Cell(0.0, 0.0, 4.0, 4.0)]
    region, _ = winding.painted_region(chain_edges(TWICE), False, fake_part(cells), P)
    assert region.Faces == cells[1:]
    with pytest.raises(winding.WindingFillError, match="No cell"):
        winding.painted_region(chain_edges(TWICE), True, fake_part(cells), P)


@pytest.mark.parametrize("case", ["outer_painted", "invalid_cell", "unsampleable_cell",
                                  "invalid_together", "one_cell", "untyped_rule", "no_splitter",
                                  "no_outer_cell"])
def test_every_unproved_arrangement_is_refused_not_guessed(case):
    cells = bow_tie_cells()
    part, rule = fake_part(cells), False
    if case == "outer_painted":
        cells[0] = Cell(-1.5, 3.0, 2.0, 5.0, sample=(1.0, 4.0))   # reaches the margin, samples a lobe
    elif case == "invalid_cell":
        cells[1].valid = False
    elif case == "unsampleable_cell":
        cells[2] = Cell(5.0, 0.0, 10.0, 8.0, meshable=False, wires=False)
    elif case == "invalid_together":
        part = fake_part(cells, outline="refused", compound_valid=False)
    elif case == "one_cell":
        part = fake_part(cells[:1])
    elif case == "untyped_rule":
        rule = 0
    elif case == "no_splitter":
        part = SimpleNamespace(makeCompound=part.makeCompound)
    elif case == "no_outer_cell":
        part = fake_part(cells[1:])
    with pytest.raises(winding.WindingFillError):
        winding.painted_region(chain_edges(BOW_TIE), rule, part, P)
    region, receipt, reason = winding.try_painted_region(chain_edges(BOW_TIE), rule, part, P)
    assert region is None and receipt is None and reason


def test_cells_are_sampled_across_their_own_wires_without_meshing():
    cells = [Cell(c.BoundBox.XMin, c.BoundBox.YMin, c.BoundBox.XMax, c.BoundBox.YMax,
                  meshable=False, hole=h) for c, h in zip(bow_tie_cells(), [(0, 0, 10, 8), None, None],
                                                         strict=True)]
    region, receipt = winding.painted_region(chain_edges(BOW_TIE), False, fake_part(cells), P)
    assert region.Faces == cells[1:] and receipt["unsampled_sliver_cells"] == 0


def test_a_cell_with_no_usable_span_falls_back_to_a_coarse_mesh_sample():
    cells = bow_tie_cells()
    cells[2] = Cell(5.0, 0.0, 10.0, 8.0, sample=(9.0, 4.0), wires=False)
    region, _ = winding.painted_region(chain_edges(BOW_TIE), False, fake_part(cells), P)
    assert region.Faces == cells[1:]


def test_a_mesh_sample_within_twice_the_mesh_tolerance_of_its_edges_is_not_trusted():
    # Bow tie size 10: mesh tolerance 0.01, so a centroid 0.005 from an edge is refused.
    cells = bow_tie_cells()
    cells[2] = Cell(5.0, 0.0, 10.0, 8.0, sample=(9.995, 4.0), wires=False)
    with pytest.raises(winding.WindingFillError, match="no point clear"):
        winding.painted_region(chain_edges(BOW_TIE), False, fake_part(cells), P)


def test_a_sliver_with_no_clear_point_is_left_unpainted_and_counted():
    sliver = Cell(5.0, 4.0, 5.0 + 1e-6, 4.5, sample=(5.0 + 5e-7, 4.2))
    cells = bow_tie_cells() + [sliver]
    region, receipt = winding.painted_region(chain_edges(BOW_TIE), False, fake_part(cells), P)
    assert region.Faces == cells[1:3] and receipt["unsampled_sliver_cells"] == 1
    assert receipt["unsampled_sliver_area"] == pytest.approx(5e-7)


def test_a_thin_cell_too_large_to_be_a_sliver_refuses_the_fill():
    # Never twice the counting deflection (1e-5) clear of its edges, but its
    # area (2e-4) is above a sliver's (1e-6 of the boundary size squared: 1e-4).
    long_thin = Cell(0.0, 4.0, 10.0, 4.0 + 2e-5)
    with pytest.raises(winding.WindingFillError, match="no point clear"):
        winding.painted_region(chain_edges(BOW_TIE), False, fake_part(bow_tie_cells() + [long_thin]), P)


def test_a_boundary_over_the_edge_limit_exceeds_the_budget_before_any_host_call():
    corners = [(float(i), float(i % 2)) for i in range(winding.MAX_BOUNDARY_EDGES + 1)] + [(0.0, 0.0)]
    with pytest.raises(winding.WindingFillBudgetExceeded, match="winding fill budget exceeded: %d boundary edges" % (winding.MAX_BOUNDARY_EDGES + 1)):
        winding.painted_region(chain_edges(corners), False, SimpleNamespace(), P)


def test_an_arrangement_over_the_cell_limit_exceeds_the_budget():
    cells = bow_tie_cells() + [Cell(1.0, 1.0, 2.0, 2.0) for _ in range(winding.MAX_CELLS)]
    region, receipt, reason = winding.try_painted_region(chain_edges(BOW_TIE), False, fake_part(cells), P)
    assert region is None and receipt is None
    assert reason.startswith("winding fill budget exceeded: %d cells" % (winding.MAX_CELLS + 3))


def test_running_past_the_time_budget_stops_between_steps(monkeypatch):
    # One second passes per clock reading: start, measuring, splitting,
    # sampling, then one per cell. A 3.5 s budget runs out at the first cell.
    ticks = iter(range(10 ** 6))
    monkeypatch.setattr(winding, "_clock", lambda: float(next(ticks)))
    with pytest.raises(winding.WindingFillBudgetExceeded, match="over 3.5 s before sampling cell 1 of 3"):
        winding.painted_region(chain_edges(BOW_TIE), False, fake_part(bow_tie_cells()), P, budget_s=3.5)
    ticks = iter(range(10 ** 6))
    region, receipt = winding.painted_region(chain_edges(BOW_TIE), False, fake_part(bow_tie_cells()), P,
                                             budget_s=60.0)
    assert receipt["painted_cell_count"] == 2


@pytest.mark.parametrize("budget_s", [0.0, -1.0])
def test_no_time_left_refuses_before_any_host_call(budget_s):
    with pytest.raises(winding.WindingFillBudgetExceeded, match="no time left"):
        winding.painted_region(chain_edges(BOW_TIE), False, SimpleNamespace(), P, budget_s=budget_s)


def test_cancellation_is_never_swallowed_as_a_refused_fill():
    class Cancelled(RuntimeError):
        pass

    def cancel():
        raise Cancelled("user cancelled")

    with pytest.raises(Cancelled):
        winding.painted_region(chain_edges(BOW_TIE), False, fake_part(bow_tie_cells()), P, cancel)
    with pytest.raises(Cancelled):
        winding.try_painted_region(chain_edges(BOW_TIE), False, fake_part(bow_tie_cells()), P, cancel)
