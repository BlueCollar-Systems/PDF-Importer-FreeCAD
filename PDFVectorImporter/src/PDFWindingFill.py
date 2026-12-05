"""Paint one closed, self-crossing PDF fill boundary by its own fill rule.

OCC builds no valid face from a boundary that crosses, touches or retraces
itself: a bow tie, or the hooked scallops of a revision cloud whose short
return strokes run back over the stroke before them. PDF still paints such a
fill. The nonzero rule paints every region the boundary winds around; the
even-odd rule paints every region it winds around an odd number of times.

The boundary's own native edges (unchanged, never refitted) split a plane a
little larger than the boundary into cells. A cell's winding number is
counted at a point inside it. The plane's outer cell must count zero and
every cell must be valid, or nothing is returned and the caller keeps its
ordinary step-down. The painted cells become one native region: their
outline made into faces when that is valid and covers exactly their area,
otherwise the cells themselves. The stroke is not touched here: the caller
keeps the original edges as the stroke.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple


class WindingFillError(ValueError):
    """The fill could not be proved and built as winding-rule cells."""


class WindingFillBudgetExceeded(WindingFillError):
    """The boundary is too complex, or took too long, to paint here."""


BUDGET_REASON = "winding fill budget exceeded"

# Room for the hooked revision-cloud boundaries this exists for (the largest
# seen had 274 edges and about 100 cells). Anything larger, or anything that
# outruns the caller's time budget, steps down as before instead of
# stalling the page.
MAX_BOUNDARY_EDGES = 1000
MAX_CELLS = 2000

# The clock the time budget reads (a test can replace it).
_clock = time.monotonic
# Two boundary ends farther apart than OCC's confusion distance are not joined
# by OCC; the fill's implicit closing segment is then added for the split.
CLOSURE_GAP = 1e-7


def _xy(point) -> Tuple[float, float]:
    return float(point.x), float(point.y)


def boundary_polyline(edges: Sequence, deflection: float) -> List[Tuple[float, float]]:
    """The boundary as one ordered point chain, edge by edge.

    Each edge is sampled within ``deflection`` of its native curve and oriented
    to continue from the previous edge's end (the first edge toward the
    second), so a reversed native edge cannot flip the winding count.
    """
    samples = []
    for edge in edges:
        points = [_xy(p) for p in edge.discretize(Deflection=deflection)]
        if len(points) < 2:
            raise WindingFillError("Fill boundary edge could not be sampled")
        samples.append(points)
    if len(samples) > 1:
        first, ends = samples[0], (samples[1][0], samples[1][-1])
        if min(math.dist(first[0], e) for e in ends) < min(math.dist(first[-1], e) for e in ends):
            samples[0] = first[::-1]
    chain: List[Tuple[float, float]] = list(samples[0])
    for points in samples[1:]:
        end = chain[-1]
        if math.dist(points[-1], end) < math.dist(points[0], end):
            points = points[::-1]
        chain.extend(points[1:])
    if len(chain) < 4:
        raise WindingFillError("Fill boundary is too short to enclose an area")
    return chain


class _WindingCounter:
    """Exact crossing-number winding count against a sampled closed chain.

    Segments are bucketed into horizontal bands so each query reads only the
    segments whose height range can cross its horizontal ray.
    """

    def __init__(self, chain: Sequence[Tuple[float, float]]):
        if math.dist(chain[0], chain[-1]) > 0:
            chain = list(chain) + [chain[0]]
        self.segments = [(chain[i - 1], chain[i]) for i in range(1, len(chain))
                         if chain[i - 1][1] != chain[i][1]]
        ys = [p[1] for p in chain]
        self.y0, y1 = min(ys), max(ys)
        self.bands = max(1, min(4096, len(self.segments) // 8))
        self.height = (y1 - self.y0) / self.bands or 1.0
        self.buckets: List[List[Tuple]] = [[] for _ in range(self.bands)]
        for segment in self.segments:
            lo, hi = sorted((segment[0][1], segment[1][1]))
            for band in range(self._band(lo), self._band(hi) + 1):
                self.buckets[band].append(segment)

    def _band(self, y: float) -> int:
        return min(self.bands - 1, max(0, int((y - self.y0) / self.height)))

    def __call__(self, x: float, y: float) -> int:
        winding = 0
        for (ax, ay), (bx, by) in self.buckets[self._band(y)]:
            cross = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
            if ay <= y < by and cross > 0:
                winding += 1
            elif by <= y < ay and cross < 0:
                winding -= 1
        return winding


def _mesh_candidates(cell, tolerance: float, limit: int = 8) -> List[Tuple[float, float]]:
    """Centroids of the cell's largest mesh triangles, largest first."""
    try:
        vertices, triangles = cell.tessellate(tolerance)
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return []
    scored = []
    for i, j, k in triangles:
        a, b, c = vertices[i], vertices[j], vertices[k]
        area = abs((b.x - a.x) * (c.y - a.y) - (c.x - a.x) * (b.y - a.y)) / 2.0
        if area > 0:
            scored.append((area, ((a.x + b.x + c.x) / 3.0, (a.y + b.y + c.y) / 3.0)))
    scored.sort(key=lambda row: row[0], reverse=True)
    return [point for _area, point in scored[:limit]]


def _scanline_candidates(cell, deflection: float, limit: int = 8) -> List[Tuple[float, float]]:
    """Midpoints of the widest spans of a few horizontal lines across the cell.

    For a cell the mesher leaves without a usable triangle: its own wires,
    sampled within ``deflection``, are crossed by lines at fixed heights.
    """
    try:
        loops = []
        for wire in cell.Wires:
            points = [_xy(p) for p in wire.discretize(Deflection=deflection)]
            if len(points) >= 3:
                loops.append(points)
        box = cell.BoundBox
        y0, height = float(box.YMin), float(box.YMax) - float(box.YMin)
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return []
    spans = []
    # Middle lines first, so equal widths prefer the middle of the cell.
    for step in sorted(range(1, 16), key=lambda k: abs(k - 8)):
        y = y0 + height * step / 16.0
        xs = []
        for loop in loops:
            for index in range(len(loop)):
                (ax, ay), (bx, by) = loop[index - 1], loop[index]
                if (ay <= y < by) or (by <= y < ay):
                    xs.append(ax + (y - ay) * (bx - ax) / (by - ay))
        xs.sort()
        for index in range(0, len(xs) - 1, 2):
            if xs[index + 1] > xs[index]:
                spans.append((xs[index + 1] - xs[index], ((xs[index] + xs[index + 1]) / 2.0, y)))
    spans.sort(key=lambda row: row[0], reverse=True)
    return [point for _width, point in spans[:limit]]


def _sample_point(cell, deflection: float, mesh_tolerance: float,
                  clearance: Callable[[object, Tuple[float, float]], float]):
    """A point inside the cell, farther from its edges than the counting chain strays.

    The winding count reads a sampled copy of the boundary that stays within
    ``deflection`` of the native curves. A point inside the cell and more
    than twice that from every edge of its cell (and so from the whole
    boundary, which never runs through a cell) counts exactly as against the
    native boundary.

    Spans across the cell's own sampled wires come first: a span midpoint is
    inside those wires, and with that clearance inside the native cell too.
    Only if no span is clear enough is the cell meshed, coarsely (fine meshes
    of large curved cells were measured at seconds each); a mesh centroid
    must then also clear the mesh's own tolerance twice. Returns None when
    no candidate is clear: the cell is a sliver.
    """
    for point in _scanline_candidates(cell, deflection):
        if clearance(cell, point) > 2.0 * deflection:
            return point
    needed = 2.0 * max(deflection, mesh_tolerance)
    for point in _mesh_candidates(cell, mesh_tolerance):
        if clearance(cell, point) > needed:
            return point
    return None


def _outline_faces(painted: Sequence, part):
    """Faces bounded by the painted cells' outline: the edges only one painted cell has.

    Edges two painted cells share are inside the paint and dropped, so the
    result is the painted region without its internal cell seams.
    """
    buckets: Dict[int, List[list]] = {}
    for cell in painted:
        for edge in cell.Edges:
            bucket = buckets.setdefault(edge.hashCode(), [])
            for entry in bucket:
                if entry[0].isSame(edge):
                    entry[1] += 1
                    break
            else:
                bucket.append([edge, 1])
    outline = [edge for bucket in buckets.values() for edge, uses in bucket if uses == 1]
    wires = [part.Wire(group) for group in part.sortEdges(outline)]
    return part.makeFace(wires, "Part::FaceMakerBullseye")


def _deliver_painted_cells(painted: Sequence, part,
                           within_budget: Callable[[str], None] = lambda _stage: None
                           ) -> Tuple[object, str, float]:
    """``(region, delivery, area)`` for the painted cells.

    The cells' outline made into faces is preferred: one region without
    internal seams. It must be valid and cover exactly the painted cells'
    area. Otherwise the painted cells themselves are delivered as one
    compound: each is valid native geometry, so the paint is exact either way.
    """
    try:
        cell_area = sum(float(cell.Area) for cell in painted)
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        raise WindingFillError("Painted fill cells have no readable area: %s" % exc) from exc
    try:
        region = _outline_faces(painted, part)
        area = float(region.Area)
        if (region.isNull() is False and region.isValid() is True and region.Faces
                and math.isclose(area, cell_area, rel_tol=1e-6, abs_tol=1e-9)):
            return region, "outline_faces", area
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError):
        pass
    within_budget("combining the painted cells")
    try:
        region = part.makeCompound(list(painted))
        valid = region.isNull() is False and region.isValid() is True and bool(region.Faces)
        area = float(region.Area)
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        raise WindingFillError("Painted fill cells could not be combined: %s" % exc) from exc
    if not valid:
        raise WindingFillError("Painted fill cells are not valid native geometry together")
    if not math.isclose(area, cell_area, rel_tol=1e-6, abs_tol=1e-9):
        raise WindingFillError("Painted fill area %.9g differs from its cells %.9g" % (area, cell_area))
    return region, "painted_cells", area


def painted_region(edges: Sequence, even_odd: bool, part, vector,
                   cancel: Callable[[], None] = lambda: None,
                   budget_s: Optional[float] = None) -> Tuple[object, Dict]:
    """Return ``(region, receipt)`` for a closed boundary that OCC cannot face.

    ``edges`` are the boundary's native edges in path order. ``part`` and
    ``vector`` are FreeCAD's Part module and Vector type. ``budget_s`` is
    the wall-clock time this boundary may take. It is checked between steps
    (a single OCC call is not interrupted), and running past it raises
    WindingFillBudgetExceeded, as does a boundary over the edge or cell limit.
    """
    if type(even_odd) is not bool:
        raise WindingFillError("Fill rule is not a typed source value")
    edges = list(edges)
    if not edges:
        raise WindingFillError("Fill boundary has no edges")
    if len(edges) > MAX_BOUNDARY_EDGES:
        raise WindingFillBudgetExceeded("%s: %d boundary edges (limit %d)" % (
            BUDGET_REASON, len(edges), MAX_BOUNDARY_EDGES))
    if budget_s is not None and not budget_s > 0:
        raise WindingFillBudgetExceeded("%s: no time left for it (budget %.3g s)" % (BUDGET_REASON, budget_s))
    started = _clock()

    def within_budget(stage: str) -> None:
        if budget_s is not None and _clock() - started > budget_s:
            raise WindingFillBudgetExceeded("%s: over %.3g s before %s" % (BUDGET_REASON, budget_s, stage))

    within_budget("measuring the boundary")
    # cancel() is only ever called outside the host-error handlers below: a
    # cancellation must reach the caller, not become a refused fill.
    cancel()
    try:
        box = part.makeCompound(edges).BoundBox
        x0, y0, z0, width, height = (float(box.XMin), float(box.YMin), float(box.ZMin),
                                     float(box.XLength), float(box.YLength))
        planar = width > 0 and height > 0 and float(box.ZLength) <= 1e-9
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        raise WindingFillError("Fill boundary has no readable extent: %s" % exc) from exc
    if not planar:
        raise WindingFillError("Fill boundary is not a planar area in the drawing plane")
    size = max(width, height)
    margin = 0.05 * size + 1.0
    # A cell reaching the outer half of this margin lies outside the boundary.
    outside = (x0 - margin / 2, y0 - margin / 2, x0 + width + margin / 2, y0 + height + margin / 2)

    deflection = max(1e-5, size * 1e-6)
    try:
        chain = boundary_polyline(edges, deflection)
        count = _WindingCounter(chain)
    except (RuntimeError, ValueError, TypeError, AttributeError, IndexError) as exc:
        if isinstance(exc, WindingFillError):
            raise
        raise WindingFillError("Fill boundary could not be sampled: %s" % exc) from exc
    within_budget("splitting the plane")
    # The fill closes the boundary implicitly; the counter already does. An
    # explicitly closed boundary whose end stops short of its start also
    # needs that closing segment to split the plane, or the area behind the
    # gap would leak into the outside cell. It is used for the split only:
    # the caller's stroke keeps the original edges.
    closing = math.dist(chain[0], chain[-1]) > CLOSURE_GAP
    try:
        split_edges = list(edges)
        if closing:
            split_edges.append(part.LineSegment(vector(chain[-1][0], chain[-1][1], z0),
                                                vector(chain[0][0], chain[0][1], z0)).toShape())
        plane = part.makePlane(width + 2 * margin, height + 2 * margin,
                               vector(x0 - margin, y0 - margin, z0))
        pieces, _history = plane.generalFuse(split_edges)
        cells = list(pieces.Faces)
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        raise WindingFillError("Fill boundary could not split its plane: %s" % exc) from exc
    if len(cells) > MAX_CELLS:
        raise WindingFillBudgetExceeded("%s: %d cells (limit %d)" % (BUDGET_REASON, len(cells), MAX_CELLS))
    if len(cells) < 2:
        raise WindingFillError("Fill boundary split its plane into %d cells" % len(cells))
    within_budget("sampling its cells")

    mesh_tolerance = max(1e-4, size * 1e-3)
    # A sliver cell with no point clear of its edges (where a return stroke
    # runs back over the stroke before it) carries no visible paint either
    # way. It is counted, its area reported, and it is left unpainted. A
    # larger cell that cannot be sampled refuses the whole fill.
    sliver_area = 1e-6 * size * size

    def clearance(cell, point):
        vertex = part.Vertex(vector(point[0], point[1], z0))
        return float(vertex.distToShape(part.makeCompound(cell.Edges))[0])

    histogram: Dict[str, int] = {}
    painted = []
    outer_windings = []
    unsampled_slivers = 0
    unsampled_sliver_area = 0.0
    for index, cell in enumerate(cells):
        if index % 64 == 0:
            cancel()
        within_budget("sampling cell %d of %d" % (index + 1, len(cells)))
        try:
            if cell.isValid() is not True:
                raise WindingFillError("Fill cell %d is not valid native geometry" % index)
            cell_box = cell.BoundBox
            reaches_outside = (cell_box.XMin <= outside[0] or cell_box.YMin <= outside[1]
                               or cell_box.XMax >= outside[2] or cell_box.YMax >= outside[3])
            point = _sample_point(cell, deflection, mesh_tolerance, clearance)
            cell_area = float(cell.Area)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            if isinstance(exc, WindingFillError):
                raise
            raise WindingFillError("Fill cell %d could not be read: %s" % (index, exc)) from exc
        if point is None:
            if reaches_outside or cell_area > sliver_area:
                raise WindingFillError(
                    "Fill cell %d (area %.3g) has no point clear of its edges to sample" % (index, cell_area))
            unsampled_slivers += 1
            unsampled_sliver_area += cell_area
            continue
        winding = count(*point)
        histogram[str(winding)] = histogram.get(str(winding), 0) + 1
        if reaches_outside:
            outer_windings.append(winding)
        if (winding % 2) if even_odd else winding:
            painted.append(cell)
    if outer_windings != [0]:
        raise WindingFillError("The area outside the fill boundary did not count zero")
    if not painted:
        raise WindingFillError("No cell of the fill boundary is painted by its fill rule")
    cancel()
    within_budget("building the painted region")
    region, delivery, area = _deliver_painted_cells(painted, part, within_budget)
    receipt = {
        "schema": "bcs.freecad.winding-rule-fill/1",
        "policy": "paint_self_crossing_boundary_by_fill_rule",
        "fill_rule": "even_odd" if even_odd else "nonzero",
        "boundary_edge_count": len(edges),
        "arrangement_cell_count": len(cells),
        "painted_cell_count": len(painted),
        "cell_winding_histogram": dict(sorted(histogram.items(), key=lambda kv: int(kv[0]))),
        "unsampled_sliver_cells": unsampled_slivers,
        "unsampled_sliver_area": unsampled_sliver_area,
        "implicit_closing_segment": closing,
        "boundary_sample_deflection": deflection,
        "native_area": area,
        "delivery": delivery,
        "region_face_count": len(region.Faces),
        "boundary_representation": "importer_native_edges_unchanged",
        "stroke_policy": "original_edges_as_separate_stroke",
    }
    return region, receipt


def try_painted_region(edges, even_odd, part, vector,
                       cancel: Callable[[], None] = lambda: None,
                       budget_s: Optional[float] = None) -> Tuple[Optional[object], Optional[Dict], str]:
    """Like painted_region, but answers ``(None, None, reason)`` instead of raising."""
    try:
        region, receipt = painted_region(edges, even_odd, part, vector, cancel, budget_s)
    except WindingFillError as exc:
        return None, None, str(exc)
    return region, receipt, ""
