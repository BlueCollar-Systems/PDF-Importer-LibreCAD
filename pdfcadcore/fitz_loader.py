# -*- coding: utf-8 -*-
"""Import PyMuPDF with validation (skip namespace-only pymupdf stubs)."""
from __future__ import annotations

import importlib
import os
import sys
from typing import Any, List, Optional


#: Shown when a PDF needs a password to open. No importer has a password
#: field, so the message says what to do instead of asking for one.
PASSWORD_PROTECTED_MESSAGE = (
    "This PDF is locked with a password. Open it in a PDF reader, save an "
    "unlocked copy, then import that copy."
)

#: Shown when MuPDF had to rebuild a damaged or cut-off PDF to open it. Many
#: repaired files are complete, so the import goes ahead with this warning.
DAMAGED_PDF_WARNING = (
    "This PDF was damaged and had to be repaired, so parts of the drawing may "
    "be missing. Check the result against the PDF, or re-save the PDF from the "
    "program that made it."
)


class PdfOpenError(Exception):
    """Typed rejection for malformed, empty, or password-locked PDFs at open time.

    A damaged PDF that MuPDF can repair is not rejected: see
    :func:`damaged_pdf_warning`.
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def _module_has_open(mod: Any) -> bool:
    return mod is not None and callable(getattr(mod, "open", None))


def import_fitz(*, prefer_lib_dir: Optional[str] = None) -> Any:
    """Return a fitz-compatible module (pymupdf or legacy fitz) with ``.open``."""
    lib_dir = str(prefer_lib_dir) if prefer_lib_dir else None
    attempts: List[tuple[str, bool]] = [
        ("pymupdf", True),
        ("fitz", True),
        ("pymupdf", False),
        ("fitz", False),
    ]

    last_exc: Optional[BaseException] = None
    for name, use_lib in attempts:
        saved = list(sys.path)
        try:
            if lib_dir and use_lib:
                if lib_dir not in sys.path:
                    sys.path.insert(0, lib_dir)
            elif lib_dir and not use_lib:
                sys.path[:] = [p for p in sys.path if p != lib_dir]
            mod = importlib.import_module(name)
            if _module_has_open(mod):
                return mod
            # Namespace-only stub (failed pip target) — purge and retry without lib_dir.
            if name in sys.modules:
                del sys.modules[name]
            if lib_dir and use_lib:
                sys.path[:] = [p for p in sys.path if p != lib_dir]
                continue
        except ImportError as exc:
            last_exc = exc
        finally:
            sys.path[:] = saved

    msg = "PyMuPDF (fitz) is not available"
    if last_exc is not None:
        raise ImportError(msg) from last_exc
    raise ImportError(msg)


def _classify_open_failure(exc: BaseException) -> PdfOpenError:
    name = type(exc).__name__
    msg = str(exc).lower()
    if "password" in msg or "encrypt" in msg:
        return PdfOpenError("password_protected", PASSWORD_PROTECTED_MESSAGE)
    if name in {"EmptyFileError"}:
        return PdfOpenError("empty_file", "File is empty — not a valid PDF.")
    if name in {"FileDataError", "FileNotFoundError"}:
        return PdfOpenError("not_a_pdf", "This file is not a valid PDF.")
    return PdfOpenError("not_a_pdf", "This file is not a valid PDF.")


def safe_open(path: str, *, prefer_lib_dir: Optional[str] = None) -> Any:
    """Open a PDF with clean typed errors instead of raw PyMuPDF tracebacks.

    Refused: missing, empty, non-PDF, page-less, and files that need a
    password to open. A file with only an owner (permissions) password opens
    without one, so it is not refused. A damaged or cut-off file that MuPDF
    repairs while opening is returned too; callers pass
    :func:`damaged_pdf_warning` on to the user and the import report.
    """
    pdf_path = str(path)
    if not os.path.exists(pdf_path):
        raise PdfOpenError("empty_file", f"File not found: {pdf_path}")
    if os.path.getsize(pdf_path) == 0:
        raise PdfOpenError("empty_file", "File is empty — not a valid PDF.")
    try:
        with open(pdf_path, "rb") as handle:
            header = handle.read(1024)
    except OSError as exc:
        raise _classify_open_failure(exc) from exc
    if b"%PDF-" not in header:
        raise PdfOpenError("not_a_pdf", "This file is not a valid PDF.")

    fitz = import_fitz(prefer_lib_dir=prefer_lib_dir)
    # Delegate the path to PyMuPDF. Modern Windows builds accept Unicode paths,
    # and path-based opening avoids duplicating the complete PDF in memory.
    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 — normalize host-facing open failures
        raise _classify_open_failure(exc) from exc

    # needs_pass / is_encrypted stay False for an owner-password-only file:
    # MuPDF opens it with the empty user password, as every PDF reader does.
    if getattr(doc, "needs_pass", False) or getattr(doc, "is_encrypted", False):
        doc.close()
        raise PdfOpenError("password_protected", PASSWORD_PROTECTED_MESSAGE)
    if int(getattr(doc, "page_count", 0) or 0) == 0:
        doc.close()
        raise PdfOpenError("corrupt", "PDF has no readable pages.")
    return doc


def was_repaired(doc: Any) -> bool:
    """True when MuPDF had to rebuild a damaged PDF's structure to read it.

    A truncated file is the common case: MuPDF rebuilds what it can find and
    the rest of the drawing is silently missing. Documents without the flag
    (test doubles, non-PDF documents) and closed documents read as False.
    """
    try:
        return bool(getattr(doc, "is_repaired", False))
    except Exception:  # noqa: BLE001 - a closed or foreign document is not "repaired"
        return False


def damaged_pdf_warning(doc: Any) -> str:
    """The plain warning for a PDF MuPDF had to repair, or '' when it did not."""
    return DAMAGED_PDF_WARNING if was_repaired(doc) else ""


def sample_process_mb() -> float:
    """Best-effort working-set sample for import_report peak_mb telemetry."""
    try:
        if sys.platform == "win32":
            import ctypes

            class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS_EX()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(),
                ctypes.byref(counters),
                counters.cb,
            ):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
        elif os.path.isfile("/proc/self/status"):
            with open("/proc/self/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        return round(kb / 1024.0, 2)
    except Exception:
        pass
    return 0.0
