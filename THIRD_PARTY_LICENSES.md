# Third-Party Licenses — LibreCAD PDF Importer

The standalone installer and portable ZIP bundle the third-party components
below so the app runs on any Windows PC with no separate installs. Each
component is the property of its authors and is distributed under its own
license.

| Component | Version | License | Source |
|---|---|---|---|
| CPython | 3.12.10 | PSF License | https://www.python.org/ |
| PyMuPDF (embeds MuPDF) | 1.28.2 | AGPL-3.0 (or Artifex commercial) | https://github.com/pymupdf/PyMuPDF — https://mupdf.com/ |
| ezdxf | 1.4.4 | MIT | https://github.com/mozman/ezdxf |
| FontTools | 4.63.0 | MIT | https://github.com/fonttools/fonttools |
| skia-pathops | 0.9.2 | BSD-3-Clause | https://github.com/fonttools/skia-pathops |
| Matplotlib (`ezdxf.addons.text2path` runtime) | 3.11.1 | PSF-based Matplotlib license | https://github.com/matplotlib/matplotlib |
| Pillow (Matplotlib dependency) | 12.3.0 | HPND and bundled notices | https://github.com/python-pillow/Pillow |
| NumPy (direct importer and ezdxf dependency) | 2.5.1 | BSD-3-Clause and bundled notices | https://github.com/numpy/numpy |
| pyparsing (ezdxf dependency) | 3.3.2 | MIT | https://github.com/pyparsing/pyparsing |
| typing_extensions (ezdxf dependency) | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| PyInstaller + build dependencies | 6.21.0 + exact release lock | upstream licenses, including bootloader exception | https://github.com/pyinstaller/pyinstaller |
| Tcl/Tk (Tkinter) | bundled with CPython | Tcl/Tk (BSD-style) | https://www.tcl.tk/ |

The exact FontTools notices accompany every frozen/portable artifact at
`licenses/FontTools/LICENSE` and `licenses/FontTools/LICENSE.external`. The
primary MIT notice is Copyright (c) 2017 Just van Rossum; the external notice
preserves the SIL Open Font License terms for upstream test-font material.

Every frozen/portable artifact also contains
`licenses/PYTHON_DISTRIBUTIONS.md`, `licenses/python-distributions.json`, and
the exact license files exposed by every distribution in its isolated build
environment. The inventory deliberately includes PyInstaller and its build
dependencies as well as runtime libraries, preventing transitive dependencies
or bootloader terms from becoming an undocumented release assumption.

## AGPL-3.0 notice (PyMuPDF / MuPDF)

This product includes PyMuPDF, which embeds MuPDF, licensed under the GNU Affero
General Public License v3.0. In accordance with the AGPL, the corresponding
source code for the bundled components is available at the URLs above. Keep
this notice with each installer/portable release, and publish a
`third-party-source` release asset when mirroring exact upstream source archives
for a release. The BlueCollar Systems importer source is published at:
https://github.com/BlueCollar-Systems/PDF-Importer-LibreCAD

If you need a build without AGPL components, contact BlueCollar Systems about a
commercially-licensed (Artifex) variant.

## The importer itself

The LibreCAD PDF Importer source authored by BlueCollar Systems is released under
the MIT License (see LICENSE). Because the distributed bundle includes AGPL
components, the bundle **as a whole** is offered under AGPL-3.0 terms; the
original BlueCollar source remains MIT.

## LibreCAD menu plugin (`librecad-plugin/bc_lcpdf_menu.dll`)

The Windows portable ZIP includes a small LibreCAD plugin that adds
`Plugins > Import PDF (BlueCollar)...` to LibreCAD 2.2.x. It implements
LibreCAD's plugin interface (`qc_plugininterface.h` / `document_interface.h`,
copied unmodified from LibreCAD 2.2.1.5 into `plugin/sdk/`), so the plugin is
distributed under **GPL-2.0-or-later**; the full license text ships beside it as
`librecad-plugin/LICENSE.GPL-2.0.txt`, and its complete source is the `plugin/`
folder of the source ZIP and this repository. It links dynamically against the
Qt 5.15 libraries (LGPL-3.0) that LibreCAD itself installs; no Qt binaries are
bundled. The plugin only starts `lcpdf-gui.exe` and opens the DXF that program
writes; it does not share code with the importer.
