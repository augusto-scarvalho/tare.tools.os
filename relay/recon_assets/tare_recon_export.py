"""Read-only Ghidra headless postScript for Tare offline recon (`RCN-01` / `RCN-03`).

Executed ONLY by Ghidra `analyzeHeadless` with a closed-catalog JSON query plan
(`inventory`, `sections`, `imports_exports`, `strings`, `symbols`, `functions`).
Performs strictly read-only inspection of `currentProgram` (never patches bytes,
never executes arbitrary code or shell commands, never modifies original files)
and writes deterministic paginated JSON bound to `target_sha256` and `plan_nonce`.
"""
# pylint: disable=undefined-variable
import json


ALLOWED_OPS = ("inventory", "sections", "imports_exports", "strings", "symbols", "functions")
MAX_PAGE_LIMIT = 100
MAX_IMPORTS_PER_LIB = 256
MAX_FUNCTIONS_SCAN = 4096
MAX_SYMBOLS_SCAN = 4096
MAX_STRINGS_SCAN = 4096


def _write_json(path, payload):
    with open(path, "w") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")


def _extract_inventory(prog):
    lang = prog.getLanguage()
    mem = prog.getMemory()
    blocks = list(mem.getBlocks())
    fm = prog.getFunctionManager()
    st = prog.getSymbolTable()
    ep = None
    try:
        ep_iter = st.getExternalEntryPointIterator()
        if ep_iter.hasNext():
            ep = int(ep_iter.next().getOffset())
    except Exception:
        ep = None
    return {
        "format": str(prog.getExecutableFormat() or "UNKNOWN"),
        "architecture": str(lang.getProcessor()),
        "endianness": "big" if lang.isBigEndian() else "little",
        "entry_point": ep if ep is not None else 0,
        "section_count": len(blocks),
        "function_count": int(fm.getFunctionCount()),
        "language_id": str(lang.getLanguageID()),
        "compiler_spec": str(prog.getCompilerSpec().getCompilerSpecID()),
    }


def _extract_sections(prog, offset, limit):
    blocks = list(prog.getMemory().getBlocks())
    items = []
    for idx, blk in enumerate(blocks):
        perms = ""
        if blk.isRead():
            perms += "R"
        if blk.isWrite():
            perms += "W"
        if blk.isExecute():
            perms += "X"
        items.append({
            "index": idx,
            "name": str(blk.getName()),
            "virtual_address": int(blk.getStart().getOffset()),
            "virtual_size": int(blk.getSize()),
            "permissions": perms or "-",
            "initialized": bool(blk.isInitialized()),
        })
    page = items[offset:offset + limit]
    return {
        "total": len(items),
        "offset": offset,
        "limit": limit,
        "next_offset": (offset + limit) if (offset + limit) < len(items) else None,
        "items": page,
    }


def _extract_imports_exports(prog, offset, limit):
    st = prog.getSymbolTable()
    by_lib = {}
    counts_by_lib = {}
    truncated_libs = []
    ext_iter = st.getExternalSymbols()
    while ext_iter.hasNext():
        sym = ext_iter.next()
        parent = sym.getParentNamespace()
        lib = str(parent.getName()) if parent is not None else "EXTERNAL"
        counts_by_lib[lib] = counts_by_lib.get(lib, 0) + 1
        funcs = by_lib.setdefault(lib, [])
        if len(funcs) < MAX_IMPORTS_PER_LIB:
            funcs.append(str(sym.getName()))
        elif lib not in truncated_libs:
            truncated_libs.append(lib)
    imports = [
        {
            "library": lib,
            "functions": funcs,
            "function_count": counts_by_lib[lib],
            "truncated": counts_by_lib[lib] > len(funcs),
        }
        for lib, funcs in sorted(by_lib.items())
    ]
    exports = []
    exports_truncated = False
    ep_iter = st.getExternalEntryPointIterator()
    while ep_iter.hasNext():
        addr = ep_iter.next()
        if len(exports) >= MAX_SYMBOLS_SCAN:
            exports_truncated = True
            break
        sym = st.getPrimarySymbol(addr)
        if sym is not None:
            exports.append({"name": str(sym.getName()), "rva": int(addr.getOffset())})
    return {
        "imports_total": len(imports),
        "exports_total": len(exports),
        "truncated_import_libraries": sorted(truncated_libs),
        "exports_truncated": exports_truncated,
        "offset": offset,
        "limit": limit,
        "imports_next_offset": (offset + limit) if (offset + limit) < len(imports) else None,
        "exports_next_offset": (offset + limit) if (offset + limit) < len(exports) else None,
        "imports": imports[offset:offset + limit],
        "exports": exports[offset:offset + limit],
    }


def _extract_symbols(prog, offset, limit):
    st = prog.getSymbolTable()
    items = []
    truncated = False
    it = st.getAllSymbols(True)
    while it.hasNext():
        sym = it.next()
        if len(items) >= MAX_SYMBOLS_SCAN:
            truncated = True
            break
        items.append({
            "name": str(sym.getName()),
            "value": int(sym.getAddress().getOffset()),
            "symbol_type": str(sym.getSymbolType()),
            "external": bool(sym.isExternal()),
        })
    return {
        "total": len(items),
        "truncated": truncated,
        "offset": offset,
        "limit": limit,
        "next_offset": (offset + limit) if (offset + limit) < len(items) else None,
        "items": items[offset:offset + limit],
    }


def _extract_strings(prog, offset, limit, min_len, substring):
    listing = prog.getListing()
    it = listing.getDefinedData(True)
    needle = substring.lower() if substring else None
    items = []
    truncated = False
    while it.hasNext():
        data = it.next()
        if not data.hasStringValue():
            continue
        val = str(data.getDefaultValueRepresentation() or "")
        if len(val) < min_len:
            continue
        if needle and needle not in val.lower():
            continue
        if len(items) >= MAX_STRINGS_SCAN:
            truncated = True
            break
        items.append({
            "address": int(data.getAddress().getOffset()),
            "byte_len": int(data.getLength()),
            "value": val[:256],
            "value_truncated": len(val) > 256,
        })
    return {
        "total_matched": len(items),
        "truncated": truncated,
        "offset": offset,
        "limit": limit,
        "next_offset": (offset + limit) if (offset + limit) < len(items) else None,
        "items": items[offset:offset + limit],
    }


def _extract_functions(prog, offset, limit):
    fm = prog.getFunctionManager()
    rm = prog.getReferenceManager()
    items = []
    truncated = False
    it = fm.getFunctions(True)
    while it.hasNext():
        fn = it.next()
        if len(items) >= MAX_FUNCTIONS_SCAN:
            truncated = True
            break
        entry = fn.getEntryPoint()
        body = fn.getBody()
        xref_count = 0
        try:
            ref_it = rm.getReferencesTo(entry)
            while ref_it.hasNext() and xref_count < 1000:
                ref_it.next()
                xref_count += 1
        except Exception:
            xref_count = 0
        items.append({
            "name": str(fn.getName()),
            "entry_address": int(entry.getOffset()),
            "body_size_bytes": int(body.getNumAddresses()) if body is not None else 0,
            "calling_convention": str(fn.getCallingConventionName() or "unknown"),
            "is_thunk": bool(fn.isThunk()),
            "is_external": bool(fn.isExternal()),
            "xref_to_count": xref_count,
        })
    return {
        "total": len(items),
        "truncated": truncated,
        "offset": offset,
        "limit": limit,
        "next_offset": (offset + limit) if (offset + limit) < len(items) else None,
        "items": items[offset:offset + limit],
    }


def run():
    args = list(getScriptArgs())
    if len(args) < 2:
        raise ValueError("Expected <query_plan.json> <output.json> arguments.")
    plan_path, out_path = args[0], args[1]
    with open(plan_path, "r") as fh:
        plan = json.load(fh)
    ops = [op for op in plan.get("queries", []) if op in ALLOWED_OPS]
    offset = max(0, int(plan.get("offset", 0)))
    limit = min(max(1, int(plan.get("limit", 50))), MAX_PAGE_LIMIT)
    min_len = max(3, int(plan.get("min_len", 4)))
    substring = plan.get("substring")

    results = {}
    unknowns = []
    for op in ops:
        if op == "inventory":
            results[op] = _extract_inventory(currentProgram)
        elif op == "sections":
            results[op] = _extract_sections(currentProgram, offset, limit)
        elif op == "imports_exports":
            res = _extract_imports_exports(currentProgram, offset, limit)
            for tlib in res.get("truncated_import_libraries") or []:
                unknowns.append("Ghidra imports list truncated at %d symbols for library %s." % (MAX_IMPORTS_PER_LIB, tlib))
            if res.get("exports_truncated"):
                unknowns.append("Ghidra exports list truncated at cap (%d)." % MAX_SYMBOLS_SCAN)
            results[op] = res
        elif op == "symbols":
            res = _extract_symbols(currentProgram, offset, limit)
            if res.get("truncated"):
                unknowns.append("Ghidra symbols output truncated at cap (%d)." % MAX_SYMBOLS_SCAN)
            results[op] = res
        elif op == "strings":
            res = _extract_strings(currentProgram, offset, limit, min_len, substring)
            if res.get("truncated"):
                unknowns.append("Ghidra defined strings truncated at cap (%d)." % MAX_STRINGS_SCAN)
            results[op] = res
        elif op == "functions":
            res = _extract_functions(currentProgram, offset, limit)
            if res.get("truncated"):
                unknowns.append("Ghidra function inventory truncated at cap (%d)." % MAX_FUNCTIONS_SCAN)
            results[op] = res

    ghidra_ver = "unknown"
    try:
        from ghidra.framework import Application
        ghidra_ver = str(Application.getApplicationVersion())
    except Exception:
        pass

    _write_json(out_path, {
        "schema": "tare.tools/ghidra-recon-export/1",
        "backend": "ghidra-headless",
        "ghidra_version": ghidra_ver,
        "target_sha256": plan.get("target_sha256"),
        "plan_nonce": plan.get("plan_nonce"),
        "read_only": True,
        "results": results,
        "unknowns": unknowns,
    })


if __name__ == "__main__":
    run()
