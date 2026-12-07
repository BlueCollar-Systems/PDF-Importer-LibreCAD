"""Keep LibreCAD 2.2's native named dash pens when importing DXF checkpoints."""
from contextlib import contextmanager

from ezdxf.entities.dimstyle import DIM_LINETYPE_ATTRIBS
from ezdxf.xref import ConflictPolicy, Loader, LoadingCommand, get_unique_table_name


# Unlike a DXF table reader, RS_FilterDXFRW::nameToLineType uses a finite
# case-insensitive name table. The PDF exporter emits these 24 native names.
_SIZES = ("TINY", "2", "", "X2")
_NATIVE_PENS = {family + size: (family, rank)
                for family in ("DOT", "DASHED", "DASHDOT", "DIVIDE", "CENTER", "BORDER")
                for rank, size in enumerate(_SIZES)}

# Only spellings that stock 2.2.1.5 maps to the very same native pen may
# accommodate a distinct table definition with a colliding name.
_SAME_NATIVE_PEN = {
    "DOT": ("ACAD_ISO07W100",),
    "DASHED": ("HIDDEN", "ACAD_ISO02W100", "ACAD_ISO03W100"),
    "DASHEDTINY": ("HIDDEN2",),
    "DASHEDX2": ("HIDDENX2",),
    "DASHDOT": ("ACAD_ISO10W100",),
    "DASHDOTX2": ("ACAD_ISO04W100",),
    "DIVIDE": ("ACAD_ISO12W100",),
    "DIVIDEX2": ("ACAD_ISO05W100",),
}
_PEN_ROLE = {alias: role for role in _NATIVE_PENS for alias in (role, *_SAME_NATIVE_PEN.get(role, ()))}


def linetype_pattern_tags(entry):
    """Return the pattern without the record's own R12 metadata."""
    tags = tuple(entry.pattern_tags.tags)
    if (entry.doc is not None and entry.doc.dxfversion == "AC1009" and tags
            and tags[0].code == 5 and tags[0].value == entry.dxf.handle):
        return tags[1:]
    return tags


def _simple_pattern(entry):
    # Complex text/shape patterns, application-defined records and handle
    # references stay isolated. A description is a label, not a pen property.
    tags = linetype_pattern_tags(entry)
    if (not tags or any(t.code not in (72, 73, 40, 49, 74) or (t.code == 74 and t.value)
                        for t in tags) or entry.xdata or entry.appdata
            or entry.has_extension_dict or entry.has_reactors()):
        return None
    # R12 omits group 74. In newer files 74=0 is the same simple dash.
    return entry.dxf.get("flags", 0), tuple(tag for tag in tags if tag.code != 74)


def native_pen_identity(entry):
    """Compare the actual simple pattern and the native enum selected by its name."""
    role = _PEN_ROLE.get(entry.dxf.name.upper())
    if role is None:
        return None
    pattern = _simple_pattern(entry)
    if pattern is not None:
        return role, pattern
    return None


class NativePenConflict(ValueError):
    """A saved base occupies every native spelling with a different definition."""


class RestoreNativePens(LoadingCommand):
    def __init__(self, source, target, *, require_native=False):
        self.target = target
        self.require_native = require_native
        self.warnings = []
        if source.dxfversion == "AC1009":
            # The R12 reader puts the LTYPE record's own handle in its pattern.
            # A newer writer emits these pattern tags verbatim, after its own
            # handle. Remove just the proven metadata in this temporary input.
            for entry in source.linetypes:
                tags = entry.pattern_tags.tags
                if len(linetype_pattern_tags(entry)) < len(tags):
                    del tags[0]
        self.entries = {
            entry.dxf.name.upper(): entry.dxf.handle for entry in source.linetypes
            if entry.dxf.name.upper() in _PEN_ROLE and _simple_pattern(entry) is not None
        }
        self.references = []
        if not self.entries:
            return
        # Capture before XREF loading. Its Layer/MLINESTYLE mapping can change
        # the temporary *source* object. Physical certified files stay untouched.
        for entity in source.entitydb.values():
            attrs = entity.dxf
            fields = DIM_LINETYPE_ATTRIBS if entity.dxftype() == "DIMSTYLE" else ("linetype",)
            for field in fields:
                if attrs.hasattr(field):
                    name = str(attrs.get(field) or "").upper()
                    if name in self.entries:
                        self.references.append((attrs.handle, field, name))
            if entity.dxftype() == "MLINESTYLE":
                for index, element in enumerate(entity.elements):
                    name = element.linetype.upper()
                    if name in self.entries:
                        self.references.append((attrs.handle, index, name))
        # XREF can reuse pre-existing defaults, including layer 0. Never edit
        # those while restoring a copied page. Ordinary graphics are new copies.
        self.preexisting = {e.dxf.handle for table in (target.layers, target.dimstyles) for e in table}
        self.preexisting.update(e.dxf.handle for _, e in target.mline_styles)

    def execute(self, transfer):
        table = self.target.linetypes
        names = {}
        for name, handle in self.entries.items():
            entry = transfer.get_reference_of_copy(handle)
            if entry is None:
                continue  # Unreferenced source definitions are not loaded.
            # Retain the scoped entry (and all handle references to it).
            # Conflicting definitions never overwrite each other. If every
            # equivalent name is taken, retain the new page's own definition.
            names[name] = entry.dxf.name
            role = _PEN_ROLE[name]
            native = _bind_available(table, entry, dict.fromkeys((name, role, *_SAME_NATIVE_PEN.get(role, ()))))
            if native is None:
                if self.require_native:
                    raise NativePenConflict(
                        f"The existing drawing uses every LibreCAD spelling of {name} for different "
                        "linetype definitions. Open the converted PDF separately to retain both native pens."
                    )
                # A foreign checkpoint can contain genuinely different tables
                # for one pen. Keep the page and its exact DXF table pattern.
                # Prefer the closest stock size in the same dash family.
                family, rank = _NATIVE_PENS[role]
                neighbors = sorted((i for i in range(len(_SIZES)) if i != rank), key=lambda i: abs(i - rank))
                candidates = []
                for index in neighbors:
                    pen = family + _SIZES[index]
                    candidates.extend((pen, *_SAME_NATIVE_PEN.get(pen, ())))
                native = _bind_available(table, entry, candidates)
                self.warnings.append({"source_pen": name, "dxf_linetype": native or entry.dxf.name,
                                      "stock_pen": native or "CONTINUOUS",
                                      "reason": "Conflicting source linetype definitions occupied all equivalent stock names."})
            if native is not None:
                names[name] = native
        for source_handle, field, name in self.references:
            entity = transfer.get_reference_of_copy(source_handle)
            if entity is None or entity.dxf.handle in self.preexisting:
                continue
            actual = names.get(name)
            if actual is None:
                continue
            if isinstance(field, int):
                element = entity.elements.elements[field]
                entity.elements.elements[field] = element._replace(linetype=actual)
            else:
                entity.dxf.set(field, actual)


def _bind_available(table, entry, candidates):
    pattern = _simple_pattern(entry)
    for name in candidates:
        if name not in table:
            table.duplicate_entry(entry.dxf.name, name)
            return name
        if _simple_pattern(table.get(name)) == pattern:
            return name
    return None


@contextmanager
def _isolate_special_pen_layers(source):
    """XREF shares layer 0 and DEFPOINTS. Keep the incoming page's own pen."""
    changed = []
    temporary_layers = []
    try:
        for name in ("0", "DEFPOINTS"):
            if name not in source.layers:
                continue
            original = source.layers.get(name)
            if original.dxf.linetype.upper() not in _PEN_ROLE:
                continue
            scoped = get_unique_table_name(name, "BCS_LAYER", source.layers)
            source.layers.duplicate_entry(name, scoped)
            temporary_layers.append(scoped)
            # Nested block members on layer 0 still inherit the INSERT's layer.
            # DEFPOINTS has no such inheritance, so its nested uses follow it.
            entities = source.modelspace() if name == "0" else source.entitydb.values()
            for entity in entities:
                attrs = entity.dxf
                if entity.is_alive and attrs.is_supported("layer") and attrs.layer.upper() == name:
                    changed.append((attrs, attrs.get("layer")))
                    attrs.layer = scoped
        yield
    finally:
        for attrs, prior in changed:
            if prior is None:
                attrs.discard("layer")
            else:
                attrs.layer = prior
        for name in temporary_layers:
            source.layers.remove(name)


def load_checkpoint_resources(source, target):
    """Load one checkpoint with isolated symbols and restore its named pens."""
    with _isolate_special_pen_layers(source):
        loader = Loader(source, target, conflict_policy=ConflictPolicy.XREF_PREFIX)
        loader.load_modelspace()
        pens = RestoreNativePens(source, target)
        loader.add_command(pens)
        loader.execute()
    return pens.warnings
