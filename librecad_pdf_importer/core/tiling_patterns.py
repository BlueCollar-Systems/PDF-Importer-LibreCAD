"""Deliver opaque vector tiling patterns as editable, clipped paint contours."""

import math
from dataclasses import dataclass, field

import pathops
import pymupdf
from ezdxf.path import Path as DxfPath

mupdf = pymupdf.mupdf
MAX_CELLS = 8192
MAX_VERTICES = 500_000


def _matrix(ctm):
    return ctm.a, ctm.b, ctm.c, ctm.d, ctm.e, ctm.f


def _rect(bounds):
    x0, y0, x1, y1 = bounds
    path = pathops.Path()
    path.moveTo(x0, y0)
    path.lineTo(x1, y0)
    path.lineTo(x1, y1)
    path.lineTo(x0, y1)
    path.close()
    return path


def _bounds(rect):
    return rect.x0, rect.y0, rect.x1, rect.y1


class _Walker(mupdf.FzPathWalker2):
    """Keep PDF subpath starts and explicit closes, including coincident ends."""

    def __init__(self):
        super().__init__()
        self.path = pathops.Path()
        self.use_virtual_moveto()
        self.use_virtual_lineto()
        self.use_virtual_curveto()
        self.use_virtual_closepath()

    def moveto(self, ctx, x, y):
        self.path.moveTo(x, y)

    def lineto(self, ctx, x, y):
        self.path.lineTo(x, y)

    def curveto(self, ctx, *points):
        self.path.cubicTo(*points)

    def closepath(self, ctx):
        self.path.close()


def _read_path(source, even_odd=False):
    walker = _Walker()
    mupdf.fz_walk_path(source, walker, walker.m_internal)
    walker.path.fillType = pathops.FillType.EVEN_ODD if even_odd else pathops.FillType.WINDING
    return walker.path


def _intersect(first, second):
    return pathops.op(first, second, pathops.PathOp.INTERSECTION)


@dataclass
class _Tile:
    start: int
    area: tuple
    view: tuple
    step: tuple
    matrix: tuple
    clips: tuple
    paints: list = field(default_factory=list)
    end: int = 0
    error: str = ""


class _Device(mupdf.FzDevice2):
    """Record only pattern paints. Sequence numbers match the page drawing device."""

    def __init__(self):
        super().__init__()
        self.seq = 0
        self.tiles = []
        self.stack = []
        self.clips = []
        self.groups = []
        for name in ("begin_tile", "end_tile", "fill_path", "stroke_path", "clip_path",
                     "pop_clip", "fill_text", "stroke_text", "ignore_text", "fill_image",
                     "fill_image_mask", "fill_shade", "clip_image_mask", "clip_text",
                     "clip_stroke_text", "clip_stroke_path", "begin_mask", "begin_group", "end_group"):
            getattr(self, "use_virtual_" + name)()

    def clip_path(self, ctx, path, even_odd, ctm, scissor):
        self.clips.append((mupdf.FzPath(mupdf.ll_fz_keep_path(path)), even_odd, _matrix(ctm)))

    def unknown_clip(self, *args):
        self.clips.append(None)

    clip_image_mask = clip_text = clip_stroke_text = clip_stroke_path = begin_mask = unknown_clip

    def pop_clip(self, *args):
        self.clips.pop()

    def begin_group(self, ctx, area, colorspace, isolated, knockout, blend, alpha):
        self.groups.append(bool(knockout or blend or alpha != 1))

    def end_group(self, *args):
        self.groups.pop()

    def begin_tile(self, ctx, area, view, xstep, ystep, ctm, tile_id, doc_id):
        tile = _Tile(self.seq, _bounds(area), _bounds(view), (abs(xstep), abs(ystep)),
                     _matrix(ctm), tuple(self.clips))
        if self.stack:
            self.stack[0].error = "nested tiling pattern"
        else:
            self.tiles.append(tile)
        if any(self.groups):
            tile.error = "pattern in a transparency group"
        self.stack.append(tile)
        return 0  # Request cell content on every placement, even for reused resources.

    def end_tile(self, *args):
        self.stack.pop().end = self.seq

    def other_paint(self, *args):
        if self.stack:
            self.stack[-1].error = "non-vector pattern paint"
        self.seq += 1

    fill_text = stroke_text = ignore_text = fill_image = fill_image_mask = fill_shade = other_paint

    def paint(self, path, even_odd, stroke, ctm, colorspace, color, alpha):
        seq = self.seq
        self.seq += 1
        if not self.stack:
            return
        tile = self.stack[-1]
        if tile.error:
            return
        try:
            if alpha != 1 or any(self.groups):
                raise ValueError("translucent pattern paint")
            shape = _read_path(mupdf.FzPath(mupdf.ll_fz_keep_path(path)), even_odd)
            if stroke is not None:
                if stroke.linewidth <= 0 or stroke.start_cap != stroke.end_cap:
                    raise ValueError("unsupported pattern pen")
                dash = [mupdf.floats_getitem(stroke.dash_list, i) for i in range(stroke.dash_len)]
                shape.stroke(stroke.linewidth, pathops.LineCap(stroke.start_cap),
                             pathops.LineJoin(stroke.linejoin), stroke.miterlimit,
                             dash or None, stroke.dash_phase)
            shape = shape.transform(*_matrix(ctm))
            shape = _clip(shape, self.clips[len(tile.clips):])
            rgb = tuple(pymupdf.jm_lineart_color(colorspace, color))
            if len(rgb) != 3:
                raise ValueError("pattern paint has no RGB color")
            # Merge consecutive opaque paints of identical ink before tiling.
            if tile.paints and tile.paints[-1][1] == rgb:
                previous_seq, _, previous = tile.paints.pop()
                shape = pathops.op(previous, shape, pathops.PathOp.UNION)
                seq = previous_seq
            tile.paints.append((seq, rgb, shape))
        except (ValueError, TypeError, RuntimeError, pathops.PathOpsError) as error:
            tile.error = str(error)

    def fill_path(self, ctx, path, even_odd, ctm, colorspace, color, alpha, params):
        self.paint(path, even_odd, None, ctm, colorspace, color, alpha)

    def stroke_path(self, ctx, path, stroke, ctm, colorspace, color, alpha, params):
        self.paint(path, False, stroke, ctm, colorspace, color, alpha)


def _clip(shape, clips):
    for clip in clips:
        if clip is None:
            raise ValueError("pattern uses a mask or non-path clip")
        source, even_odd, matrix = clip
        shape = _intersect(shape, _read_path(source, even_odd).transform(*matrix))
    return shape


def _rings(shape):
    shape.convertConicsToQuads(.02)
    for contour in shape.contours:
        for verb, points in contour:
            if verb == pathops.PathVerb.MOVE:
                path = DxfPath(start=points[0])
            elif verb == pathops.PathVerb.LINE:
                path.line_to(points[0])
            elif verb == pathops.PathVerb.QUAD:
                path.curve3_to(points[1], points[0])
            elif verb == pathops.PathVerb.CUBIC:
                path.curve4_to(points[2], points[0], points[1])
            elif verb == pathops.PathVerb.CLOSE:
                path.close()
        vertices = [pymupdf.Point(p.x, p.y) for p in path.flattening(.025, segments=1)]
        if len(vertices) >= 4:
            yield vertices, contour.clockwise


def _indices(low, high, start, end, step):
    if not math.isfinite(step) or step <= 0:
        raise ValueError("invalid pattern step")
    return range(math.floor((low-end)/step)+1, math.ceil((high-start)/step))


def _expand(tile, page_bounds, budget, layer):
    if tile.error:
        raise ValueError(tile.error)
    if not tile.paints:
        return [], 0
    a, b, c, d, _, _ = tile.matrix
    x0, y0, x1, y1 = tile.area
    left, bottom, right, top = tile.view
    sx, sy = tile.step
    if right - left > sx or top - bottom > sy:
        raise ValueError("overlapping pattern cells")
    xs = _indices(x0, x1, left, right, sx)
    ys = _indices(y0, y1, bottom, top, sy)
    if len(xs)*len(ys)*len(tile.paints) > MAX_CELLS:
        raise ValueError("pattern repetition budget exceeded")
    boundary = _intersect(_rect(page_bounds), _rect(tile.area).transform(*tile.matrix))
    boundary = _clip(boundary, tile.clips)
    cell = _rect(tile.view).transform(*tile.matrix)
    paints = [(seq, rgb, _intersect(shape, cell)) for seq, rgb, shape in tile.paints]
    rows = []
    vertices = 0
    for j in ys:
        for i in xs:
            dx, dy = a*i*sx+c*j*sy, b*i*sx+d*j*sy
            for seq, rgb, shape in paints:
                visible = _intersect(shape.transform(1, 0, 0, 1, dx, dy), boundary)
                rings = list(_rings(visible))
                holes = any(clockwise for _, clockwise in rings)
                for points, _ in rings:
                    vertices += len(points)
                    if vertices > budget:
                        raise ValueError("pattern vertex budget exceeded")
                    row = dict(type="f", seqno=seq, fill=rgb, fill_opacity=1.0,
                               color=None, width=None, layer=layer, closePath=True,
                               rect=pymupdf.Rect(min(p.x for p in points), min(p.y for p in points),
                                                 max(p.x for p in points), max(p.y for p in points)),
                               items=[("l", p, q) for p, q in zip(points, points[1:], strict=False)],
                               bcs_preserve_source_edges=True)
                    if holes:
                        row.update(bcs_compound_clip_fill=True, even_odd=True,
                                   bcs_clip_fill_group_id=f"tile:{seq}:{i}:{j}")
                    rows.append(row)
    return rows, vertices


def _has_pattern(page):
    # Page resources can be inherited. A form can carry its own patterns.
    doc = page.parent
    owners = [xref for xref, *_ in page.get_xobjects()]
    node = page.xref
    seen = set()
    while node and node not in seen:
        seen.add(node)
        owners.append(node)
        kind, parent = doc.xref_get_key(node, "Parent")
        node = int(parent.split()[0]) if kind == "xref" else 0
    return any(doc.xref_get_key(xref, "Resources/Pattern")[0] != "null" for xref in owners)


def pattern_paints(page, rows):
    """Return cell sequence ranges to replace, visible paint rows, and individual losses."""
    if not isinstance(page, pymupdf.Page) or not _has_pattern(page):
        return [], [], []
    device = _Device()
    mupdf.fz_run_page(page.this, device, mupdf.FzMatrix(*page.derotation_matrix), mupdf.FzCookie())
    mupdf.fz_close_device(device)
    source_layers = {row.get("seqno"): row.get("layer") for row in rows}
    ranges, expanded, issues = [], [], []
    budget = MAX_VERTICES
    bounds = tuple(page.rect * page.derotation_matrix)
    for tile in device.tiles:
        ranges.append(range(tile.start, tile.end))
        try:
            paints, used = _expand(tile, bounds, budget, source_layers.get(tile.start))
            expanded.extend(paints)
            budget -= used
        except (ValueError, OverflowError, RuntimeError, pathops.PathOpsError) as error:
            issues.append(dict(seqno=tile.start, reason="tiling-pattern", action="dropped-unsupported",
                               exact=False, severity="warning", dropped=True,
                               detail=f"Tiling pattern left out: {error}", paint_rect=[], fill=None,
                               fill_opacity=None))
    return ranges, expanded, issues
