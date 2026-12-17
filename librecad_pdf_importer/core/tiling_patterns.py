"""Deliver opaque vector tiling patterns as editable, clipped paint contours."""

import math
from collections import defaultdict
from dataclasses import dataclass, field

import pathops
import pymupdf
from ezdxf.path import Path as DxfPath

mupdf = pymupdf.mupdf
MAX_CELLS = 8192
MAX_VERTICES = 500_000
MAX_COVER_CHECKS = 250_000
MAX_COVER_PATH_BYTES = 4096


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
    can_trim: bool = False
    paints: list = field(default_factory=list)
    end: int = 0
    error: str = ""


class _Covers:
    """Index actual page-space fills. Never use their bounds as cutting paths."""

    def __init__(self, bounds):
        self.size = max(bounds[2]-bounds[0], bounds[3]-bounds[1], 1) / 32
        self.grid = defaultdict(list)
        self.remaining = MAX_COVER_CHECKS

    def buckets(self, bounds):
        x0, y0, x1, y1 = (min(31, max(0, math.floor(v/self.size))) for v in bounds)
        for x in range(x0, x1+1):
            for y in range(y0, y1+1):
                yield x, y

    def record(self, seq, row, path, even_odd, ctm, clips):
        # Only accept independently identified fills with ordinary path clips.
        # Bound repeated walks of a shared clip as well as each fill itself.
        if (row.get("type") not in ("f", "fs") or row.get("layer") != ""
                or row.get("fill_opacity") != 1 or len(clips) > 8 or None in clips):
            return
        source = mupdf.FzPath(mupdf.ll_fz_keep_path(path))
        size = mupdf.fz_packed_path_size(source)
        size += sum(mupdf.fz_packed_path_size(clip[0]) for clip in clips)
        if size > MAX_COVER_PATH_BYTES:
            return
        shape = _read_path(source, even_odd).transform(*_matrix(ctm))
        shape = _clip(shape, clips)
        bounds = shape.bounds
        if not len(shape) or not all(map(math.isfinite, bounds)):
            return
        entry = (seq, bounds, shape)
        for key in self.buckets(bounds):
            if not self.remaining:
                break
            self.grid[key].append(entry)
            self.remaining -= 1

    def trim(self, visible, end):
        # Bound even the degenerate case of many coincident fills. If the
        # budget runs out, retain the remaining source ink and paint order.
        if not self.grid or not self.remaining or not len(visible):
            return visible
        x0, y0, x1, y1 = visible.bounds
        seen = set()
        for key in self.buckets((x0, y0, x1, y1)):
            for seq, (left, top, right, bottom), shape in reversed(self.grid.get(key, ())):
                if seq < end:
                    break  # All remaining paints in this bucket precede the tile.
                if not self.remaining:
                    return visible
                self.remaining -= 1
                if seq in seen or left >= x1 or right <= x0 or top >= y1 or bottom <= y0:
                    continue
                seen.add(seq)
                visible = pathops.op(visible, shape, pathops.PathOp.DIFFERENCE)
                if not len(visible):
                    return visible
        return visible


class _Device(mupdf.FzDevice2):
    """Record patterns and possible later covers on the same paint clock."""

    def __init__(self, covers, rows):
        super().__init__()
        self.covers = covers
        self.rows = rows
        self.layers = 0
        self.seq = 0
        self.tiles = []
        self.stack = []
        self.clips = []
        self.groups = []
        for name in ("begin_layer", "end_layer", "begin_tile", "end_tile",
                     "fill_path", "stroke_path", "clip_path",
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

    def begin_layer(self, *args):
        self.layers += 1

    def end_layer(self, *args):
        self.layers -= 1

    def begin_group(self, ctx, area, colorspace, isolated, knockout, blend, alpha):
        self.groups.append(bool(knockout or blend or alpha != 1))

    def end_group(self, *args):
        self.groups.pop()

    def begin_tile(self, ctx, area, view, xstep, ystep, ctm, tile_id, doc_id):
        tile = _Tile(self.seq, _bounds(area), _bounds(view), (abs(xstep), abs(ystep)),
                     _matrix(ctm), tuple(self.clips))
        tile.can_trim = not self.layers and not self.groups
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
                # PDF repeats an odd dash array to alternate ink and gaps.
                if len(dash) % 2:
                    dash *= 2
                shape.stroke(stroke.linewidth, pathops.LineCap(stroke.start_cap),
                             pathops.LineJoin(stroke.linejoin), stroke.miterlimit,
                             dash or None, stroke.dash_phase)
            shape = shape.transform(*_matrix(ctm))
            if stroke is not None:
                # Round joins and caps generate conics. Convert in page points
                # before the first boolean operation, including cell clips.
                shape.convertConicsToQuads(.02)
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
        if (self.covers and self.covers.remaining and self.tiles and not self.stack
                and not self.groups and not self.layers and alpha == 1 and params.op == 0):
            try:
                # CalRGB and ICC RGB can cover ink just like DeviceRGB. Keep
                # spot colors and other unverified spaces in paint order.
                is_rgb = getattr(mupdf, "ll_fz_colorspace_is_rgb", None)
                if (mupdf.ll_fz_colorspace_is_device(colorspace)
                        or (is_rgb is not None and is_rgb(colorspace))):
                    self.covers.record(self.seq, self.rows.get(self.seq, {}), path,
                                       even_odd, ctm, self.clips)
            except (ValueError, TypeError, OverflowError, RuntimeError, pathops.PathOpsError):
                pass  # Unproven cover. Keep the original paint stack.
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


def _expand(tile, page_bounds, budget, layer, covers=None):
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
                if covers and tile.can_trim and layer == "":
                    visible = covers.trim(visible, tile.end)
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
    bounds = tuple(page.rect * page.derotation_matrix)
    # A page knockout group need not produce a device begin_group event.
    doc = page.parent
    covers = None
    if (doc.xref_get_key(page.xref, "Group")[0] == "null"
            and doc.xref_get_key(doc.pdf_catalog(), "OCProperties")[0] == "null"):
        covers = _Covers(bounds)
    source = {row["seqno"]: row for row in rows if "seqno" in row}
    device = _Device(covers, source)
    mupdf.fz_run_page(page.this, device, mupdf.FzMatrix(*page.derotation_matrix), mupdf.FzCookie())
    mupdf.fz_close_device(device)
    ranges, expanded, issues = [], [], []
    budget = MAX_VERTICES
    for tile in device.tiles:
        ranges.append(range(tile.start, tile.end))
        try:
            layer = source.get(tile.start, {}).get("layer")
            try:
                paints, used = _expand(tile, bounds, budget, layer, covers)
            except (ValueError, OverflowError, RuntimeError, pathops.PathOpsError):
                # A failed difference or extra vertices must never cost a tile.
                if not covers or not covers.grid:
                    raise
                paints, used = _expand(tile, bounds, budget, layer)
            expanded.extend(paints)
            budget -= used
        except (ValueError, OverflowError, RuntimeError, pathops.PathOpsError) as error:
            issues.append(dict(seqno=tile.start, reason="tiling-pattern", action="dropped-unsupported",
                               exact=False, severity="warning", dropped=True,
                               detail=f"Tiling pattern left out: {error}", paint_rect=[], fill=None,
                               fill_opacity=None))
    return ranges, expanded, issues
