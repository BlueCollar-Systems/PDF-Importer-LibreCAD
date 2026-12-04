"""Invalid reference dimensions must not import or write a scaled drawing."""
from unittest.mock import Mock

import pymupdf
import pytest

import dxf_import_engine
import pdf2dxf
from librecad_pdf_importer import cli

INVALID_SCALES = ["0", "-1", "-0", "nan", "inf", "-inf", "1e999"]


@pytest.mark.parametrize("flags", [
    ["--scale", "0"], ["--scale", "-1"], ["--scale", "nan"], ["--scale", "inf"],
    ["--reference-detected-mm", "10"], ["--reference-real-mm", "10"],
    ["--reference-detected-mm", "0", "--reference-real-mm", "10"],
    ["--reference-detected-mm", "10", "--reference-real-mm", "-1"],
    ["--reference-detected-mm", "nan", "--reference-real-mm", "10"],
    ["--reference-detected-mm", "10", "--reference-real-mm", "inf"],
    ["--reference-detected-mm", "1e-300", "--reference-real-mm", "1e300"],
    ["--reference-detected-mm", "1e300", "--reference-real-mm", "1e-300"],
])
def test_invalid_scale_stops_before_source_or_output_work(monkeypatch, capsys, flags):
    monkeypatch.setattr("sys.argv", ["lcpdf-import", "drawing.pdf", *flags])
    imported = Mock()
    exported = Mock()
    monkeypatch.setattr(cli, "run_import", imported)
    monkeypatch.setattr(cli, "export_to_dxf", exported)
    assert cli.main() == 1
    assert capsys.readouterr().err.strip()
    imported.assert_not_called()
    exported.assert_not_called()


def _drawing(tmp_path):
    path = tmp_path / "D042.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=144, height=144)
        page.draw_line((20, 20), (100, 100))
        doc.save(path)
    return path


@pytest.mark.parametrize("value", INVALID_SCALES)
def test_pdf2dxf_rejects_an_invalid_scale_as_a_usage_error(monkeypatch, capsys, tmp_path, value):
    # pdf2dxf.exe used to start the import and fail with a raw Python error
    # ("ValueError: cannot convert float NaN to integer", exit 3).
    converted = Mock()
    monkeypatch.setattr(dxf_import_engine, "convert", converted)
    output = tmp_path / "D042.dxf"
    assert pdf2dxf.main([str(_drawing(tmp_path)), str(output), f"--scale={value}"]) == 2
    err = capsys.readouterr().err
    assert err.strip() == pdf2dxf.INVALID_SCALE_MESSAGE
    assert "Error" not in err
    converted.assert_not_called()
    assert list(tmp_path.iterdir()) == [tmp_path / "D042.pdf"]


@pytest.mark.parametrize("value", INVALID_SCALES)
def test_lcpdf_import_uses_the_same_scale_rule_and_words(monkeypatch, capsys, value):
    monkeypatch.setattr("sys.argv", ["lcpdf-import", "drawing.pdf", f"--scale={value}"])
    monkeypatch.setattr(cli, "run_import", Mock())
    assert cli.main() == 1
    assert capsys.readouterr().err.strip() == pdf2dxf.INVALID_SCALE_MESSAGE


@pytest.mark.parametrize("value", INVALID_SCALES)
def test_gui_uses_the_same_scale_rule_and_words(value):
    pytest.importorskip("tkinter")
    import gui

    app = Mock()
    app._var_scale.get.return_value = value
    with pytest.raises(ValueError) as raised:
        gui.Pdf2DxfApp._capture_options(app)
    assert str(raised.value) == pdf2dxf.INVALID_SCALE_MESSAGE


def test_pdf2dxf_passes_a_valid_scale_to_the_converter(monkeypatch, capsys, tmp_path):
    converted = Mock(return_value={"pages": 1, "entities": 1})
    monkeypatch.setattr(dxf_import_engine, "convert", converted)
    output = tmp_path / "D042.dxf"
    assert pdf2dxf.main([str(_drawing(tmp_path)), str(output), "--scale", "0.5"]) == 0
    converted.assert_called_once()
    assert converted.call_args.kwargs["config"].user_scale == 0.5
    assert pdf2dxf.INVALID_SCALE_MESSAGE not in capsys.readouterr().err


def test_both_cli_entrypoints_default_to_the_documented_legacy_dxf():
    from pdf2dxf import _build_parser

    assert cli.build_parser().parse_args(["drawing.pdf"]).dxf_version == "R2010"
    assert _build_parser().parse_args(["drawing.pdf"]).dxf_version == "R2010"
