"""Generated pattern cells exercise the ordinary PDF-to-DXF extraction and export."""

import ezdxf
import pymupdf
import pytest
from ezdxf.math import area

from librecad_pdf_importer.core.document import ExtractionOptions, extract_document
from librecad_pdf_importer.core import tiling_patterns
from librecad_pdf_importer.exporters.dxf_exporter import DxfExportOptions, export_to_dxf


def make_pattern(source, rotation):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=100)
        pattern = doc.get_new_xref()
        doc.update_object(pattern, """<< /Type /Pattern /PatternType 1 /PaintType 1
            /TilingType 1 /BBox [0 0 8 10] /XStep 12 /YStep 14
            /Matrix [0 1 -1 0 3 5] /Resources << >> >>""")
        # The stripe crosses both ends of its cell. The gap between adjacent
        # bounding boxes must remain clear, as must the cutout in the target.
        doc.update_stream(pattern, b"0.8 0.2 0.1 RG 2 w -4 4 m 14 4 l S")
        doc.xref_set_key(page.xref, "Resources", f"<< /Pattern << /Weave {pattern} 0 R >> >>")
        stream = doc.get_new_xref()
        doc.update_object(stream, "<< >>")
        doc.update_stream(stream, b"q /Pattern cs /Weave scn 10 10 105 70 re 44 22 25 35 re f* Q "
                                      b"0 0 0 RG 1 w 5 88 m 125 88 l S")
        page.set_contents(stream)
        page.set_rotation(rotation)
        doc.save(source)


@pytest.mark.parametrize("rotation", [0, 90])
def test_repeated_vector_ink_matches_pdf_mask_and_cell_gaps(tmp_path, rotation):
    import numpy as np
    from PIL import Image, ImageDraw

    source = tmp_path / "weave.pdf"
    make_pattern(source, rotation)
    output = tmp_path / "weave.dxf"
    with extract_document(str(source), ExtractionOptions()) as extraction:
        assert extraction.pages[0].resolved_mode == "vector"
        assert not extraction.pages[0].clip_fill_issues
        export_to_dxf(extraction, str(output), DxfExportOptions())
    with pymupdf.open(source) as doc:
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(2, 2))
        rgb = np.asarray(pix.pil_image()).astype(int)
        expected = rgb[:, :, 0] - rgb[:, :, 2] > 100
    model = ezdxf.readfile(output).modelspace()
    assert not model.query("IMAGE")
    faces = list(model.query("HATCH"))
    assert len(faces) > 20
    image = Image.new("1", (pix.width, pix.height))
    draw = ImageDraw.Draw(image)
    for face in faces:
        assert face.dxf.true_color == 0xcc331a
        for loop in face.paths:
            points = [(x * 144 / 25.4, pix.height-y * 144 / 25.4) for x, y, _ in loop.vertices]
            draw.polygon(points, fill=1)
    # Test both the painted interior and the surrounding clear area. Ignore
    # one edge pixel where PIL and the PDF renderer use different coverage.
    from PIL import ImageFilter
    mask = np.asarray(image)
    expected_image = Image.fromarray(expected.astype("uint8") * 255)
    inside = np.asarray(expected_image.filter(ImageFilter.MinFilter(3))) > 0
    nearby = np.asarray(expected_image.filter(ImageFilter.MaxFilter(3))) > 0
    assert inside.sum() > 100
    assert mask[inside].all()
    assert not mask[~nearby].any()


def test_pattern_budget_reports_lost_item_and_keeps_following_pen(tmp_path, monkeypatch):
    source = tmp_path / "bounded.pdf"
    make_pattern(source, 0)
    monkeypatch.setattr(tiling_patterns, "MAX_CELLS", 2)
    with extract_document(str(source), ExtractionOptions(import_mode="vector")) as extraction:
        page = extraction.pages[0]
        assert any(issue["dropped"] and "budget" in issue["detail"] for issue in page.clip_fill_issues)
        assert len(page.page_data.primitives) == 1
        assert page.page_data.primitives[0].stroke_color == (0, 0, 0)


def test_two_color_cell_repeats_stroked_curve_and_clips_partial_cells(tmp_path):
    source = tmp_path / "spots.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=90, height=75)
        pattern = doc.get_new_xref()
        doc.update_object(pattern, """<< /Type /Pattern /PatternType 1 /PaintType 1
            /TilingType 1 /BBox [0 0 10 10] /XStep 10 /YStep 10 /Resources << >> >>""")
        doc.update_stream(pattern, b"0.75 g 0 0 10 10 re f 0 g 0 G 1 w "
                                   b"5 3 m 7.7 3 7.7 7 5 7 c 2.3 7 2.3 3 5 3 c h B")
        form = doc.get_new_xref()
        doc.update_object(form, f"""<< /Type /XObject /Subtype /Form /BBox [0 0 90 75]
            /Resources << /Pattern << /Dots {pattern} 0 R >> >> >>""")
        doc.update_stream(form, b"/Pattern cs /Dots scn 24 16 22 20 re f")
        doc.xref_set_key(page.xref, "Resources", f"<< /XObject << /Form {form} 0 R >> >>")
        stream = doc.get_new_xref()
        doc.update_object(stream, "<< >>")
        doc.update_stream(stream, b"/Form Do")
        page.set_contents(stream)
        doc.save(source)
    with extract_document(str(source), ExtractionOptions()) as extraction:
        page = extraction.pages[0]
        assert not page.clip_fill_issues and not page.images
        output = tmp_path / "spots.dxf"
        export_to_dxf(extraction, str(output), DxfExportOptions())
    faces = ezdxf.readfile(output).modelspace().query("HATCH")
    dots = [entity for entity in faces if entity.dxf.true_color == 0x010101]
    assert len(dots) == 9
    factor = 25.4/72
    center = [(x/factor, y/factor) for e in dots for x, y, _ in e.paths[0].vertices
              if 30 < x/factor < 40 and 20 < y/factor < 30]
    # The editable face includes the stroke around the curved fill.
    assert max(y for x, y in center) - min(y for x, y in center) == pytest.approx(5, abs=.05)
    for e in faces:
        for x, y, _ in e.paths[0].vertices:
            assert 24-1e-4 <= x/factor <= 46+1e-4
            assert 16-1e-4 <= y/factor <= 36+1e-4


def test_arc_candidate_stays_below_later_white_knockout_and_centerline(tmp_path):
    source = tmp_path / "stack.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=120)
        page.draw_polyline([(15, 45), (135, 45), (136, 48), (138, 65), (18, 65), (15, 45)],
                           color=None, fill=(.2, .2, .2))
        page.draw_rect((30, 50, 110, 60), color=None, fill=(1, 1, 1))
        page.draw_line((30, 55), (110, 55), color=(0, 0, 0), width=2)
        doc.save(source)
    output = tmp_path / "stack.dxf"
    with extract_document(str(source), ExtractionOptions()) as extraction:
        export_to_dxf(extraction, str(output), DxfExportOptions())
    entities = list(ezdxf.readfile(output).modelspace().entities_in_redraw_order())
    assert [e.dxftype() for e in entities] == ["HATCH", "HATCH", "LINE"]
    assert entities[1].dxf.true_color == 0xfefefe


def _label_dxf(tmp_path, cover, *, state="", earlier=False, group=False, layer=False,
               calibrated=False):
    source = tmp_path / "label.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=100, height=80)
        cell = doc.get_new_xref()
        doc.update_object(cell, """<< /Type /Pattern /PatternType 1 /PaintType 1
            /TilingType 1 /BBox [0 0 8 8] /XStep 10 /YStep 10 /Resources << >> >>""")
        doc.update_stream(cell, b"1 0 3 8 re W n 0 g 0 0 8 8 re f")
        if state == "mask":
            mask = doc.get_new_xref()
            doc.update_object(mask, """<< /Type /XObject /Subtype /Form /BBox [0 0 100 80]
                /Group << /S /Transparency /CS /DeviceGray >> /Resources << >> >>""")
            doc.update_stream(mask, b"0.5 g 0 0 100 80 re f")
            state = f"/SMask << /S /Luminosity /G {mask} 0 R >>"
        doc.xref_set_key(page.xref, "Resources", f"""<< /Pattern << /P {cell} 0 R >>
            /ExtGState << /GS << {state} >> >> >>""")
        pattern = b"q /Pattern cs /P scn 10 10 60 50 re f Q "
        label = b"q /GS gs 1 g " + cover + b" Q "
        if calibrated:
            doc.xref_set_key(page.xref, "Resources/ColorSpace", """<< /C [/CalRGB <<
                /WhitePoint [0.9505 1 1.089] /Gamma [2.2 2.2 2.2]
                /Matrix [0.4124 0.2126 0.0193 0.3576 0.7152 0.1192 0.1805 0.0722 0.9505]
                >>] >>""")
            label = b"q /GS gs /C cs 1 1 1 sc " + cover + b" Q "
        if layer:
            oc = doc.add_ocg("Labels")
            doc.xref_set_key(page.xref, "Resources/Properties", f"<< /Label {oc} 0 R >>")
            label = b"/OC /Label BDC " + label + b"EMC "
        if group:
            doc.xref_set_key(page.xref, "Group", "<< /S /Transparency /K true >>")
        stream = doc.get_new_xref()
        doc.update_object(stream, "<< >>")
        doc.update_stream(stream, label + pattern if earlier else pattern + label)
        page.set_contents(stream)
        doc.save(source)
    output = tmp_path / "label.dxf"
    with extract_document(str(source), ExtractionOptions(import_mode="vector")) as extraction:
        export_to_dxf(extraction, str(output), DxfExportOptions())
    saved = ezdxf.readfile(output)
    assert not saved.audit().errors
    assert not saved.modelspace().query("IMAGE")
    return list(saved.modelspace().query("HATCH"))


def _black_faces(hatches):
    return [[(x * 72 / 25.4, y * 72 / 25.4) for x, y, _ in hatch.paths[0].vertices]
            for hatch in hatches if hatch.dxf.true_color == 0x010101]


def test_label_removes_only_covered_ink_even_if_cad_reorders_faces(tmp_path):
    faces = _label_dxf(tmp_path, b"20 22 30 20 re f")
    assert sum(h.dxf.true_color == 0xfefefe for h in faces) == 1
    black = _black_faces(faces)
    # Six columns of five 3x8 stripes. Each covered column loses 6+8+2 pt.
    assert sum(map(area, black)) == pytest.approx(720 - 144)
    for face in black:
        xs, ys = zip(*face, strict=True)
        assert max(xs) <= 20 or min(xs) >= 50 or max(ys) <= 22.0001 or min(ys) >= 41.9999


@pytest.mark.parametrize(("state", "remaining"), [
    ("", 576), ("/ca .5", 720), ("/op true /OPM 1", 720),
])
def test_calibrated_rgb_label_only_trims_when_opaque(tmp_path, state, remaining):
    hatches = _label_dxf(tmp_path, b"20 22 30 20 re f", calibrated=True, state=state)
    assert sum(map(area, _black_faces(hatches))) == pytest.approx(remaining)


@pytest.mark.parametrize("cover", [
    b"20 20 10 20 re 40 20 10 20 re f",
    b"20 20 30 20 re 30 20 10 20 re f*",
    b"20 20 30 20 re 30 20 10 20 re W* n 0 0 100 80 re f",
])
def test_cover_gaps_and_clip_holes_preserve_middle_stripes(tmp_path, cover):
    black = _black_faces(_label_dxf(tmp_path, cover))
    assert sum(map(area, black)) == pytest.approx(720 - 96)
    assert sum(area(face) for face in black if 30 < face[0][0] < 40) == pytest.approx(120)


@pytest.mark.parametrize("options", [
    {"earlier": True}, {"state": "/ca .5"}, {"state": "/op true /OPM 1"},
    {"state": "/BM /Multiply"}, {"state": "mask"}, {"layer": True}, {"group": True},
])
def test_unproven_cover_leaves_editable_pattern_intact(tmp_path, options):
    black = _black_faces(_label_dxf(tmp_path, b"20 20 30 20 re f", **options))
    assert len(black) == 30
    assert sum(map(area, black)) == pytest.approx(720)


@pytest.mark.parametrize("failure", ["budget", "difference"])
def test_trim_limits_never_drop_the_underlying_pattern(tmp_path, monkeypatch, failure):
    if failure == "budget":
        monkeypatch.setattr(tiling_patterns, "MAX_COVER_CHECKS", 1)
    else:
        original = tiling_patterns.pathops.op

        def fail_difference(first, second, operation):
            if operation == tiling_patterns.pathops.PathOp.DIFFERENCE:
                raise RuntimeError("synthetic difference failure")
            return original(first, second, operation)

        monkeypatch.setattr(tiling_patterns.pathops, "op", fail_difference)
    black = _black_faces(_label_dxf(tmp_path, b"20 20 30 20 re f"))
    assert sum(map(area, black)) == pytest.approx(720)


@pytest.mark.parametrize("stroke", [
    b"1 J 1 j 2 2 m 10 2 l 10 10 l S",
    b"1 J 6 6 m 6 6 l S",
    b"1 J [0 4] 0 d 2 6 m 10 6 l S",
    b"[3] 0 d 1 6 m 11 6 l S",
])
def test_pattern_round_dots_and_odd_dash_periods(tmp_path, stroke):
    # Compare native saved HATCH ink, including the white spaces between dots,
    # to a high-resolution rendering of the actual PDF operators.
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter

    source, output = tmp_path / "dots.pdf", tmp_path / "dots.dxf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=48, height=48)
        cell = doc.get_new_xref()
        doc.update_object(cell, '''<< /Type /Pattern /PatternType 1 /PaintType 1
            /TilingType 1 /BBox [0 0 12 12] /XStep 12 /YStep 12 /Resources << >> >>''')
        doc.update_stream(cell, b"0 G 2 w " + stroke)
        doc.xref_set_key(page.xref, "Resources", f"<< /Pattern << /P {cell} 0 R >> >>")
        paint = doc.get_new_xref()
        doc.update_object(paint, "<<>>")
        doc.update_stream(paint, b"/Pattern cs /P scn 0 0 48 48 re f")
        page.set_contents(paint)
        doc.save(source)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(8, 8), colorspace=pymupdf.csGRAY)
        ink = pix.pil_image().point(lambda value: 255 if value < 128 else 0)
    with extract_document(str(source), ExtractionOptions(import_mode="vector")) as extraction:
        assert not extraction.pages[0].clip_fill_issues
        export_to_dxf(extraction, str(output), DxfExportOptions())
    model = ezdxf.readfile(output).modelspace()
    assert not model.query("IMAGE")
    native = Image.new("1", ink.size)
    draw = ImageDraw.Draw(native)
    scale = 8 * 72 / 25.4
    for hatch in model.query("HATCH"):
        for loop in hatch.paths:
            draw.polygon([(x * scale, native.height-y * scale) for x, y, _ in loop.vertices], fill=1)
    inside = np.asarray(ink.filter(ImageFilter.MinFilter(5))) > 0
    outside = np.asarray(ink.filter(ImageFilter.MaxFilter(5))) == 0
    assert inside.any() and np.asarray(native)[inside].all()
    assert not np.asarray(native)[outside].any()
