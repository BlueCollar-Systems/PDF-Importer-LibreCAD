"""Generated pattern cells exercise the ordinary PDF-to-DXF extraction and export."""

import ezdxf
import pymupdf
import pytest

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
