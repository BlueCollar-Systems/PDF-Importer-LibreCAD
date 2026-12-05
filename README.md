# PDF to DXF Converter for LibreCAD

**BlueCollar-Systems -- BUILT. NOT BOUGHT.**

![Version: 1.0.119](https://img.shields.io/badge/Version-1.0.119-blue.svg)

Converts PDF vector drawings to DXF format for use with LibreCAD, AutoCAD,
DraftSight, QCAD, and any DXF-compatible CAD software.

## Quick Start (Windows Portable ZIP)

1. Download `LibreCAD-PDF-Importer-Windows-Portable_v1.0.119.zip` from the [Releases page](https://github.com/BlueCollar-Systems/PDF-Importer-LibreCAD/releases) and extract the folder.
2. Double-click `lcpdf-gui.exe` (no Python install needed). If Windows SmartScreen shows **"Windows protected your PC"**, click **More info**, then **Run anyway**.
3. Pick your PDF, choose your options, and click **Convert** (or click **Install LibreCAD menu entry** once to add **Plugins → Import PDF (BlueCollar)...** inside LibreCAD 2.2.x).

See [CHANGELOG.md](CHANGELOG.md) for release history. Version 1.0.82 preserves
native zero-ink whitespace TEXT while visible source text whose font LibreCAD
must substitute descends automatically to visually verified glyph outlines.

Version 1.0.118 preserves proved vertical pipe-rule ink as exact outlines when
the native font would shorten it. The decision requires the original bound
glyph contour and actual character frames; a pipe-looking string is not proof.
Editable words admitted by the source-pen check keep their native font and
positive pen, while complete literal search strings remain with outline fallbacks.
The earlier font, baseline and continuous-underline fixes are retained.
Actual v1.0.117 checks confirmed the positive native PDF pen and normal save/fresh
reopening, but native pipe gaps and faint Preview remained appearance failures.
Exact r18 Editable conversion, native DXF2007 Save As and fresh reopening all
completed with normal owned exits. Eleven native Romans word spans retained
LW18; 17 spans used Glyph outlines, and all 28 full literals persisted. Both
black-modelspace checks showed readable words and continuous rules. White-paper
Preview letters still looked faint/fragmented, so appearance remains failed.
The native PDF crop showed readable words and continuous rules with 0.54 pt
strokes; both strict native comparisons still failed on added linetype patterns.
No whole-page/source-pixel match is claimed. See
[native text validation](docs/validation/2026-10-15-native-text-layout.md).

Version 1.0.114 keeps LibreCAD's intended native font when joining converted
pages or adding a PDF to a saved drawing copy. Editable text and hidden search
copies retain their font binding without changing the selected text mode.
Actual r13 desktop results and remaining native save limitations are recorded
in [the round-trip report](docs/validation/2026-10-15-native-roundtrip.md).
Those r13 checks remain historical; later candidate results and their limits
are recorded in the native text validation report.

Version 1.0.109 accepts LibreCAD's qualified inactive Normal plotstyle spelling
when importing into a saved drawing copy, preserves the drawing's original
limits, and compares omitted standard entity defaults without losing the bound
font, paint or geometry checks.

Version 1.0.110 restores zero Z scales in a new saved drawing copy only when the
complete supported block geometry and every placement prove exactly flat. It
keeps both input files intact and preserves the existing font, paint, resource
and drawing-setting checks. Embedded multiline attributes and MTEXT columns
remain unqualified because their hidden geometry requires separate proof.
The generated DXF records each permitted scale change and the input file hashes.

LibreCAD can write zero Z scales again during a later native save. Desktop
2.2.1.5 Save As DXF 2007 and fresh reopen succeeded for the public v1.0.111
candidate fixture, retaining its forward planar geometry. That native writer
changed black true-color fields to adaptive ACI 7, reduced HEADER extents to
ink bounds and discarded the repair record. Strict source equality and whole
page rendered parity are not established. Keep original and generated copies
for traceability; each new candidate still requires its own native checks.

Version 1.0.111 preserves a saved drawing's valid HEADER frame and expands the
copy's bounds to include the imported sheet, margins and page offsets after
drawing-unit conversion. Separate original LAYOUT and view settings stay intact.
Missing or inverted frames use a bounded conservative control envelope only
for supported visible planar geometry. Active text, dimensions or unsupported
payloads or wide polylines without a valid declared frame require a fresh standard DXF save in
LibreCAD. This bounds fallback does not prove exact font or paint appearance.
Original files stay intact. Package/native acceptance was pending at that
source review; later desktop results and limits are recorded in the reports above.

Version 1.0.113 preserves the exact eight-tag native print-settings record while
giving it a valid standard dictionary owner and a readable setup name. Its handle
must be unique and unreferenced in both physical and retained parsed input.
LibreCAD uses this record for page tiling and margins even without references:
the complete ordered base print callbacks are checked from original physical
tags to final physical output under the pinned LibreCAD 2.2.1.5 parser. Incoming
print objects cannot replace the base print settings. Original raw bytes,
parsed tags and the explicit owner/name/dictionary changes are archived; both
inputs remain byte-identical. Every other entity, font, paint, resource, layout
and setting stays guarded. The final generated DXF must audit with zero errors
and zero fixes. Unknown, altered or referenced records are never automatically
rehomed. Native Save may discard the archive and change paint, Z-scale or framing;
complete native equivalence and the new compiled/native candidate remain pending.

It also keeps words from supported symbolic PDF font subsets as editable
source outlines when their original font and observed space glyph prove that the
spacing has no ink. Source conversion and regression checks passed; the new
Windows candidate still needs a fresh LibreCAD desktop open/save/reopen check.

## Features

- Extracts lines, polylines, arcs, circles, rectangles, and closed loops
- Preserves stroke colors, line widths, and dash patterns
- Imports text with font size and rotation
- Text rendering always at maximum fidelity (no quality dials)
- **Professional import (GUI)**: Auto mode only — picks vector/raster/hybrid per page internally
- **CLI/batch modes** (BCS-ARCH-001): Auto, Vector, Raster, Hybrid for scripting
- **Text representations (GUI and CLI)**: Text, Labels, 3D Text, Glyphs, Geometry, or Raster; LibreCAD's 2D host limitation is stated in the 3D Text choice and every fallback is reported instead of silently substituted
- **Maximum fidelity by default** -- no quality tiers, no fast-mode compromises
- Organizes geometry into DXF layers (per-page and per-OCG)
- Outputs DXF versions from R12 through R2018
- CLI and GUI interfaces (including no-console Windows launcher)
- Optional native LibreCAD `Plugins` menu integration (no terminal)
- Optional auto-open in LibreCAD after conversion
- Built on pdfcadcore shared extraction engine

## Import report / scale trust

Every conversion writes `<output>_import_report.json` beside the DXF, and it
carries the drawing scale read from the sheet: `extra.resolved_scale` for a
single run, top-level `resolved_scale` for a resumable run (the GUI and
`--resume`). It is `null` when no scale was found.

The human summary names actual delivered text and keeps a different requested
choice in parentheses. An attempt-verified text-to-outlines substitution is
described separately from raster or degraded delivery. Diagnostics retain
content counts and the legacy `quality_level` with an explicit content-count
basis; these counts do not measure visual fidelity. A rendered comparison and
native Save/reopen checks remain separate evidence.

- Use `factor` only when `confidence >= 0.70` and `fallback_reason` is not `no_scale_detected`.
- Otherwise treat scale as unknown in your CAD workflow.
- When the scale is trusted, the GUI log, the Done box and the `pdf2dxf`
  summary say it in plain words, for example
  `Drawing scale found: 1/4" = 1'-0" (98% sure). This DXF is at paper size (millimetres); to draw at real size put 48 in Scale and convert again.`
  The DXF itself is not rescaled: it stays at paper size times `Scale`.
- When the sheets of one PDF carry different scales, the line lists each scale
  with its pages (`Drawing scales differ by sheet: ...`) and says to convert
  each scale's pages on their own (Pages box or `--pages`) with that Scale;
  it never calls the whole DXF real size then. The report's `resolved_scale`
  is still the most confident page's; each page report has its own.

## Compatibility

See **[COMPATIBILITY.md](COMPATIBILITY.md)** for the full host version matrix (LibreCAD 2.2+, Python 3.12+, DXF consumers).

## Requirements

- Windows portable ZIP (the Windows download; no installer has been published yet): no separate Python or pip packages.
- Source/dev install: Python 3.12+, PyMuPDF 1.28.2, ezdxf 1.4.4,
  FontTools 4.63.0, Matplotlib 3.11.1, and NumPy 2.5.1. All are free software dependencies.

Release binaries are built with exact CPython 3.12.10 AMD64 and hash-locked
wheel closures. The builder removes only pip `RECORD` rows for generated venv
launchers (which embed the checkout path and are not shipped), then verifies the
accepted artifact bytes before publication. Release-gate pytest dependencies and
all token-bearing GitHub Actions are pinned as part of the same provenance chain.

Maintainers regenerate acceptance metadata only after both release archives are
built and smoked:

```powershell
python build_release.py
python build_windows_portable.py
python scripts/smoke_portable_zip.py "dist/LibreCAD-PDF-Importer-Windows-Portable_v*.zip" --source-zip "dist/LibreCAD-PDF-Importer_v*.zip"
python scripts/verify_release_artifacts.py --accept --provenance dist/release-candidate-provenance.json
python scripts/verify_release_artifacts.py
```

Acceptance must run from the clean candidate commit with the exact retained
GitHub Actions ZIPs and canonical provenance sidecar. It requires an
authenticated GitHub CLI so the original run attempt, three-subject artifact
attestation, and retained bytes can be verified; normal schema-1.1 publication
verification repeats that authentication before release creation.

## Installation

### Windows portable release (recommended)

Download `LibreCAD-PDF-Importer-Windows-Portable_vX.Y.Z.zip` from
[Releases](https://github.com/BlueCollar-Systems/PDF-Importer-LibreCAD/releases),
extract it anywhere you can write files, then run `lcpdf-gui.exe`.

The portable ZIP bundles Python, PyMuPDF, ezdxf, FontTools, Matplotlib, NumPy, pdfcadcore, the GUI, and the
CLI launchers. No system Python, pip, or administrator rights are required.

### Open it from inside LibreCAD (Plugins menu)

The portable ZIP also ships a LibreCAD plugin, `librecad-plugin\bc_lcpdf_menu.dll`,
built for **LibreCAD 2.2.x for Windows (64-bit, Qt 5.15)** and verified with
LibreCAD 2.2.1.5. Install it once:

1. Close LibreCAD.
2. Run `lcpdf-gui.exe` and press **Install LibreCAD menu entry...** (next to the
   options). It copies the DLL to `Documents\LibreCAD\plugins` (no admin rights)
   and records where this `lcpdf-gui.exe` lives.
3. Start LibreCAD. The **Plugins** menu now has **Import PDF (BlueCollar)...**.

See [LibreCAD Menu Integration](#librecad-menu-integration) for how it works.

**Offline install:** The portable ZIP works without internet after download. Source ZIP dev installs may run `preflight_check.py --install` once if `lib/` is empty (requires network for that step only).

## Upgrading / skipping versions

Extract a newer portable ZIP over your folder.
Skipping versions (for example, 1.0.40 → 1.0.80) is supported. Before shop
use, run the bundled `pdf2dxf.exe` on one of your own representative PDFs,
open the resulting DXF in LibreCAD, and review its adjacent import report.

Bundled command-line entrypoints:

```powershell
.\pdf2dxf.exe drawing.pdf output.dxf
.\lcpdf-batch.exe "C:\path\to\pdfs" "C:\path\to\out_dxf" --recursive
```

### Source ZIP fallback

Download `LibreCAD-PDF-Importer_vX.Y.Z.zip`, extract it anywhere you can write
files, then run:

```powershell
python preflight_check.py --install
python pdf2dxf.py --gui
```

The source ZIP requires **Python 3.12+** once; `preflight_check.py --install`
downloads PyMuPDF, ezdxf, FontTools, Matplotlib, and NumPy into a private `./lib` folder with no
admin rights.

### From source

```
pip install -r requirements.txt
pip install -e .
```

Source installs are intended for development. Use `python preflight_check.py`
to check dependencies, or `python preflight_check.py --install` to install
PyMuPDF, ezdxf, FontTools, Matplotlib, and NumPy into this checkout's private `lib/` folder
without admin rights.

Optional: build and install the LibreCAD menu plugin from source (Windows,
needs the Qt 5.15.2 `msvc2019_64` kit and Visual Studio C++ build tools):
```
python scripts\build_librecad_plugin.py --smoke --install
```

Enter `All` or an ascending selection such as `1,3-5`. Page selections are
checked against the PDF's page count before importing.
A mixed request such as `1,99` for a three-page PDF stops with a clear error
instead of exporting only page 1. GUI and CLI ranges are bounded before they
are expanded, and invalid selections preserve any existing resume session.

## CLI Usage

Basic conversion:
```
python pdf2dxf.py drawing.pdf
```

Specify output path:
```
python pdf2dxf.py drawing.pdf output.dxf
```

Convert specific pages with a mode:
```
python pdf2dxf.py drawing.pdf --pages 1,3,5 --mode vector --verbose
```

Checkpoint every completed page so an interrupted long job continues instead
of starting over:
```
python pdf2dxf.py drawing.pdf output.dxf --resume --verbose
```

Resume identity includes the exact PDF bytes, every import option, importer
version, conversion-engine bytes, the Editable native text pen rule, and the
resolved LibreCAD executable and LFF font binding (canonical path, size, and
fresh SHA-256). A mismatch is rejected
rather than mixed with prior work. The GUI enables the same page-safe behavior automatically and
provides a responsive **Cancel** button; the active partial page is discarded,
while every already-certified page remains available to **Convert / Resume**.

Force raster mode for scanned PDFs:
```
python pdf2dxf.py drawing.pdf --mode raster
```

Target a specific DXF version:
```
python pdf2dxf.py drawing.pdf --dxf-version R2004
```

All options:
```
python pdf2dxf.py input.pdf [output.dxf] [options]

Options:
  --pages 1,2,3          Pages to convert (default: all)
  --mode MODE            auto | vector | raster | hybrid  (default: auto)
  --text-mode MODE       text | labels | 3d_text | glyphs | geometry | raster
                         (default: text)
  --import-text / --no-import-text  Whether to import text at all (default: on)
  --searchable-text / --no-searchable-text
                         Hidden exact-string TEXT on the frozen layer
                         P###_TEXT_SEARCH (default: on)
  --scale 1.0            Scale factor
  --dxf-version VER      R12 | R2000 | R2004 | R2007 | R2010 | R2013 | R2018
  --gui                  Launch GUI instead of CLI
  --verbose              Print progress
  --resume               Checkpoint and resume exact certified pages
  --version              Show version
```

Per BCS-ARCH-001 Rule 5 the previous quality-tier CLI flags
(`--strict-text-fidelity`, `--hatch-mode`, `--arc-mode`,
`--cleanup-level`, `--lineweight-mode`, `--grouping-mode`,
`--raster-dpi`, `--no-raster-fallback`, `--no-text`, `--no-arcs`)
have been removed. Their consolidated values are applied universally
because every mode targets identical "indistinguishable from source"
quality. This is not a freeze on improvement: a new control is appropriate when
it represents a genuinely distinct capability, preserves the same quality
target, and has production-path verification.

## GUI Usage

Launch the graphical interface:
```
python pdf2dxf.py --gui
```

Installed entrypoint:
```
lcpdf-gui
```

Or run the GUI directly:
```
python gui.py
```

The GUI provides file pickers, **professional single-flow import** (Auto strategy per page),
all six distinct text representations, page range input, option checkboxes, a
determinate page progress bar, page-safe Cancel/Resume, a status log, the
complete report path, and optional auto-open in LibreCAD. The CLI exposes the
same `text`, `labels`, `3d_text`, `glyphs`, `geometry`, and `raster` requests.

## Reproducible fidelity fixtures

`scripts/generate_public_synthetic_corpus.py OUTPUT_DIRECTORY` creates a CC0,
generated-only multi-page PDF stress set (rotation, clipping, text, vectors,
raster transparency, blank page, and malformed input). It reads no customer
file and never writes PDFs into the repository unless a caller explicitly
chooses the repository as the output directory.

`scripts/compare_raster_assets.py REFERENCE.png --dxf OUTPUT.dxf` compares the
exact PNG referenced by a DXF directly with a reference raster. This avoids the
loss and antialiasing changes introduced by rendering the DXF through a third
party before scoring it.

Windows no-console options:
```
launch_lcpdf_gui.pyw
```
or:
```
lcpdf-guiw
```

## LibreCAD Menu Integration

After **Install LibreCAD menu entry...** (portable GUI) and a LibreCAD restart,
LibreCAD's **Plugins** menu has:

| Menu entry | What it does |
|---|---|
| `Import PDF (BlueCollar)...` (also under **Tools**) | Opens the importer window. Pick the PDF, pages, scale, text mode and DXF version there and press **Convert / Resume**. When the conversion succeeds the DXF opens in a new tab of *this* LibreCAD (the same code path as File > Open) and the importer window closes after you dismiss its Done summary. |
| `Import PDF into Saved Drawing Copy (BlueCollar)...` | Choose a saved DXF after saving current edits. Creates a new editable copy with the PDF at 0,0 and drawing-unit conversion; preserves the original. |
| `PDF Importer Settings (BlueCollar)...` | Shows which importer the menu starts; pin another `lcpdf-gui.exe` / `launch_lcpdf_gui.pyw`, or go back to the installed one. |

How it works: the plugin (`plugin/lcpdf_menu`, GPL-2.0-or-later) starts
`lcpdf-gui.exe --librecad-handoff <temp file>` and shows a small "waiting"
dialog (with **Stop Waiting**) while you work in the importer. The importer
runs the normal, unchanged conversion; only after a successful export does it
write the DXF path to the handoff file, which the plugin then opens. A failed
or paused conversion hands nothing back, and closing the importer window just
returns you to LibreCAD. "Open in LibreCAD after convert" is disabled in this
mode so a second LibreCAD is never started.

Limitations:

- Built for LibreCAD **2.2.x for Windows, 64-bit (Qt 5.15 / MSVC)**. Qt 6 based
  LibreCAD development builds, MinGW builds, and Linux/macOS LibreCAD cannot
  load this DLL; use `lcpdf-gui.exe` (with "Open in LibreCAD after convert") there.
- LibreCAD greys out every Plugins entry until a drawing window is open (it
  opens a blank drawing at start-up by default).
- Keep the portable folder where it was when you installed; if you move it,
  press **Install LibreCAD menu entry...** again (or pin it via Settings).
- Importer builds older than the one that shipped the plugin cannot hand the
  DXF back; the plugin then tells you to use File > Open.
- Diagnostics: start LibreCAD with `BC_LCPDF_PLUGIN_TRACE=1` to log each step
  to `%TEMP%\bc_lcpdf_menu.log`.

**Install LibreCAD menu entry...** keeps exactly one `bc_lcpdf_menu.dll` where
LibreCAD looks (LibreCAD loads every `*.dll` in its plugin folders, so leftover
copies such as an old `bc_lcpdf_menu1.dll` or a copy in
`%USERPROFILE%\.librecad\plugins` would show every entry twice); it removes those
and drops a stale path pinned in Settings so the freshly installed importer is
used. It also removes old copies from LibreCAD's program folder
(`C:\Program Files\LibreCAD\plugins` and `...\resources\plugins`). Windows only
lets an administrator delete files there, so when it cannot, the result box
lists them: close LibreCAD and have someone with administrator rights delete
those files.

Uninstall: close LibreCAD and delete `Documents\LibreCAD\plugins\bc_lcpdf_menu.dll`
and `bc_lcpdf_menu-importer.txt` (or run
`python -m librecad_pdf_importer.librecad_plugin_install --uninstall` from source).

## Batch Import

Convert an entire directory tree of PDFs to DXF:

```
python -m librecad_pdf_importer.batch_cli "C:\path\to\pdfs" "C:\path\to\out_dxf" --recursive --mode auto --pages all --json batch_report.json
```

Installed entrypoint:
```
lcpdf-batch "C:\path\to\pdfs" "C:\path\to\out_dxf" --recursive --mode auto --pages all
```

## QA Smoke Harness

Run a quick automated smoke-test pass on one PDF or a folder:

```
python -m librecad_pdf_importer.qa_smoke "C:\path\to\pdfs" --mode auto --pages 1 --min-entities 1 --json qa_smoke.json
```

## Import Modes (BCS-ARCH-001)

Every mode targets **indistinguishable-from-source** fidelity within DXF's
capabilities. Modes differ only in extraction *strategy*, not quality tier.

| Mode | When to Use |
|------|-------------|
| **auto** *(default)* | Picks vector/raster/hybrid per page. Reports what it chose. |
| **vector** | Clean vector PDFs (CAD exports, shop drawings). |
| **raster** | Scanned or image-only PDFs. |
| **hybrid** | Mixed content (vectors + embedded raster). |

### Text Rendering (orthogonal to mode)

The six requests remain structurally distinct. A DXF declaration is not enough
to claim success: the requested semantics and item transform must also survive
serialization. LibreCAD draws native text with its own LFF stroke fonts, which
do not reproduce the source font. Since 1.0.81 a visibly substituted LFF font is
therefore **never certified as delivered Text: glyph outlines are the visual
truth.** A Text, Labels, or 3D Text request still builds the item-specific native
`TEXT` candidate first (source content, anchor, cap height, rotation, independently
measured native full advance, `unicode` LFF binding), refuses to certify it for a visible span, removes
it, and descends to exact Glyphs; only a whitespace-only span, which paints no
ink, ends on native `TEXT`. DXF has no native Label entity, so a Labels request
records that item-scoped impossibility first. Likewise, `TEXT` thickness alone
does not prove visible/editable 3D text in LibreCAD's 2D parent.

**Two text choices in the window: Exact look (default) or Editable text.**

- **Exact look - text as outlines (default)** requests grouped Glyphs directly: every
  word is drawn as exact outlines, the same shapes as the PDF, and an editable
  copy of each string is kept on the hidden layer `P###_TEXT_SEARCH` (see below).
- **Editable text (LibreCAD font)** gives words you can click and edit in
  LibreCAD. Supported words are delivered as native `TEXT` on the visible,
  plotting layer `P###_TEXT`, drawn in a supported LibreCAD LFF font. Letter
  shapes and stroke weight can differ from the PDF while the string, anchor, cap-height setting,
  rotation and full baseline advance match. LEFT/baseline alignment uses a width
  factor measured from the selected installation's LFF font, including all leading
  and trailing spaces. It avoids LibreCAD's FIT ink-box scaling, which can move
  space-prefixed text far outside the drawing. Editing a string changes its
  length at that width factor; no fixed Fit endpoint squeezes it back. Native ink
  bounds are separate from cursor advance and do not prove matching PDF glyphs.
  No outline block, picture or hidden copy is written
  for those words, so the file is also much smaller. The substitution is
  disclosed per item (`parent_native_font_substitution_accepted: true`,
  `visual_verified: false`) and never certified as the PDF's look; the report
  adds `extra.editable_text` (`chosen`, `item_count`, and `pen_sources`, which
  counts where each word's pen came from). Text that cannot be rendered
  reliably stays as exact outlines for that item only and is listed in the report.
  Visible native text also needs a positive pen bound to the PDF's own font
  program. A CFF font gives it through its `StdVW`/`StdHW` stem hints.
  An embedded TrueType font, such as an Arial subset, has no hints, so its
  dominant vertical stem is measured from its own glyph outlines ("pen from
  TrueType outline stem"). Only straight stems of reference letters such as
  `l I 1 H E T P` count. Each must lie between 0.015 and 0.30 em, and at least
  two glyphs must agree. The pen therefore depends on which of those letters
  the PDF's font subset carries: 10 pt Arial gives 0.35 mm from capitals alone
  and 0.30 mm when lowercase letters are present. Every such pen approximates
  the font's stems; it is not a glyph or pixel match. A symbol font draws
  symbols at letter codes (`n` is a diameter sign in the GD&T fonts), so
  LibreCAD's font would show the wrong character. Such a font stays outlines
  when its name is on the importer's list (Symbol, Wingdings, the GD&T fonts
  AMGDT, AIGDT, GDT and SWGDT, the math fonts Symath and SWMath, AcadEref,
  MS Reference Specialty, CommercialPi and others) or when its TrueType
  program marks itself as a symbol font in its OS/2 table (Symbol code page
  or PANOSE Pictorial). A symbol font with an unlisted name whose program has
  no such mark, for example because a PDF printer stripped the OS/2 table, is
  not recognized and can still come in as editable text. A rule
  for CID-keyed CFF font-dict hints exists, but the shared font catalog
  rejects CID-keyed CFF programs before it runs, so such text keeps its
  fallback. A font with no measurable stem (italic TrueType, for example), a
  recognized symbol font, CID-keyed CFF and a font the PDF does not embed follow the
  reported fallback ladder. That normally means exact outlines, or an item
  image when the PDF embeds no font program. Missing proof never supplies an
  arbitrary default pen. See
  [TrueType and CID native pens](docs/validation/2026-10-18-truetype-native-pen.md).
  R12 cannot retain the required positive native TEXT lineweight and also uses
  the fallback. Fallback items retain their representable source strings on
  `P###_TEXT_SEARCH`; any missing or unrepresentable carrier is reported.
  The font comes from your LibreCAD installation; when no LibreCAD is
  found, every word comes in as outlines and the report says why. The command
  line offers the same choice as `pdf2dxf.py --editable-text` (with
  `--text-mode text`, the default, or `labels`). Pages made under one choice
  are never resumed under the other.

**The strings are still in the file: searchable text** (owner decision
2026-09-19). Every span that ends as Glyphs, Geometry, or a Raster patch, and
every dropped item, also gets ONE hidden native `TEXT` entity carrying the exact
source string (not Unicode-normalized) at the item's insertion and rotation,
with the source font's cap height when it is known (otherwise about 0.72 em),
style `unicode`, using the same independently measured LEFT/baseline full advance.
If those native metrics cannot be proved, the exact search string and source
anchor remain in a non-certifying LEFT carrier and the report says its layout is
unverified. These companions live on the
dedicated layer `P###_TEXT_SEARCH`, which is created **frozen** (a frozen layer
is hidden and is not printed) and, from R2000 on, also flagged non-plotting, so
the outlines stay what you see. They make the drawing searchable in the DXF file
itself: a text search of the file finds every string. In a CAD host, thaw
`P###_TEXT_SEARCH` before using its find command, which may skip a frozen layer
(no host find command was tried on these files).

- **To work with editable LFF text** instead of outlines, thaw `P###_TEXT_SEARCH`
  and freeze `P###_TEXT` in the layer list. The thawed text is drawn with
  LibreCAD's substituted `unicode` LFF font: same string, anchor, rotation and
  width, not the source glyph shapes. From R2000 on the layer is also
  non-plotting, and LibreCAD honours that flag on a thawed layer: to print the
  editable text, also switch the layer's print flag on in the layer list,
  otherwise the print carries no text at all. A resumable conversion (`--resume`, and
  every GUI conversion) assembles its pages with a `page_NNNN$0$` prefix on
  every layer name, so the layer is `page_0001$0$P001_TEXT_SEARCH` there; it
  stays frozen and non-plotting.
- The companion **certifies nothing**. `final_representation`, `verified`, entity
  counts, `delivered_text_entity_counts`, and the TEXTMODE-1 buckets are exactly
  what they are without it. Each delivery record gains `search_text`
  (`status`, `handle`, `layer`, `content`), and the report gains
  `extra.searchable_text_companions` (`enabled`, `written`, `not_representable`,
  `failed`, `mismatch`, `layers`).
- A span already delivered as visible `TEXT` (a whitespace span, or the degraded
  `TEXT` on `P###_TEXT_DEGRADED`) gets no companion (`status: not_needed`): its
  string is in the file already.
- A string native `TEXT` cannot carry literally (a caret or `%%` control
  sequence, a literal `\U+XXXX`, a `\P` or `\~`, which LibreCAD turns into a line
  break and a space when it loads `TEXT` - a Windows path such as `C:\PROJ` is
  one - a control character or lone surrogate; in a pre-R2007 file also a
  character beyond U+FFFF) is skipped and reported as `not_representable`.
- A companion can never cost the item or the sheet. One that cannot be written
  is `failed`; one whose exact content, layer, type, or frozen layer is not
  confirmed after the file is written is `mismatch`. Both are counted in
  `result.warnings` (also by `lcpdf-batch`, `qa_smoke`, and the resumable
  summary, which carries its own `searchable_text_companions` block) and answered
  with one warning line on stderr or in the GUI log; the item keeps its own
  `verified` flag and the sheet is never re-exported for it.
- `--no-searchable-text` (`lcpdf-import` and `pdf2dxf.py`) writes no companion
  and creates no layer. `--no-import-text` imports no text, so none either.
- R2007 and later files are UTF-8, so a plain text search of the DXF finds every
  string. R12, R2000, and R2004 files are cp1252: a character in that code page
  (degree, plus-minus, diameter) is one cp1252 byte, and characters outside it
  are stored as `\U+XXXX` escapes (LibreCAD, AutoCAD, and
  `ezdxf.decode_dxf_unicode` decode them), so **a UTF-8 text search of a
  pre-R2007 file does not find non-ASCII strings**.

| Option | GUI | Verified DXF representation |
|--------|-----|-----------------------------|
| **text** | ✅ Editable text | The native DXF `TEXT` candidate is built and checked (source text or an explicitly reported Unicode compatibility normalization, placement, cap height, rotation, source identity, `unicode` LFF binding, independently measured native full-advance layout), but LibreCAD's substituted LFF font does not reproduce the source glyphs, so a visible span is never certified as Text: it is delivered as verified Glyphs and reported as that fallback. Only a whitespace-only span ends as native `TEXT`. The exact string is on the frozen `P###_TEXT_SEARCH` layer. With **Editable text** (`--editable-text`), a visible span ends as native `TEXT` only when the source-pen and native layout checks also pass, disclosed as substituted; otherwise its actual fallback is reported. |
| **labels** | ✅ Labels | DXF exposes no native Label entity. The item-scoped Labels attempt fails loudly without creating a wrong-type alias, the Text rung then refuses the substituted LFF font as above, and the span is delivered as verified Glyphs and reported. The exact string is on the frozen `P###_TEXT_SEARCH` layer. With `--editable-text` the Text rung accepts LibreCAD's font, as for **text**. |
| **3d_text** | ✅ 3D Text | Attempts DXF `TEXT` with positive thickness and +Z extrusion first. Success additionally requires the parent to verify it as visible/editable 3D text. LibreCAD is 2D, so the exact failed item advances to the flat Text rung, which refuses the substituted LFF font as above, and is delivered as verified Glyphs with that transition reported. The exact string is on the frozen `P###_TEXT_SEARCH` layer. |
| **glyphs** | ✅ Exact look (default); Glyphs | One grouped DXF `INSERT` per source text span with outline entities in its owned block definition. This remains structurally distinct from raw Geometry. |
| **geometry** | ✅ Geometry | Raw modelspace `LWPOLYLINE`/`POLYLINE` glyph edges. No `TEXT`, `MTEXT`, or `INSERT` is accepted as Geometry. |
| **raster** | ✅ Raster | A source-PDF-bound PNG of only the exact text item, delivered as a verified DXF `IMAGE`; it is a direct result when requested, not a fallback. |

Plus `--import-text` / `--no-import-text` to skip text entirely.

### Text-Mode Fallback Ladder (TEXTMODE-1)

The requested representation is invariant. Alignment, rotation, width, and
height are corrected and verified inside that type. A same-type retry is not a
fallback. A different rung begins only after all safe strategies for the prior
type fail verification and clean their exact owned DXF handles.

| Requested | Ordered, representation-distinct ladder | Transition proof and verification |
|-----------|------------------------------------------|-----------------------------------|
| **text** | Text → Glyphs → Geometry → item Raster | Native `TEXT` must read back source content or its disclosed compatibility normalization, anchor, cap height, rotation, source advance, parent-native LFF binding, independently measured LEFT full advance, and a live unique handle, **and** prove source-equivalent appearance. A substituted LFF font cannot prove the last one, so only a whitespace-only span terminates here; a visible span removes its candidate and descends to Glyphs. Labels is not inserted as a peer alias rung. |
| **labels** | Labels → Text → Glyphs → Geometry → item Raster | The requested Label capability is evaluated for the exact source item. DXF's missing Label entity is recorded before the Text rung is attempted (and, for a visible span, refused as above); a report-only TEXT/MTEXT relabel is rejected. |
| **glyphs** | Glyphs → Geometry → Text → item Raster | Glyphs try entity-based and independent string-based outline generation before impossibility. Success requires an `INSERT`, nonempty owned outline block, matching bounds, and exact parent/child handles. |
| **geometry** | Geometry → Glyphs → Text → item Raster | Geometry uses the same two outline-generation strategies but success requires raw modelspace edges and matching bounds; an `INSERT` is not Geometry. |
| **3d_text** | 3D Text → Text → Glyphs → Geometry → item Raster | The first rung creates the item-specific DXF `TEXT`, applies and reads back thickness/+Z extrusion, then verifies parent font rendering and 3D display semantics. Flat Text is the next rung (refused for a visible span as above), and a different rung is legal only after the prior attempt is removed with recorded impossibility evidence. |
| **raster** | item Raster | PyMuPDF renders the exact source bbox. Success requires visible pixels, PNG byte verification, exact model placement/size, a live `IMAGE` handle, and an atomically written uniquely owned asset. |

`text2path_failed` means both independent same-representation outline
strategies failed verification and their owned entities were cleaned before
the next distinct rung was attempted.

`import_report.json` includes
`extra.text_representation_delivery` (`bcs.text_representation_delivery/1.0`)
with every source ID, attempted type/strategy, reason/evidence, created and
removed handle, cleanup result, final handle, and supersession. The legacy
`fallback.text` summary remains for UI compatibility. Raster is never assumed
successful.

**One unverifiable text item never costs the sheet** (owner decision
2026-09-19: "these tools are meant to help, not hinder"). Earlier versions
stopped the whole import and wrote no DXF when a single text item could not be
verified. The failure is still classified exactly as before, because a failure
not proven to come from the source may be our bug, but it now costs only that
item, which degrades down this ladder while the sheet exports:

1. the requested rungs above, as always;
2. an item Raster patch, tried whether or not the failure was proven
   (`proof_class` is `proven_impossible`, `unproven_failure`, or
   `invalid_layout`; it repeats the builder's own verdict, so a font failure
   the builder refused to call proven stays `unproven_failure` even when every
   rung ended "impossible");
3. if the patch cannot be made or proven, a **visible** native `TEXT` entity
   carrying the exact source string at the item's insertion, rotation, and
   approximate height on layer `P###_TEXT_DEGRADED`, so a dimension value is
   never silently lost;
4. if even that is impossible, the item is dropped and reported.

The degrade is loud instead of fatal. Every such item stays `verified: false`,
so `text_representation_delivery.verified`, `import_contract_ready`, and the
release smoke gates still fail for that sheet: operators get their drawing,
certification stays strict. `extra.text_items_degraded` lists each item
(`source_id`, `page`, `text`, `reason`, `reason_code`, `proof_class`,
`delivered`; at most 200, with `text_items_degraded_total` and
`text_items_degraded_truncated`), and `result.warnings` counts them together
with any clipped fills that were left out or are approximate. The rescue reason
code is `item_degraded_after_unproven_failure` (or
`item_degraded_after_proven_impossibility`). It is on each item's delivery
record (`fallback_reason_code`), on each `text_items_degraded` entry
(`reason_code`), and grouped in `fallback.text_items_degraded`; the legacy
`fallback.text` summary names one substitution and prefers the sheet's verified
fallbacks, so in the default Text mode it does not carry that code. The
one-sentence `fallback.reason` and the human summary do: the degraded rows
(`text_items_degraded: 1 x text -> raster (...)`, then `N dropped from the
drawing` when any item was dropped) are appended to whatever they already said.
A dropped item sets `fallback.used` and is not counted in
`result.text_entities`, in `pdf2dxf.py`'s `Text items` line, or in the GUI log's
`Text` line. An item whose Raster rung found that the source paints no visible
ink gets no patch; its entry carries `no_visible_ink: true` and its warning says
that nothing was drawn. A rescued text-builder crash keeps a bounded traceback
in its attempt's evidence (`traceback_tail`; the frames and the message are
bounded separately, so a very long message cannot push the raise site out). The
CLI prints one bounded, single-line warning per item on stderr (control
characters removed) for the first 20 items, then one `... and N more degraded
text item(s); see the import report.` line, and still exits 0, and the GUI shows
a warning rather than an error.
The batch CLI writes the sheet but reports it as `DEGRADED`, never `PASS`, and
exits 1 when any sheet is `DEGRADED` or `FAIL`, as it did when such a sheet
failed; a sheet that only had clipped fills left out stays `PASS` with a
warning. The QA smoke harness still fails a degraded sheet.
A resumable conversion (`--resume`, and every GUI conversion) checkpoints such a
page like any other, but announces it as `exported with N degraded text
item(s) - NOT certified`, leaves it out of `pages_certified`, and lists it in
`pages_degraded`; the resumable report carries the same `warnings` and
`text_items_degraded` fields as the page reports.
Post-write verification mismatches confined to identifiable items trigger one
re-export with all of those items forced down the ladder. Structural failures
(duplicate source IDs or handles, no stable source identity, a mismatch that
survives the re-export) still stop the import: the prior DXF is preserved and a
failure report is written whose `extra.terminal_failure` records the error
text, the exception type, whether the stop was deliberate, and a bounded
traceback.

For the import itself, `lcpdf-import` and `pdf2dxf.py` answer with the same exit
codes: `0` means a DXF was written (degraded text items and left-out clipped
fills are warnings on stderr, never a failure); `2` with `Import stopped: ...`
means the import was stopped deliberately, says why, and names the failure
report it left; `3` means any other unexpected failure, answered in one readable
line that names the failure report when the export left one (`--verbose` adds
the traceback). Exit `2` alone does not prove a deliberate stop: `pdf2dxf.py`
keeps its two older exit-`2` answers, which print no `Import stopped` and leave
no failure report, for an unparsable `--pages` value (`Invalid --pages value:
...`) and for a file that turns out not to be a readable PDF once the conversion
has started (a command line that argparse rejects exits `2` as well, with a
usage message). Other argument and open-time rejections keep their existing
codes (`1`, and `130` for an interrupted or cancelled run). If the failure
report itself cannot be written (read-only folder, full disk), the original
error and its exit code are kept and stderr says that the failure report could
not be written. The GUI error box names the failure report as well.

Auto page classification cannot replace extractable text with Raster while a
non-raster text representation is requested. Explicit Raster import mode still
does exactly what it says.

Text Raster images retain the source renderer's exact pixel origin, resolution,
and page-to-model transform. Their saved DXF axes and corners are verified against
that pixel lattice. Qualified final translucent rectangle annotations use alpha
PNG images with the original editable opaque strokes, preserving the requested
text representation below them. This bounded repair requires original source
paint and Normal-blend proof; it does not provide general PDF compositing.

## DXF Compatibility

- **R12**: Maximum compatibility. No true color and no lineweights (lines and
  fills get the nearest ACI color), limited linetypes, and no
  pictures: each picture is left out, its outline is drawn on layer
  `P###_PICTURES_OMITTED_R12`, and one warning line (log, stderr, report
  `extra.pictures_omitted_r12`) says how many. The rest of the drawing is kept.
  A bordered sheet with ink the importer cannot turn into lines (for example a
  pattern fill) keeps its lines and text in every version, with a page picture
  laid under them for the missing ink; at R12 that picture is the one left out.
  A sheet with a smooth colour shading still comes in as a page picture only,
  so at R12 it is just the outline.
- **R2000**: Lineweights, standard linetypes and pictures, but no true color:
  each color is written as the nearest of the 255 ACI colors, and black lines
  and text as ACI 7 (black on a white background, white on a black one), so
  close shades can come out the same.
- **R2004 - R2018**: True color, lineweights and standard linetypes. R2007
  and later files are UTF-8; R12, R2000 and R2004 files are cp1252.

The default R2010 output opens in LibreCAD, AutoCAD 2010+, DraftSight, QCAD,
and virtually all modern DXF readers.

R12 does not serialize a `BLOCK_RECORD` table. Delivery evidence therefore
tracks every serialized glyph-block entity/handle but explicitly excludes that
one parser-generated support record; all R12 `INSERT`, `BLOCK`, `ENDBLK`, and
outline handles still reconcile after reopening.

## Project Structure

```
pdf2dxf.py            CLI entry point
gui.py                Tkinter GUI
dxf_import_engine.py  Pipeline orchestrator
dxf_builder.py        Primitive -> DXF entity mapping
dxf_text_builder.py   Text -> DXF TEXT/MTEXT mapping
pdfcadcore/           Shared PDF extraction core
```

## Known Limitations

| Limitation | Details |
|-----------|---------|
| Password-locked PDFs | A PDF that needs a password to open must be saved as an unlocked copy in a PDF reader first. A PDF with only an owner (permissions) password converts normally |
| Damaged PDFs | A damaged or cut-off PDF that PyMuPDF can repair is converted with a warning that parts of the drawing may be missing (`pdf2dxf.exe` records it in the import report only) |
| Compression filters | Decoding is delegated to PyMuPDF. Malformed or non-standard compressed object streams may fail to parse |
| Raster-only scans | Pure raster PDFs produce no vector geometry |
| Transparency | LibreCAD does not generally composite DXF fill transparency. The final rectangle repair requires a proven source suffix, solid opaque strokes, Normal blending and no masks or transparency groups; other cases retain their existing display limitations. R12 does not use this repair. |
| LibreCAD preview process | The installed LibreCAD 2.2.1.5 Windows CLI can write a valid image-bearing preview and then crash during Qt shutdown. Native exit status remains a failure and is recorded separately from saved DXF and rendered-image checks. |
| Clipped/XObject-heavy PDFs | Complex clip stacks and deeply nested form XObjects can produce partial geometry |
| Native LibreCAD fonts and Labels | LibreCAD draws native text with its own LFF stroke fonts, so visible text is never certified as native Text: Text, Labels, and 3D Text requests deliver exact Glyph outlines (the visual truth) and report that fallback. The exact strings are hidden native `TEXT` on the frozen `P###_TEXT_SEARCH` layer; thaw it and freeze `P###_TEXT` to work with editable LFF text, whose glyph shapes differ from the PDF font (the layer is also non-plotting: switch its print flag on to print that text). LibreCAD 2.2 itself has no find-text command, so "searchable" means a text search of the DXF file; thaw the layer before using another host's find command. A UTF-8 text search of a pre-R2007 (cp1252) file does not find non-ASCII strings: a character in that code page is one cp1252 byte, any other a `\U+XXXX` escape. |
| Damaged or unusable source fonts | Exact-font structural representations are never certified without item-specific impossibility evidence. Without that evidence the item is still delivered (item Raster patch, then visible `TEXT` on `P###_TEXT_DEGRADED`, then a reported drop), but it stays `verified: false`, is listed in `extra.text_items_degraded`, and keeps the sheet out of certification |
| DXF version | R2010 is the recommended default; R12 has no serialized `BLOCK_RECORD`, which is explicitly excluded from durable support identity |
| LibreCAD native save linetypes | When LibreCAD saves a DXF, its native writer rewrites three fine custom dash patterns to built-in linetypes and adds its 27 standard linetypes. Keep the original generated DXF alongside any host-saved copy |
| Legacy hosts | LibreCAD/DXF consumer behavior outside the tested matrix is expected-only until verified |

## License

MIT License. Copyright (c) 2024-2026 BlueCollar-Systems.
