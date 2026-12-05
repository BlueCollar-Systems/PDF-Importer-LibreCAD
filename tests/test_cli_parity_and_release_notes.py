"""Tests for LibreCAD CLI parity (lcpdf-import, lcpdf-batch) and release notes workflow.

Uses synthetic fictional drawings (D042) only.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import types

import ezdxf
import pytest

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from librecad_pdf_importer import batch_cli, cli

ROOT = Path(__file__).resolve().parents[1]


def _write_simple_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=200, height=120)
    page.draw_line((20, 20), (120, 20), color=(0, 0, 0), width=1.0)
    page.insert_text((30, 60), "D042 PANEL", fontsize=10)
    doc.save(str(path))
    doc.close()


def _strict_cp1252_stream() -> tuple[io.BytesIO, io.TextIOWrapper]:
    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp1252", errors="strict", line_buffering=True)
    return buf, stream


# --- cli.py: --editable-text --------------------------------------------------


def test_cli_editable_text_flag_wires_dxf_export_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pdf_path = tmp_path / "D042.pdf"
    _write_simple_pdf(pdf_path)
    out_dxf = tmp_path / "D042.dxf"

    captured_opts = []
    real_export = cli.export_to_dxf

    def spy_export(extraction, output_path, options):
        captured_opts.append(options)
        return real_export(extraction, output_path, options)

    monkeypatch.setattr(cli, "export_to_dxf", spy_export)

    # Default: librecad_editable_text is False.
    monkeypatch.setattr(sys, "argv", ["lcpdf-import", str(pdf_path), "--out", str(out_dxf)])
    assert cli.main() == 0
    assert len(captured_opts) == 1
    assert captured_opts[-1].librecad_editable_text is False

    # With --editable-text: librecad_editable_text is True.
    out_editable = tmp_path / "D042_editable.dxf"
    monkeypatch.setattr(
        sys,
        "argv",
        ["lcpdf-import", str(pdf_path), "--out", str(out_editable), "--editable-text"],
    )
    assert cli.main() == 0
    assert len(captured_opts) == 2
    assert captured_opts[-1].librecad_editable_text is True

    # With --editable-text --no-import-text: stays False because text import is off.
    out_notext = tmp_path / "D042_notext.dxf"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "lcpdf-import",
            str(pdf_path),
            "--out",
            str(out_notext),
            "--editable-text",
            "--no-import-text",
        ],
    )
    assert cli.main() == 0
    assert len(captured_opts) == 3
    assert captured_opts[-1].librecad_editable_text is False


@pytest.mark.parametrize("bad_mode", ["glyphs", "geometry", "raster", "3d_text"])
def test_cli_editable_text_rejects_incompatible_text_modes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], bad_mode: str
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["lcpdf-import", "D042.pdf", "--text-mode", bad_mode, "--editable-text"],
    )
    assert cli.main() == 2
    err = capsys.readouterr().err
    assert "--editable-text" in err
    assert bad_mode in err


# --- cli.py: --preflight without positional pdf -------------------------------


def test_cli_preflight_runs_without_positional_pdf(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["lcpdf-import", "--preflight"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert out.strip()
    assert "LibreCAD" in out or "text" in out.lower()


def test_cli_preflight_still_accepts_optional_positional_pdf(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["lcpdf-import", "--preflight", "D042.pdf"])
    assert cli.main() == 0
    assert capsys.readouterr().out.strip()


def test_cli_missing_positional_pdf_fails_cleanly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["lcpdf-import"])
    assert cli.main() == 1
    err = capsys.readouterr().err.strip()
    assert "--preflight" in err
    assert "--self-test" in err
    assert "--gui" not in err


# --- cli.py: cp1252-tolerant safe printing ------------------------------------


def test_safe_print_handles_non_ascii_on_strict_cp1252_stream() -> None:
    buf, stream = _strict_cp1252_stream()
    cli._safe_print("Wrote report: C:\\D042_café_日本語_αβ.json", file=stream)
    stream.flush()
    decoded = buf.getvalue().decode("cp1252")
    assert "Wrote report:" in decoded
    assert "D042_café_" in decoded
    assert ".json" in decoded


def test_cli_non_ascii_paths_do_not_crash_strict_cp1252_console(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1) Missing non-ASCII PDF path on strict cp1252 stderr
    err_buf, err_stream = _strict_cp1252_stream()
    monkeypatch.setattr(sys, "stderr", err_stream)
    missing = tmp_path / "D042_日本語_missing.pdf"
    monkeypatch.setattr(sys, "argv", ["lcpdf-import", str(missing)])
    assert cli.main() == 1
    err_stream.flush()
    assert err_buf.getvalue().decode("cp1252").strip()

    # 2) Successful conversion with non-ASCII --json and --launch paths on strict cp1252 stdout
    out_dir = tmp_path / "D042_日本語_αβ"
    out_dir.mkdir()
    pdf_path = out_dir / "D042_図面.pdf"
    _write_simple_pdf(pdf_path)
    out_dxf = out_dir / "D042_図面.dxf"
    json_path = out_dir / "D042_レポート.json"

    out_buf, out_stream = _strict_cp1252_stream()
    err_buf2, err_stream2 = _strict_cp1252_stream()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream2)
    monkeypatch.setattr(
        cli,
        "launch_librecad",
        lambda path, executable="": (True, f"Launched LibreCAD with {path}"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "lcpdf-import",
            str(pdf_path),
            "--out",
            str(out_dxf),
            "--json",
            str(json_path),
            "--launch",
        ],
    )
    assert cli.main() == 0
    out_stream.flush()
    rendered = out_buf.getvalue().decode("cp1252")
    assert "Wrote report:" in rendered
    assert "Launched LibreCAD with" in rendered
    assert out_dxf.is_file()
    assert json.loads(json_path.read_text(encoding="utf-8"))["export"]["output_path"]


# --- batch_cli.py: R2010 default ----------------------------------------------


def test_batch_cli_defaults_to_r2010_and_matches_cli_entry_points() -> None:
    args = batch_cli.build_parser().parse_args(["in_dir", "out_dir"])
    assert args.dxf_version == "R2010"
    assert cli.build_parser().parse_args(["D042.pdf"]).dxf_version == "R2010"

    override = batch_cli.build_parser().parse_args(
        ["in_dir", "out_dir", "--dxf-version", "R2018"]
    )
    assert override.dxf_version == "R2018"


def test_batch_cli_writes_r2010_dxf_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()
    _write_simple_pdf(in_dir / "D042.pdf")

    monkeypatch.setattr(sys, "argv", ["lcpdf-batch", str(in_dir), str(out_dir)])
    assert batch_cli.main() == 0
    drawing = ezdxf.readfile(out_dir / "D042.dxf")
    assert drawing.dxfversion == "AC1024"  # R2010


# --- auto-release.yml: release notes file + Start here header -----------------


def test_auto_release_builds_notes_file_with_curated_or_start_here_header() -> None:
    workflow = (ROOT / ".github" / "workflows" / "auto-release.yml").read_text(
        encoding="utf-8"
    )
    publish_job = workflow.split("\n  publish:\n", 1)[1]
    create_step = publish_job.split("- name: Create release", 1)[1].split(
        "- name:", 1
    )[0]

    assert 'CURATED_NOTES="docs/release-notes/v${VERSION}.md"' in create_step
    assert "## Start here - LibreCAD v${VERSION}" in create_step
    assert "releases/generate-notes" in create_step
    assert '--notes-file "$NOTES_FILE"' in create_step
    assert "--generate-notes" not in create_step
    assert "python scripts/" not in create_step

    # Verify the YAML block parses cleanly when PyYAML is available, and that the
    # heredoc terminator has the exact 10-space block indentation.
    lines = create_step.splitlines()
    assert "          EOF" in lines
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        parsed = yaml.safe_load(workflow)
        assert isinstance(parsed, dict)
        steps = parsed["jobs"]["publish"]["steps"]
        create = next(step for step in steps if step.get("name") == "Create release")
        script = create["run"]
        assert "\nEOF\n" in script
        assert "## Start here - LibreCAD v${VERSION}" in script
        # Guard against unescaped backticks in the unquoted heredoc.
        heredoc = script.split("<<EOF\n", 1)[1].split("\nEOF\n", 1)[0]
        stripped = heredoc.replace("\\`", "")
        assert "`" not in stripped, "Unescaped backticks inside <<EOF heredoc would execute in bash"


def test_safe_print_handles_stub_stream_without_encoding() -> None:
    written: list[str] = []

    class _AsciiOnlyStream(types.SimpleNamespace):
        def write(self, text: str) -> int:
            text.encode("ascii")
            written.append(text)
            return len(text)

    cli._safe_print("D042_日本語.pdf", file=_AsciiOnlyStream())
    assert "".join(written).startswith("D042_")
