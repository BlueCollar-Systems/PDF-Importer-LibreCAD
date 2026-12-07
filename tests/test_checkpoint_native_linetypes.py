import json
from pathlib import Path

import ezdxf
import pytest

from dxf_import_engine import _assemble_checkpoints, _ensure_assembled, _load_checkpoint_modelspace, _write_resumable_summary
from librecad_pdf_importer.drawing_copy import DrawingCopyError
from librecad_pdf_importer.drawing_insert import insert_into_saved_drawing_copy
from librecad_pdf_importer.dxf_framing import frame_modelspace


def _page(path, length=3.175, *, prefix="DASHEDTINY"):
    doc = ezdxf.new("R2010")
    doc.linetypes.add(prefix, pattern=[1.5 * length, length, -0.5 * length],
                      description=f"Source for {path.stem}")
    doc.layers.add("Review", linetype=prefix)
    model = doc.modelspace()
    model.add_arc((4, 4), 2, 0, 115, dxfattribs={"linetype": prefix, "ltscale": 0.625})
    model.add_lwpolyline([(0, 0), (2, 3), (4, 3)], dxfattribs={"layer": "Review"})
    block = doc.blocks.new("Clipped")
    block.add_line((0, 0), (4, 0), dxfattribs={"linetype": "BYBLOCK"})
    block.add_circle((0, 0), 2, dxfattribs={"linetype": prefix})
    model.add_blockref("Clipped", (7, 8), dxfattribs={"linetype": prefix})
    frame_modelspace(doc, (0, 0, 15, 15))
    doc.saveas(path)
    return path


def _intervals(doc, name):
    return [t.value for t in doc.linetypes.get(name).pattern_tags.tags if t.code == 49]


def test_equal_checkpoint_pens_survive_direct_nested_and_inherited_references(tmp_path):
    paths = [_page(tmp_path / f"page_{n:04}.dxf") for n in (1, 2)]
    originals = [path.read_bytes() for path in paths]
    output = tmp_path / "combined.dxf"
    _assemble_checkpoints(paths, str(output))
    doc = ezdxf.readfile(output)
    assert [p.read_bytes() for p in paths] == originals
    for entity in doc.modelspace().query("ARC INSERT"):
        assert entity.dxf.linetype == "DASHEDTINY"
    assert [e.dxf.ltscale for e in doc.modelspace().query("ARC")] == [0.625, 0.625]
    for entity in doc.modelspace().query("LWPOLYLINE"):
        assert entity.dxf.linetype == "BYLAYER"
        assert doc.layers.get(entity.dxf.layer).dxf.linetype == "DASHEDTINY"
    for insert in doc.modelspace().query("INSERT"):
        line, circle = doc.blocks.get(insert.dxf.name)
        assert line.dxf.linetype == "BYBLOCK"
        assert circle.dxf.linetype == insert.dxf.linetype == "DASHEDTINY"
    assert _intervals(doc, "DASHEDTINY") == [3.175, -1.5875]


@pytest.mark.parametrize("native,expected", [("DASHEDTINY", "HIDDEN2"), ("CENTER2", "CENTERTINY")])
def test_conflicting_native_name_keeps_both_actual_patterns(tmp_path, native, expected):
    target = ezdxf.new("R2010")
    first = _page(tmp_path / "page_0001.dxf", 3, prefix=native)
    second = _page(tmp_path / "page_0002.dxf", 7, prefix=native)
    warnings = []
    for path in (first, second):
        warnings.extend(_load_checkpoint_modelspace(ezdxf.readfile(path), target))
    assert [warning["stock_pen"] for warning in warnings] == (["CENTERTINY"] if native == "CENTER2" else [])
    saved = tmp_path / "collision.dxf"
    target.saveas(saved)
    doc = ezdxf.readfile(saved)
    before, after = doc.modelspace().query("ARC")
    assert before.dxf.linetype == native and after.dxf.linetype == expected
    assert _intervals(doc, before.dxf.linetype) == [3, -1.5]
    assert _intervals(doc, after.dxf.linetype) == [7, -3.5]
    assert [doc.layers.get(e.dxf.layer).dxf.linetype for e in doc.modelspace().query("LWPOLYLINE")] == [native, expected]


@pytest.mark.parametrize("name,existing", [("DASHEDTINY", True), ("DASHEDTINY", False), ("CENTER2", True)])
def test_insert_saved_copy_retains_base_and_native_pen_or_reports_conflict(tmp_path, name, existing):
    base = ezdxf.new("R2010")
    if existing:
        base.linetypes.add(name, pattern=[3, 2, -1], description="Existing owner's pen")
        base.modelspace().add_line((0, 0), (10, 0), dxfattribs={"linetype": name})
    else:
        base.modelspace().add_line((0, 0), (10, 0))
    frame_modelspace(base, (0, 0, 10, 10))
    base_path = tmp_path / "base.dxf"
    base.saveas(base_path)
    incoming = _page(tmp_path / "incoming.dxf", prefix=name)
    inputs = [p.read_bytes() for p in (base_path, incoming)]
    output = tmp_path / "merged.dxf"
    if name == "CENTER2":
        with pytest.raises(DrawingCopyError, match="Open the converted PDF separately"):
            insert_into_saved_drawing_copy(base_path, incoming, output)
        assert not output.exists()
    else:
        result = insert_into_saved_drawing_copy(base_path, incoming, output)
        doc = ezdxf.readfile(result.drawing)
        block = doc.blocks.get(result.block_name)
        native = "HIDDEN2" if existing else name
        arc, = block.query("ARC")
        poly, = block.query("LWPOLYLINE")
        assert arc.dxf.linetype == doc.layers.get(poly.dxf.layer).dxf.linetype == native
        assert _intervals(doc, native) == [3.175, -1.5875]
        if existing:
            assert _intervals(doc, name) == [2, -1]
            assert list(doc.modelspace().query("LINE"))[0].dxf.linetype == name
    assert [p.read_bytes() for p in (base_path, incoming)] == inputs


def test_reused_checkpoint_assembly_preserves_reported_pen_disposition(tmp_path):
    pages = [_page(tmp_path / f"page_{i:04}.dxf", i, prefix="CENTER2") for i in (1, 2)]
    manifest = {"source_sha256": "source", "options_sha256": "options", "completed": {
        str(i): {"page_number": i + 1} for i in (0, 1)}}
    stored = tmp_path / "session.json"
    output = tmp_path / "batch.dxf"
    assert _ensure_assembled(pages, str(output), manifest, stored)
    stored_manifest = json.loads(stored.read_bytes())
    assert not _ensure_assembled(pages, str(output), stored_manifest, stored)
    report = _write_resumable_summary(str(output), stored_manifest, [0, 1])
    warning, = json.loads(Path(report).read_bytes())["native_linetype_warnings"]
    assert (warning["checkpoint"], warning["source_pen"], warning["stock_pen"]) == (
        "page_0002.dxf", "CENTER2", "CENTERTINY")


def test_every_exported_native_pen_and_unknown_resource_stay_distinguishable(tmp_path):
    source = ezdxf.new("R2010")
    names = [family + size for family in ("DOT", "DASHED", "DASHDOT", "DIVIDE", "CENTER", "BORDER")
             for size in ("TINY", "2", "", "X2")] + ["HIDDEN2", "SHOP-PEN"]
    for i, name in enumerate(names):
        source.linetypes.add(name, pattern=[3, 2, -1])
        source.modelspace().add_arc((i, 0), 1, 1, 135, dxfattribs={"linetype": name})
    checkpoint = tmp_path / "page_0001.dxf"
    source.saveas(checkpoint)
    output = tmp_path / "recognized.dxf"
    _assemble_checkpoints([checkpoint], str(output))
    doc = ezdxf.readfile(output)
    assert [e.dxf.linetype for e in doc.modelspace().query("ARC")] == [*names[:-1], "page_0001$0$SHOP-PEN"]


def test_custom_layer_zero_keeps_modelspace_pen_and_nested_insert_inheritance(tmp_path):
    source = ezdxf.new("R2010")
    source.linetypes.add("DASHEDTINY", pattern=[3, 2, -1])
    source.layers.get("0").dxf.linetype = "DASHEDTINY"
    source.layers.add("ExplicitLayer", linetype="CONTINUOUS")
    source.modelspace().add_arc((0, 0), 3, 5, 60)
    nested = source.blocks.new("Child")
    nested.add_arc((3, 0), 2, 2, 40)
    source.modelspace().add_blockref("Child", (0, 2))
    source.modelspace().add_blockref("Child", (4, 2), dxfattribs={"layer": "ExplicitLayer"})
    file = tmp_path / "page_0001.dxf"
    source.saveas(file)
    target = ezdxf.new()
    target.modelspace().add_line((1, 1), (2, 3))
    loaded = ezdxf.readfile(file)
    assert _load_checkpoint_modelspace(loaded, target) == []
    assert loaded.modelspace().query("ARC").first.dxf.layer == "0"
    saved = tmp_path / "same-target.dxf"
    target.saveas(saved)
    doc = ezdxf.readfile(saved)
    assert doc.layers.get("0").dxf.linetype.upper() == "CONTINUOUS"
    direct = doc.modelspace().query("ARC").first
    on_zero, on_explicit = doc.modelspace().query("INSERT")
    assert doc.layers.get(direct.dxf.layer).dxf.linetype == "DASHEDTINY"
    assert direct.dxf.layer == on_zero.dxf.layer
    assert doc.blocks.get(on_zero.dxf.name).query("ARC").first.dxf.layer == "0"
    assert doc.layers.get(on_explicit.dxf.layer).dxf.linetype.upper() == "CONTINUOUS"


@pytest.mark.parametrize("target_version", ["R12", "R2010"])
@pytest.mark.parametrize("different_base", [False, True])
def test_disk_r12_own_handle_is_not_part_of_the_dash_pattern(tmp_path, target_version, different_base):
    source = ezdxf.new("R12")
    source.linetypes.add("DASHEDTINY", pattern=[3, 2, -1])
    source.modelspace().add_arc((0, 0), 10, 0, 45, dxfattribs={"linetype": "DASHEDTINY"})
    checkpoint = tmp_path / "page_0001.dxf"
    source.saveas(checkpoint)
    original = checkpoint.read_bytes()
    reopened = ezdxf.readfile(checkpoint)
    old_pen = reopened.linetypes.get("DASHEDTINY")
    assert tuple(old_pen.pattern_tags.tags[0]) == (5, old_pen.dxf.handle)
    target = ezdxf.new(target_version)
    for i in range(10):
        target.modelspace().add_point((i, 5))
    target.linetypes.add("DASHEDTINY", pattern=[6, 4, -2] if different_base else [3, 2, -1])
    target.modelspace().add_arc((0, 4), 10, 0, 90, dxfattribs={"linetype": "DASHEDTINY"})
    assert _load_checkpoint_modelspace(reopened, target) == []
    saved = tmp_path / "roundtripped.dxf"
    target.saveas(saved)
    final = ezdxf.readfile(saved)
    before, after = final.modelspace().query("ARC")
    assert before.dxf.linetype == "DASHEDTINY"
    assert after.dxf.linetype == ("HIDDEN2" if different_base else "DASHEDTINY")
    assert _intervals(final, before.dxf.linetype) == ([4, -2] if different_base else [2, -1])
    assert _intervals(final, after.dxf.linetype) == [2, -1]
    from ezdxf.lldxf.tags import Tags
    physical = Tags.from_text(saved.read_text(encoding="cp1252"))
    start = [i for i, tag in enumerate(physical) if tag == (0, "LTYPE")]
    handles = []
    for pos in start:
        end = next(i for i in range(pos + 1, len(physical)) if physical[i].code == 0)
        handle, = [tag.value for tag in physical[pos:end] if tag.code == 5]
        handles.append(handle)
    assert len(handles) >= 5 and len(set(handles)) == len(handles)
    assert checkpoint.read_bytes() == original
