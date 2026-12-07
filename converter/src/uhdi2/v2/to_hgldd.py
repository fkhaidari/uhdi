"""UHDI v2 layout -> HGLDD 1.0, read straight from `original` / `generated` /
`bindings` / `types`. The document is never rebuilt in the older shapes.

The v2 layout keeps three things apart:

* `original` -- pre-Dedup FIRRTL modules and their variables;
* `generated` -- Verilog modules (declaration `loc`, extern kind);
* `bindings` -- which source lands in which target, and what Verilog
  signal carries each variable.

A target module becomes one HGLDD object (one per source after Dedup,
see below):

* Variables come from the *unscoped* bindings of the target, each joined
  with `original[binding.original].vars` (hgl_loc, type, class info) and
  `binding.vars` (value) and `generated[...].signals` (hdl_loc). A
  variable is named by its `name` when it has one, else its key. Order is
  the order of the source variables. `{"$optimized_out": ...}` or a missing entry
  gives a variable without `value`. A `$op` (expr profile) becomes the
  HGLDD expression with that opcode.
* An instance is a source variable with a module type, or a vector of them.
  Its child keeps the source name; `hdl_obj_name` records a different physical
  path. Inlined scopes retain their source children and class metadata.
* A scoped binding becomes a nested source child. `$inline` resolves its
  binding; it does not add physical path components. Variable names are
  unique within each source scope, not across all inlined scopes.
* The class of a module (`name` and `x-chisel.params`) becomes its
  `source_lang_type_info`. It is read from the `module` type of the
  variable that instantiates the module in its parent, and from the source
  module when no instance names a single class (the root, or instances
  that differ).
* The `source_lang_type_info` of a variable or a struct field is
  `<binding>[<type name>]`, as native HGLDD writes it. The binding comes
  from the variable: `IO` for a port, `Reg` and `Mem` from `storage`,
  `OpResult` for a node, `Wire` otherwise. A field takes the binding of the
  variable. The type name is the type's `name`, or one derived from its
  kind (`UInt<8>`, `Clock`, `Bool[2]`). Parameters come from
  `x-chisel.params` of the type.

Dedup: several unscoped bindings can point at one target. Each becomes
its own object, `obj_name` = the source and `module_name` = the target,
with only that source's variables. An instance's type names the source,
so it picks which object its child entry names.

Locations are `[file, line, col]` or `[file, line, col, endLine,
endCol]` into `files`; a column of 0 means "no column". Source paths lose
their leading `/`, as in the other HGLDD converters.

Known differences from the tree-shaped converter (`uhdi2.to_hgldd`), by
design of the layout: no instance-level `hdl_loc` (the layout locates
modules, not instances), no synthetic leaf ports. An extern module has
ports only when a binding gives their values.

Known differences from the pool converter (`uhdi_to_hgldd`) run on the
layout-1 document of the same design:

* No `<Module>#instance` struct objects and no instance variables
  (`sub0`, `alu`): the layout drops instance port maps. With them go the
  `enum_defs` a parent got only through an instance's ports (`Cpu` in
  rfc-alu); a module lists the enums of its own variables.
* `clock` / `reset` stay. The pool converter drops a port whose signal
  name is a leaf of any aggregate in the whole document, so a parent's
  instance port map (`clock -> clock`) hides them in both modules.
* A struct's `hgl_loc` is the declaration of the first variable of that
  type, by source module name and line (`val io = IO(...)`). The pool
  converter also sees the instance port maps of the parent and can pick
  the instantiation site instead.
* Synthetic ports that duplicate an aggregate leaf by name (`io_out`,
  `io_count`) are gone, even when the field binds to another signal or
  to none.
* A layer-bound module (`*_Verification_*`) gets an object like any
  other target; the pool converter drops the object but keeps the
  child that points at it.
* Enum values are listed by value, as the pool converter does.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List, Optional, Tuple

from uhdi_common.context import ConversionError
from uhdi_to_hgldd.convert import _FileInfo
from .walk import Doc
from .walk import const_bits
from .walk import check_bindings
from .walk import elem_value
from .walk import is_none

EXT_KEY = "x-chisel"


class HGLDDV2ConversionError(ConversionError):
    pass


Types = Dict[str, Any]

# ---- locations ---------------------------------------------------------


def _hgldd_loc(loc: Optional[List[int]], files_pool: List[Dict[str, Any]],
               is_hdl: bool, hdl_fallback: Optional[str],
               files: _FileInfo) -> Optional[Dict[str, Any]]:
    if not loc or len(loc) < 2:
        return None
    idx = loc[0]
    if not (0 <= idx < len(files_pool)):
        return None
    raw_path = str(files_pool[idx].get("path", ""))
    if is_hdl and not raw_path and hdl_fallback:
        raw_path = hdl_fallback
    if not raw_path:
        return None
    if not is_hdl:
        raw_path = raw_path.lstrip("/")
    add = files.add_hdl if is_hdl else files.add_source
    out: Dict[str, Any] = {"file": add(raw_path) + 1}
    out["begin_line"] = loc[1]
    out["end_line"] = loc[3] if len(loc) > 3 else loc[1]
    if len(loc) > 2 and loc[2]:
        out["begin_column"] = loc[2]
        out["end_column"] = loc[4] if len(loc) > 4 else loc[2]
    return out


# ---- types --------------------------------------------------------------


def _type_description(tref: str, types: Types) -> Dict[str, Any]:
    t = types.get(tref)
    if t is None:
        return {"type_name": "logic"}
    kind = t.get("kind")
    if kind == "struct":
        return {"type_name": tref}
    if kind == "vector":
        elem_ref = t.get("elem", "")
        size = int(t.get("size", 0))
        # Vec[Bundle]: HGLDD names the type after the last numbered
        # element object (<vec>_<size-2>), or the base name for size 1.
        if (types.get(elem_ref) or {}).get("kind") == "struct" and size > 0:
            name = f"{tref}_{size - 2}" if size >= 2 else tref
            return {"type_name": name, "unpacked_range": [size - 1, 0]}
        elem = dict(_type_description(elem_ref, types))
        if size > 0:
            elem["unpacked_range"] = [size - 1, 0, *(elem.get("unpacked_range") or [])]
        return elem
    if kind == "enum":
        return _type_description(t.get("base", ""), types)
    # Any other kind, including one this reader does not know, is its bits.
    width = int(t.get("width", 1))
    return {"type_name": "logic"} if width <= 1 else \
           {"type_name": "logic", "packed_range": [width - 1, 0]}


def _child_types(t: Dict[str, Any], vectors: bool = True) -> List[str]:
    """The types directly under `t`: struct field types, and the element
    type of a vector when `vectors`."""
    if t.get("kind") == "struct":
        return [f.get("type", "") for f in t.get("fields") or []]
    if vectors and t.get("kind") == "vector":
        return [t.get("elem", "")]
    return []


def _topo_structs(types: Types) -> List[str]:
    """Struct ids, inner before outer."""
    visiting: set = set()
    visited: set = set()
    order: List[str] = []

    def visit(tid: str) -> None:
        if tid in visited:
            return
        if tid in visiting:
            raise HGLDDV2ConversionError(
                f"cycle in type pool: '{tid}' references itself transitively")
        t = types.get(tid)
        if t is None:
            return
        kind = t.get("kind")
        if kind in ("struct", "vector"):
            visiting.add(tid)
            for c in _child_types(t):
                visit(c)
            visiting.discard(tid)
            visited.add(tid)
            if kind == "struct":
                order.append(tid)

    for tid in types:
        visit(tid)
    return order


def _hgldd_params(params: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for p in params:
        q = dict(p)
        if "typeName" in q:
            q["type"] = q.pop("typeName")
        v = q.get("value")
        if v is not None and not isinstance(v, str):
            q["value"] = json.dumps(v)
        out.append(q)
    return out


def _class_info(entry: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The class of a `module` type or a source module."""
    if not entry or not entry.get("name"):
        return None
    out: Dict[str, Any] = {"type_name": entry["name"]}
    if params := (entry.get(EXT_KEY) or {}).get("params"):
        out["params"] = _hgldd_params(params)
    return out


def _binding(var: Dict[str, Any]) -> str:
    """The Chisel binding of a variable, as native HGLDD names it."""
    if var.get("dir"):
        return "IO"
    if (storage := var.get("storage")) == "reg":
        return "Reg"
    if storage == "mem":
        return "Mem"
    return "OpResult" if var.get("node") else "Wire"


_KIND_NAMES = {"clock": "Clock", "reset": "Reset", "asyncreset": "AsyncReset"}


def _type_name(tref: str, types: Types) -> Optional[str]:
    """The source name of a type, derived from its kind when it has none."""
    t = types.get(tref) or {}
    if name := t.get("name"):
        return name
    kind = t.get("kind")
    if kind == "uint":
        return f"UInt<{t.get('width')}>"
    if kind == "sint":
        return f"SInt<{t.get('width')}>"
    if kind == "vector":
        elem = _type_name(t.get("elem", ""), types)
        return f"{elem}[{t.get('size', 0)}]" if elem else None
    return _KIND_NAMES.get(kind)


def _var_type_info(binding: str, tref: str,
                   types: Types) -> Optional[Dict[str, Any]]:
    """`binding[TypeName]` of a variable, params from the type."""
    t = types.get(tref) or {}
    name = _type_name(tref, types)
    if not name:
        return None
    out: Dict[str, Any] = {"type_name": f"{binding}[{name}]"}
    params = (t.get(EXT_KEY) or {}).get("params")
    if not params and t.get("kind") == "vector":
        # The parameters of Chisel's `Vec(length, gen)`, as native HGLDD
        # lists them.
        params = [{"name": "gen", "type": "=> T"},
                  {"name": "length", "type": "Int",
                   "value": str(t.get("size", 0))}]
    if params:
        out["params"] = _hgldd_params(params)
    return out


# ---- values -------------------------------------------------------------


def _scalar(v: Any, tref: str, types: Types) -> Dict[str, Any]:
    if isinstance(v, str):
        return {"sig_name": v}
    if isinstance(v, dict) and "$zero_width" in v:
        # HGLDD has no zero-width value; EmitHGLDD writes one zero bit.
        return {"bit_vector": "0"}
    if isinstance(v, dict) and "$slice" in v:
        return {"opcode": "[]", "operands": [
            {"sig_name": v["$slice"]},
            {"integer_num": v["hi"]}, {"integer_num": v["lo"]}]}
    if isinstance(v, dict) and "$const" in v:
        c = v["$const"]
        if isinstance(c, str):
            # HGLDD reads the width from the string.
            bits = const_bits(c)
            return {} if bits is None else {"bit_vector": bits}
        width = int((types.get(tref) or {}).get("width", 0))
        return ({"bit_vector": format(c & ((1 << width) - 1), f"0{width}b")}
                if width > 0 else {"integer_num": c})
    if isinstance(v, dict) and "$op" in v:
        # The expr profile uses HGLDD's opcodes; a plain number is a count
        # or a bit index. An operand without a value leaves the whole
        # expression without one, except a branch of `?:`.
        operands = [
            {"integer_num": a} if isinstance(a, int) else _scalar(a, "", types)
            for a in v.get("args") or []]
        if v["$op"] == "?:" and len(operands) == 3 and operands[0] != {}:
            # `?:` needs a value only in the branch it selects, and HGLDD has
            # no operand for "no value". A branch without one takes the
            # other branch's operand: the expression is right whenever the
            # selected branch is the known one, which is when it has a value.
            _, a, b = operands
            if a == {} and b != {}:
                operands[1] = b
            elif b == {} and a != {}:
                operands[2] = a
        return {} if {} in operands else {"opcode": v["$op"], "operands": operands}
    return {}


def _value(v: Any, tref: str, types: Types) -> Dict[str, Any]:
    t = types.get(tref) or {}
    kind = t.get("kind")
    if kind == "struct":
        operands = [_value(v.get(f["name"]) if isinstance(v, dict) else None,
                           f["type"], types) for f in t.get("fields") or []]
        return {"opcode": "'{", "operands": operands}
    if kind == "vector":
        elem = t.get("elem", "")
        operands = []
        for i in range(int(t.get("size", 0))):
            operands.append(_value(elem_value(v, i), elem, types))
        return {"opcode": "'{", "operands": operands}
    if not is_none(v):
        if value := _scalar(v, tref, types):
            return value
    # HGLDD has no empty operand, and readers reject one. An unknown leaf is
    # x bits of its width, so the aggregate keeps its shape.
    if t.get("kind") == "enum":
        t = types.get(t.get("base", "")) or {}
    return {"bit_vector": "x" * max(int(t.get("width", 1)), 1)}


def _bits(tref: str, types: Types) -> int:
    t = types.get(tref) or {}
    if t.get("kind") == "struct":
        return sum(_bits(f["type"], types) for f in t.get("fields") or [])
    if t.get("kind") == "vector":
        return int(t.get("size", 0)) * _bits(t.get("elem", ""), types)
    if t.get("kind") == "enum":
        return _bits(t.get("base", ""), types)
    return int(t.get("width", 0))


def _packed(sig: str, tref: str, lo: int, types: Types) -> Dict[str, Any]:
    """A packed aggregate held by the signal `sig`, its leaves slices of it:
    the first struct field is the most significant, vector element 0 the
    least. `lo` is the lowest bit of `tref` in `sig`."""
    t = types.get(tref) or {}
    if t.get("kind") == "struct":
        operands = []
        hi = lo + _bits(tref, types)
        for f in t.get("fields") or []:
            hi -= _bits(f["type"], types)
            operands.append(_packed(sig, f["type"], hi, types))
        return {"opcode": "'{", "operands": operands}
    if t.get("kind") == "vector":
        elem = t.get("elem", "")
        w = _bits(elem, types)
        return {"opcode": "'{", "operands": [
            _packed(sig, elem, lo + i * w, types)
            for i in range(int(t.get("size", 0)))]}
    w = _bits(tref, types)
    if w == 0:
        return {"bit_vector": "0"}
    return _scalar({"$slice": sig, "hi": lo + w - 1, "lo": lo}, tref, types)


def _top_value(v: Any, tref: str, types: Types) -> Optional[Dict[str, Any]]:
    if is_none(v):
        return None
    kind = (types.get(tref) or {}).get("kind")
    if kind == "vector" and isinstance(v, str):
        # One array signal holds the whole vector, such as a memory. The
        # waveform has a trace per element, `v[i]` as Verilator dumps it;
        # tywaves finds no trace for the whole array.
        size = int((types.get(tref) or {}).get("size", 0))
        return {"opcode": "'{", "operands": [{"sig_name": f"{v}[{i}]"}
                                              for i in range(size)]}
    if kind == "struct" and isinstance(v, str):
        return _packed(v, tref, 0, types)
    if kind in ("struct", "vector"):
        return _value(v, tref, types) if isinstance(v, (dict, list)) else None
    return _scalar(v, tref, types) or None


# ---- document access ----------------------------------------------------


def _type_refs(tref: str, types: Types) -> Iterator[str]:
    """`tref` and every type nested under it."""
    stack, seen = [tref], set()
    while stack:
        cur = stack.pop()
        if not cur or cur in seen:
            continue
        seen.add(cur)
        yield cur
        stack.extend(_child_types(types.get(cur) or {}))


def _location_types(tref: str, types: Types,
                    seen: Optional[set] = None) -> Iterator[str]:
    """`tref` and every struct-member type, not walking into vectors."""
    seen = seen if seen is not None else set()
    if not tref or tref in seen:
        return
    seen.add(tref)
    yield tref
    for c in _child_types(types.get(tref) or {}, vectors=False):
        yield from _location_types(c, types, seen)


# CIRCT's Verilog identifier legalization also applies to names displayed
# by the native Tywaves frontend.
_SV_KEYWORDS = frozenset("""
alias always always_comb always_ff always_latch and assert assign assume attribute
automatic before begin bind bins binsof bit break buf bufif0 bufif1 byte case
casex casez cell chandle checker class clocking cmos config const constraint
context continue cover covergroup coverpoint cross deassign default defparam
design disable dist do edge else end endattribute endcase endclass endclocking
endconfig endfunction endgenerate endgroup endinterface endmodule endpackage
endprimitive endprogram endproperty endspecify endsequence endtable endtask enum
event expect export extends extern final first_match for force foreach forever
fork forkjoin function generate genvar highz0 highz1 if iff ifnone ignore_bins
illegal_bins import incdir include initial initvar inout input inside instance int
integer interconnect interface intersect join join_any join_none large liblist
library local localparam logic longint macromodule matches medium modport module
nand negedge new nmos nor noshowcancelled not notif0 notif1 null or output package
packed parameter pmos posedge primitive priority program property protected pull0
pull1 pulldown pullup pulsestyle_onevent pulsestyle_ondetect pure rand randc
randcase randsequence rcmos real realtime ref reg release repeat return rnmos
rpmos rtran rtranif0 rtranif1 scalared sequence shortint shortreal showcancelled
signed small solve specify specparam static strength string strong0 strong1 struct
super supply0 supply1 table tagged task this throughout time timeprecision
timeunit tran tranif0 tranif1 tri tri0 tri1 triand trior trireg type typedef union
unique unsigned use var vectored virtual void wait wait_order wand weak0 weak1
while wildcard wire with within wor xnor xor INIT_RANDOM INIT_RANDOM_PROLOG_
PRINTF_COND PRINTF_COND_ STOP_COND STOP_COND_ RANDOM RANDOMIZE RANDOMIZE_DELAY
RANDOMIZE_GARBAGE_ASSIGN RANDOMIZE_INVALID_ASSIGN RANDOMIZE_REG_INIT
RANDOMIZE_MEM_INIT SYNTHESIS PRINTF_COND VCS ENABLE_INITIAL_REG_
""".split())


class _Doc(Doc):
    def __init__(self, doc: Dict[str, Any], native_hierarchy: bool = False):
        super().__init__(doc)
        self.native_hierarchy = native_hierarchy
        self.info = _FileInfo()
        self.memory_modules = {
            module for module, data in self.source.items()
            if any(var.get("storage") == "mem" for var in (data.get("vars") or {}).values())
        }
        self.scoped_by_target: Dict[str, List[Dict[str, Any]]] = {}
        self.doc_bindings: List[Dict[str, Any]] = doc.get("bindings", [])
        self._infos: Optional[Dict[Tuple[str, str], List[Dict[str, Any]]]] = None
        for b in self.doc_bindings:
            if b.get("inline_path"):
                self.scoped_by_target.setdefault(b["generated"], []).append(b)

    def inst_type(self, var: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The `module` type of a variable, or of the elements of a vector
        of instances."""
        tref, seen = var.get("type", ""), set()
        while tref not in seen:
            seen.add(tref)
            t = self.types.get(tref) or {}
            if t.get("kind") == "module":
                return t
            if t.get("kind") != "vector":
                return None
            tref = t.get("elem", "")
        return None

    def inst_module(self, var: Dict[str, Any]) -> Optional[str]:
        """The source module a variable instantiates."""
        return (self.inst_type(var) or {}).get("module")

    def is_instance(self, var: Dict[str, Any]) -> bool:
        return self.inst_module(var) is not None

    def instances(self, bindings: List[Dict[str, Any]]
                  ) -> Iterator[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """(name, source var, binding value) of every instance in `bindings`.
        The name is the variable's, with `_<index>` for each element of a
        vector of instances."""
        for b in bindings:
            svars = self.vars(b["original"])
            for vname, value in (b.get("vars") or {}).items():
                var = svars.get(vname)
                if var is not None and self.is_instance(var):
                    yield from self._elements(var.get("name") or vname, var,
                                              var.get("type", ""), value)

    def _elements(self, name: str, var: Dict[str, Any], tref: str, value: Any
                  ) -> Iterator[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        t = self.types.get(tref) or {}
        if t.get("kind") == "vector":
            for i in range(int(t.get("size", 0))):
                yield from self._elements(f"{name}_{i}", var, t.get("elem", ""),
                                          elem_value(value, i))
        elif isinstance(value, dict):
            yield name, var, value

    def class_infos(self, source: str, target: str) -> List[Dict[str, Any]]:
        """Distinct class records of the variables that instantiate `source`
        as `target`, in document order."""
        if self._infos is None:
            self._infos = {}
            for b in self.doc_bindings:
                for _, var, value in self.instances([b]):
                    info = _class_info(self.inst_type(var))
                    if "$inst" in value and info:
                        key = (self.inst_module(var), value.get("module"))
                        records = self._infos.setdefault(key, [])
                        if info not in records:
                            records.append(info)
        return self._infos.get((source, target), [])

    def src_loc(self, loc: Optional[List[int]]) -> Optional[Dict[str, Any]]:
        return _hgldd_loc(loc, self.files, False, None, self.info)

    def hdl_loc(self, loc: Optional[List[int]],
                fallback: Optional[str]) -> Optional[Dict[str, Any]]:
        return _hgldd_loc(loc, self.files, True, fallback, self.info)


# ---- enums ---------------------------------------------------------------


def _enum_index(d: _Doc) -> Tuple[Dict[str, int], Dict[str, Dict[str, Any]]]:
    ids: Dict[str, int] = {}
    defs_by_target: Dict[str, Dict[str, Any]] = {}
    for tname in d.target:
        defs: Dict[str, Any] = {}
        for b in d.by_target.get(tname, []) + d.scoped_by_target.get(tname, []):
            for var in d.vars(b["original"]).values():
                for tref in _type_refs(var.get("type", ""), d.types):
                    t = d.types.get(tref) or {}
                    if t.get("kind") != "enum":
                        continue
                    eid = ids.setdefault(tref, len(ids))
                    values = sorted((t.get("values") or {}).items(), key=lambda lv: int(lv[1]))
                    defs[str(eid)] = {str(v): lab for lab, v in values}
        if defs:
            defs_by_target[tname] = defs
    return ids, defs_by_target


# ---- struct objects ------------------------------------------------------


def _field_vars(d: _Doc, t: Dict[str, Any], loc: Optional[Dict[str, Any]],
                binding: Optional[str], enum_ids: Dict[str, int]
                ) -> List[Dict[str, Any]]:
    port_vars = []
    for f in t.get("fields") or []:
        pv = {"var_name": f["name"], **_type_description(f["type"], d.types)}
        if loc:
            pv["hgl_loc"] = loc
        if (eid := enum_ids.get(f["type"])) is not None:
            pv["enum_def_ref"] = eid
        if binding and (slti := _var_type_info(binding, f["type"], d.types)):
            pv["source_lang_type_info"] = slti
        port_vars.append(pv)
    return port_vars


def _struct_objects(d: _Doc, enum_ids: Dict[str, int]) -> List[Dict[str, Any]]:
    structs: Dict[str, List[Tuple[List[int], str, Optional[str]]]] = {}
    vecs: Dict[str, Tuple[List[int], str, Optional[str]]] = {}
    for skey, smod in d.source.items():
        for var in (smod.get("vars") or {}).values():
            loc = var.get("loc")
            if not loc:
                continue
            binding = _binding(var)
            for tref in _location_types(var.get("type", ""), d.types):
                kind = (d.types.get(tref) or {}).get("kind")
                if kind == "struct":
                    structs.setdefault(tref, []).append((loc, skey, binding))
                elif kind == "vector" and tref not in vecs:
                    vecs[tref] = (loc, skey, binding)

    struct_loc: Dict[str, Any] = {}
    struct_binding: Dict[str, str] = {}
    for tid, cands in structs.items():
        loc, _skey, binding = min(
            cands, key=lambda c: (str(c[1]), int(c[0][1]), int(c[0][2]) if len(c[0]) > 2 else 0))
        struct_loc[tid] = d.src_loc(loc)
        struct_binding[tid] = binding

    vec_by_elem: Dict[str, List[Tuple[str, int, Optional[Dict[str, Any]],
                                      Optional[str]]]] = {}
    for vtid, vd in d.types.items():
        if vd.get("kind") != "vector":
            continue
        eref = vd.get("elem", "")
        if (d.types.get(eref) or {}).get("kind") != "struct":
            continue
        size = int(vd.get("size", 0))
        if size < 1:
            continue
        vloc = d.src_loc(vecs[vtid][0]) if vtid in vecs else None
        vbinding = vecs[vtid][2] if vtid in vecs else None
        vec_by_elem.setdefault(eref, []).append((vtid, size, vloc, vbinding))

    out = []
    for tid in _topo_structs(d.types):
        t = d.types[tid]
        loc = struct_loc.get(tid)
        binding = struct_binding.get(tid)
        port_vars = _field_vars(d, t, loc, binding, enum_ids)
        obj: Dict[str, Any] = {"kind": "struct", "obj_name": tid, "port_vars": port_vars}
        if loc:
            obj["hgl_loc"] = loc
        out.append(obj)

        for vtid, size, vloc, vbinding in vec_by_elem.get(tid, []):
            elem_pvs = _field_vars(d, t, vloc or loc, vbinding, enum_ids)
            base = {"kind": "struct", "obj_name": vtid, "port_vars": elem_pvs}
            if vloc:
                base["hgl_loc"] = vloc
            out.append(base)
            for i in range(size - 1):
                eo = {"kind": "struct", "obj_name": f"{vtid}_{i}", "port_vars": elem_pvs}
                if vloc:
                    eo["hgl_loc"] = vloc
                out.append(eo)
    return out


# ---- modules -------------------------------------------------------------


def _port_var(d: _Doc, name: str, var: Dict[str, Any], binding: Dict[str, Any],
              enum_ids: Dict[str, int], hdl_path: Optional[str]) -> Dict[str, Any]:
    tref = var.get("type", "")
    raw = (binding.get("vars") or {}).get(name)
    value = _top_value(raw, tref, d.types)
    var_name = var.get("name") or name
    if d.native_hierarchy and var_name in _SV_KEYWORDS:
        var_name += "_0"
    out: Dict[str, Any] = {"var_name": var_name}
    out.update(_type_description(tref, d.types))
    if value:
        out["value"] = value
    if loc := d.src_loc(var.get("loc")):
        out["hgl_loc"] = loc
    signals = (d.target.get(binding.get("generated", "")) or {}).get("signals") or {}
    vloc = (signals.get(raw) or {}).get("loc") if isinstance(raw, str) else None
    if loc := d.hdl_loc(vloc, hdl_path):
        out["hdl_loc"] = loc
    generated_port = d.native_hierarchy and binding["original"] in d.memory_modules and var.get("dir")
    if not generated_port and (slti := _var_type_info(_binding(var), tref, d.types)):
        out["source_lang_type_info"] = slti
    if (eid := enum_ids.get(tref)) is not None:
        out["enum_def_ref"] = eid
    return out


def _module_class_info(d: _Doc, bindings: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The class of the module: the one record all instances agree on, else
    the source module's own, which is all a root has."""
    records = []
    for b in bindings:
        infos = d.class_infos(b["original"], b["generated"])
        info = infos[0] if len(infos) == 1 else _class_info(
            d.source.get(b["original"]))
        if info and info not in records:
            records.append(info)
    return records[0] if len(records) == 1 else None


def _instance_child(d: _Doc, name: str, var: Dict[str, Any],
                    value: Dict[str, Any]) -> Dict[str, Any]:
    if (d.native_hierarchy and d.inst_module(var) in d.memory_modules
            and value["$inst"].endswith(name + "_ext")):
        name = name + "_ext"
    child: Dict[str, Any] = {"name": name}
    if name != value["$inst"]:
        child["hdl_obj_name"] = value["$inst"]
    child["obj_name"] = d.inst_module(var)
    child["module_name"] = value["module"]
    if info := (_class_info(d.inst_type(var))
                or _class_info(d.source.get(child["obj_name"]))):
        child["source_lang_type_info"] = info
    if loc := d.src_loc(var.get("loc")):
        child["hgl_loc"] = loc
    return child


def _uniquifier(used: set):
    suffix: Dict[str, int] = {}

    def uniquify(name: str) -> str:
        if name not in used:
            used.add(name)
            return name
        n = suffix.get(name, 0)
        while True:
            cand = f"{name}_{n}"
            n += 1
            if cand not in used:
                suffix[name] = n
                used.add(cand)
                return cand

    return uniquify


def _source_children(
    d: _Doc,
    tname: str,
    bindings: List[Dict[str, Any]],
    enum_ids: Dict[str, int],
    hdl_path: Optional[str],
    active: frozenset = frozenset()
) -> List[Dict[str, Any]]:
    children = []
    for name, var, value in d.instances(bindings):
        if "$inst" in value:
            children.append(_instance_child(d, name, var, value))
            continue
        if "$inline" not in value:
            continue
        key = (d.inst_module(var), tuple(value["$inline"]))
        if key in active:
            raise HGLDDV2ConversionError("cyclic inline source hierarchy")
        scoped = [
            b for b in d.scoped_by_target.get(tname, [])
            if b["original"] == key[0] and tuple(b["inline_path"]) == key[1]
        ]
        if not scoped:
            continue
        node = {
            "name":
            name,
            "obj_name":
            key[0],
            "port_vars":
            _ports(d, scoped, enum_ids, hdl_path),
            "children":
            _source_children(d, tname, scoped, enum_ids, hdl_path,
                             active | {key})
        }
        if loc := d.src_loc(var.get("loc")):
            node["hgl_loc"] = loc
        if info := (_class_info(d.inst_type(var))
                    or _class_info(d.source.get(key[0]))):
            node["source_lang_type_info"] = info
        children.append(node)
    return children


def _ports(d: _Doc, bindings: List[Dict[str, Any]], enum_ids: Dict[str, int],
           hdl_path: Optional[str]) -> List[Dict[str, Any]]:
    port_vars: List[Dict[str, Any]] = []
    seen: set = set()
    uniquify = _uniquifier(set())
    for b in bindings:
        for vname, var in d.vars(b["original"]).items():
            if vname in seen or d.is_instance(var):
                continue
            seen.add(vname)
            pv = _port_var(d, vname, var, b, enum_ids, hdl_path)
            pv["var_name"] = uniquify(pv["var_name"])
            port_vars.append(pv)
    return port_vars


def _module_object(d: _Doc, tname: str, bindings: List[Dict[str, Any]],
                   enum_ids: Dict[str, int], enum_defs: Dict[str, Dict[str,
                                                                       Any]],
                   hdl_path: Optional[str]) -> Dict[str, Any]:
    tmod = d.target[tname]
    first_src = bindings[0]["original"] if bindings else tname
    out: Dict[str, Any] = {
        "kind": "module",
        "obj_name": first_src,
        "module_name": tname
    }
    hdl_loc = d.hdl_loc(tmod.get("loc"), hdl_path)
    if slti := _module_class_info(d, bindings):
        out["source_lang_type_info"] = slti
    if tmod.get("kind") == "extern":
        out["isExtModule"] = 1
        if defs := enum_defs.get(tname):
            out["enum_defs"] = defs
        out["port_vars"] = _ports(d, bindings, enum_ids, hdl_path)
        out["children"] = []
        return out
    for b in bindings:
        if loc := d.src_loc((d.source.get(b["original"]) or {}).get("loc")):
            out["hgl_loc"] = loc
            break
    if hdl_loc:
        out["hdl_loc"] = hdl_loc
    if defs := enum_defs.get(tname):
        out["enum_defs"] = defs

    port_vars = _ports(d, bindings, enum_ids, hdl_path)
    out["port_vars"] = port_vars

    children = _source_children(d, tname, bindings, enum_ids, hdl_path)
    if d.native_hierarchy:
        # Original Tywaves lists the physical children of an inlined scope on
        # its enclosing hardware module. Keep source scopes in the UHDI view.
        physical = []
        def lift(scope):
            kept = []
            for child in scope.get("children", []):
                if "module_name" in child:
                    child["name"] = child.pop("hdl_obj_name", child["name"])
                    physical.append(child)
                else:
                    lift(child)
                    kept.append(child)
            scope["children"] = kept
            scope.pop("obj_name", None)
            scope.pop("source_lang_type_info", None)
        for child in children:
            if "module_name" not in child:
                lift(child)
        children.extend(physical)
    out["children"] = children
    return out


def _hdl_path(d: _Doc) -> Optional[str]:
    for f in d.files:
        if f.get("generated") and f.get("path"):
            return str(f["path"])
    referenced = {value["module"]
                  for bs in d.by_target.values()
                  for _, _, value in d.instances(bs) if "$inst" in value}
    roots = [t for t in d.target if t not in referenced]
    return roots[0] + ".sv" if roots else None


def convert(doc: Dict[str, Any], *, native_hierarchy: bool = False) -> Dict[str, Any]:
    d = _Doc(doc, native_hierarchy)
    hdl_path = _hdl_path(d)
    if hdl_path:
        d.info.add_hdl(hdl_path)
    enum_ids, enum_defs = _enum_index(d)

    objects = _struct_objects(d, enum_ids)
    referenced = {
        value["module"]
        for binding in d.doc_bindings
        for _, _, value in d.instances([binding]) if "$inst" in value
    }
    pending = []
    for target, bindings in d.by_target.items():
        if target not in referenced:
            named = [b for b in bindings if b["original"] == target]
            pending.extend(named or bindings)
    reached, reachable = set(), set()
    while pending:
        binding = pending.pop()
        key = (binding["original"], binding["generated"],
               tuple(binding.get("inline_path", [])))
        if key in reached:
            continue
        reached.add(key)
        if not key[2]:
            reachable.add(key[:2])
        for _, var, value in d.instances([binding]):
            source = d.inst_module(var)
            if "$inst" in value:
                child = d.unscoped.get((source, value["module"]))
                if child:
                    pending.append(child)
            elif "$inline" in value:
                pending.extend(b for b in d.scoped_by_target.get(key[1], [])
                               if b["original"] == source
                               and b["inline_path"] == value["$inline"])
    for t in d.target:
        # Dedup merged several sources into this target: one object per
        # source, each with its own variables, so an instance's type
        # names the object it shows.
        bindings = [
            b for b in d.by_target.get(t, [])
            if (b["original"], t) in reachable
        ]
        if not bindings and d.by_target.get(t):
            continue
        groups = [[b] for b in bindings] if len(bindings) > 1 else [bindings]
        objects.extend(
            _module_object(d, t, g, enum_ids, enum_defs, hdl_path)
            for g in groups)

    info = d.info
    hdl_start = info.hdl_start if info.hdl_start is not None else len(
        info.ordered)
    hgldd: Dict[str, Any] = {"version": "1.0", "file_info": list(info.ordered)}
    if info.ordered:
        hgldd["hdl_file_index"] = hdl_start + 1
    return {"HGLDD": hgldd, "objects": objects}
