"""Strictly read-only offline structural binary format inspection, bounded typed queries, and 12-fixture qualification.

Covers the RCN-00/RCN-01/RCN-02/RCN-03 structural baseline inside `tare.tools.os` without introducing
a new runtime, scheduler, policy engine, or universal RE graph:
- Pure-Python structural PE (PE32/PE32+) and ELF (ELF32/ELF64) header/section/import/export/symbol
  parser + bounded printable string scanner (zero external dependencies, zero code execution, zero
  original-file mutation).
- 5 closed-catalog bounded typed JSON queries (`inventory`, `sections`, `imports_exports`, `strings`,
  `symbols`) with explicit pagination, byte bounds, and no arbitrary shell/Python fields (`RCN-03`).
- Sealed non-landing investigative closure (`relay.investigative_closure`, `COMPLETE | PARTIAL |
  UNSUPPORTED | FAILED | INCONCLUSIVE`) verifying pre/post SHA-256 immutability of every original (`RCN-00`).
- Deterministic 12-fixture self-contained qualification corpus across 4 strata (`valid_pe64`,
  `valid_elf64`, `truncated_or_stripped_partial`, `unsupported_or_corrupt`) with known oracles and
  optional read-only GNU binutils CLI baseline comparison (`RCN-02`).

Scope & safety: strictly defensive structural format inspection (release/dependency inventory,
truncation/format verification, symbol/string auditing). Never performs vulnerability discovery,
exploit generation, DRM circumvention, or binary patching/repacking.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time
from typing import Any

from . import investigative_closure as ic
from . import recon_canary
from . import recon_ghidra


QUERY_SCHEMA = 'tare.tools/recon-query-result/1'
QUALIFICATION_SCHEMA = 'tare.tools/recon-qualification/1'
PARSER_TOOL_NAME = 'tare.offline_recon'
PARSER_TOOL_VERSION = '1.1'

STRUCTURAL_DEFAULT_QUERIES = ('inventory', 'sections', 'imports_exports', 'strings', 'symbols')
QUERY_OPS = ('inventory', 'sections', 'imports_exports', 'strings', 'symbols', 'functions')
BACKENDS = ('structural', 'ghidra', 'auto')
MAX_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB read-only bound
DEFAULT_STRINGS_MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_STRINGS_SCAN_BYTES = 8 * 1024 * 1024
MAX_PAGE_LIMIT = 100
MAX_SECTION_PARSE = 256
MAX_IMPORTS_PARSE = 2048
MAX_SYMBOLS_PARSE = 4096

_PE_MACHINES = {
    0x014C: 'x86',
    0x8664: 'x86_64',
    0xAA64: 'arm64',
    0x01C0: 'arm',
    0x01C4: 'arm',
    0x5064: 'riscv64',
}

_ELF_MACHINES = {
    3: 'x86',
    40: 'arm',
    62: 'x86_64',
    183: 'arm64',
    243: 'riscv',
}

_ASCII_STR_RE = re.compile(rb'[\x20-\x7e]{4,}')


def _read_cstr(data: bytes, offset: int, *, max_len: int = 256) -> str | None:
    if offset < 0 or offset >= len(data):
        return None
    end = data.find(b'\x00', offset, min(len(data), offset + max_len))
    if end == -1:
        end = min(len(data), offset + max_len)
    raw = data[offset:end]
    return raw.decode('utf-8', errors='replace')


def _rva_to_offset(rva: int, sections: list[dict[str, Any]], file_size: int) -> int | None:
    if rva <= 0:
        return None
    for sec in sections:
        va = sec['virtual_address']
        span = max(sec['virtual_size'], sec['raw_size'])
        if va <= rva < va + span:
            rel = rva - va
            if rel < sec['raw_size']:
                off = sec['raw_offset'] + rel
                if 0 <= off < file_size:
                    return off
            return None
    return None


def _pe_section_perms(chars: int) -> str:
    flags = ''
    if chars & 0x40000000:
        flags += 'R'
    if chars & 0x80000000:
        flags += 'W'
    if chars & 0x20000000:
        flags += 'X'
    return flags or '-'


def _elf_section_perms(flags: int) -> str:
    out = 'R' if (flags & 0x2) else ''
    if flags & 0x1:
        out += 'W'
    if flags & 0x4:
        out += 'X'
    return out or '-'


def _parse_pe(data: bytes) -> dict[str, Any]:
    size = len(data)
    if size < 0x40 or data[:2] != b'MZ':
        return {'supported': False, 'reason': 'Not a PE binary (missing MZ header).'}
    e_lfanew = struct.unpack_from('<I', data, 0x3C)[0]
    if e_lfanew + 24 > size or data[e_lfanew:e_lfanew + 4] != b'PE\x00\x00':
        return {'supported': False, 'reason': 'Corrupt or truncated PE signature at e_lfanew.'}

    machine_id, num_sections, timestamp, ptr_symtab, num_symbols, opt_size, chars = struct.unpack_from(
        '<HHIIIHH', data, e_lfanew + 4
    )
    opt_off = e_lfanew + 24
    if opt_off + opt_size > size or opt_size < 24:
        return {'supported': False, 'reason': 'Truncated PE optional header.'}

    magic = struct.unpack_from('<H', data, opt_off)[0]
    if magic == 0x10B:
        fmt = 'PE32'
        is_pe64 = False
        dd_count_off = opt_off + 92
        dd_off = opt_off + 96
    elif magic == 0x20B:
        fmt = 'PE32+'
        is_pe64 = True
        dd_count_off = opt_off + 108
        dd_off = opt_off + 112
    else:
        return {'supported': False, 'reason': f'Unsupported PE optional header magic 0x{magic:x}.'}

    entry_rva = struct.unpack_from('<I', data, opt_off + 16)[0]
    unknowns: list[str] = []

    sec_off = opt_off + opt_size
    sections: list[dict[str, Any]] = []
    capped_sections = min(num_sections, MAX_SECTION_PARSE)
    if num_sections > MAX_SECTION_PARSE:
        unknowns.append(f'PE section count {num_sections} exceeds parser cap {MAX_SECTION_PARSE}.')
    for idx in range(capped_sections):
        off = sec_off + idx * 40
        if off + 40 > size:
            unknowns.append(f'PE section header #{idx} truncated past EOF ({size} B).')
            break
        raw_name, vsize, va, rsize, roff, _p1, _p2, _n1, _n2, schars = struct.unpack_from('<8sIIIIIIHHI', data, off)
        sname = raw_name.split(b'\x00', 1)[0].decode('utf-8', errors='replace')
        in_bounds = (rsize == 0) or (roff + rsize <= size)
        if not in_bounds:
            unknowns.append(f'Section {sname!r} raw span [{roff}, {roff + rsize}) exceeds file size {size} B.')
        sections.append({
            'index': idx,
            'name': sname,
            'virtual_address': va,
            'virtual_size': vsize,
            'raw_offset': roff,
            'raw_size': rsize,
            'permissions': _pe_section_perms(schars),
            'in_bounds': in_bounds,
            'header_offset': off,
        })

    # Data directories (exports = 0, imports = 1).
    num_dd = 0
    if dd_count_off + 4 <= opt_off + opt_size and dd_count_off + 4 <= size:
        num_dd = min(struct.unpack_from('<I', data, dd_count_off)[0], 16)

    imports: list[dict[str, Any]] = []
    exports: list[dict[str, Any]] = []
    if num_dd >= 2 and dd_off + 16 <= opt_off + opt_size:
        imp_rva, imp_size = struct.unpack_from('<II', data, dd_off + 8)
        if imp_rva and imp_size:
            imp_off = _rva_to_offset(imp_rva, sections, size)
            if imp_off is None:
                unknowns.append(f'PE import directory RVA 0x{imp_rva:x} could not be mapped inside file bounds.')
            else:
                cur = imp_off
                while cur + 20 <= size and len(imports) < MAX_IMPORTS_PARSE:
                    oft, _ts, _fwd, name_rva, ft = struct.unpack_from('<IIIII', data, cur)
                    if oft == 0 and name_rva == 0 and ft == 0:
                        break
                    cur += 20
                    name_off = _rva_to_offset(name_rva, sections, size)
                    dll_name = _read_cstr(data, name_off) if name_off is not None else None
                    if not dll_name:
                        unknowns.append(f'Unreadable import DLL name at RVA 0x{name_rva:x}.')
                        continue
                    thunk_rva = oft or ft
                    thunk_off = _rva_to_offset(thunk_rva, sections, size) if thunk_rva else None
                    funcs: list[str] = []
                    if thunk_rva and thunk_off is None:
                        unknowns.append(f'PE import thunk RVA 0x{thunk_rva:x} for {dll_name} could not be mapped inside file bounds.')
                    elif thunk_off is not None:
                        step = 8 if is_pe64 else 4
                        fmt_t = '<Q' if is_pe64 else '<I'
                        ord_flag = (1 << 63) if is_pe64 else (1 << 31)
                        tcur = thunk_off
                        bad_hint_seen = False
                        while tcur + step <= size and len(funcs) < 256:
                            val = struct.unpack_from(fmt_t, data, tcur)[0]
                            if val == 0:
                                break
                            tcur += step
                            if val & ord_flag:
                                funcs.append(f'ordinal#{val & 0xFFFF}')
                            else:
                                hint_off = _rva_to_offset(val & 0x7FFFFFFF, sections, size)
                                if hint_off is not None and hint_off + 2 < size:
                                    fn = _read_cstr(data, hint_off + 2)
                                    if fn:
                                        funcs.append(fn)
                                    elif not bad_hint_seen:
                                        unknowns.append(f'Unreadable import hint/name entry for {dll_name}.')
                                        bad_hint_seen = True
                                elif not bad_hint_seen:
                                    unknowns.append(f'Unmappable import hint/name RVA 0x{val & 0x7FFFFFFF:x} for {dll_name}.')
                                    bad_hint_seen = True
                        else:
                            if tcur + step <= size and struct.unpack_from(fmt_t, data, tcur)[0] != 0:
                                unknowns.append(f'Import function list for {dll_name} truncated at parser cap (256).')
                    imports.append({
                        'library': dll_name,
                        'functions': funcs,
                        'function_count': len(funcs),
                        'descriptor_offset': cur - 20,
                    })
                if len(imports) >= MAX_IMPORTS_PARSE and cur + 20 <= size:
                    oft2, _ts2, _fwd2, name_rva2, ft2 = struct.unpack_from('<IIIII', data, cur)
                    if not (oft2 == 0 and name_rva2 == 0 and ft2 == 0):
                        unknowns.append(f'PE import descriptors truncated at parser cap ({MAX_IMPORTS_PARSE}).')

    if num_dd >= 1 and dd_off + 8 <= opt_off + opt_size:
        exp_rva, exp_size = struct.unpack_from('<II', data, dd_off)
        if exp_rva and exp_size:
            exp_off = _rva_to_offset(exp_rva, sections, size)
            if exp_off is None or exp_off + 40 > size:
                unknowns.append(f'PE export directory RVA 0x{exp_rva:x} truncated or unmappable.')
            else:
                _c, _ts, _maj, _min, _nrva, _base, _nfuncs, nnames, _af, anames, _ao = struct.unpack_from(
                    '<IIHHIIIIIII', data, exp_off
                )
                names_off = _rva_to_offset(anames, sections, size) if anames else None
                if names_off is not None:
                    if nnames > MAX_IMPORTS_PARSE:
                        unknowns.append(f'PE export name count {nnames} exceeds parser cap {MAX_IMPORTS_PARSE}.')
                    for i in range(min(nnames, MAX_IMPORTS_PARSE)):
                        if names_off + (i + 1) * 4 > size:
                            break
                        fn_rva = struct.unpack_from('<I', data, names_off + i * 4)[0]
                        fn_off = _rva_to_offset(fn_rva, sections, size)
                        fn = _read_cstr(data, fn_off) if fn_off is not None else None
                        if fn:
                            exports.append({'name': fn, 'rva': fn_rva, 'file_offset': fn_off})

    # COFF symbol table (when present; most release PEs are stripped).
    symbols: list[dict[str, Any]] = []
    stripped = (ptr_symtab == 0 or num_symbols == 0)
    if not stripped:
        strtab_off = ptr_symtab + num_symbols * 18
        if strtab_off + 4 > size:
            unknowns.append(f'COFF symbol table at 0x{ptr_symtab:x} ({num_symbols} entries) truncated past EOF.')
        else:
            if num_symbols > MAX_SYMBOLS_PARSE:
                unknowns.append(f'COFF symbol count {num_symbols} exceeds parser cap {MAX_SYMBOLS_PARSE}.')
            idx = 0
            while idx < min(num_symbols, MAX_SYMBOLS_PARSE):
                soff = ptr_symtab + idx * 18
                if soff + 18 > size:
                    break
                raw_n, val, sec_num, _stype, sclass, aux = struct.unpack_from('<8sIhHBB', data, soff)
                if raw_n[:4] == b'\x00\x00\x00\x00':
                    st_idx = struct.unpack_from('<I', raw_n, 4)[0]
                    sym_name = _read_cstr(data, strtab_off + st_idx) or ''
                else:
                    sym_name = raw_n.split(b'\x00', 1)[0].decode('utf-8', errors='replace')
                if sym_name:
                    symbols.append({
                        'name': sym_name,
                        'value': val,
                        'section_index': sec_num,
                        'storage_class': sclass,
                        'file_offset': soff,
                    })
                idx += 1 + aux

    return {
        'supported': True,
        'format': fmt,
        'architecture': _PE_MACHINES.get(machine_id, f'unknown(0x{machine_id:x})'),
        'endianness': 'little',
        'entry_point': entry_rva,
        'is_dll': bool(chars & 0x2000),
        'timestamp_utc_epoch': timestamp,
        'header_offset': e_lfanew,
        'sections': sections,
        'imports': imports,
        'exports': exports,
        'symbols': symbols,
        'stripped': stripped,
        'unknowns': unknowns,
    }


def _parse_elf(data: bytes) -> dict[str, Any]:
    size = len(data)
    if size < 52 or data[:4] != b'\x7fELF':
        return {'supported': False, 'reason': 'Not an ELF binary (missing ELF magic).'}
    ei_class = data[4]
    ei_data = data[5]
    if ei_class not in (1, 2) or ei_data not in (1, 2):
        return {'supported': False, 'reason': f'Unsupported ELF class={ei_class} data={ei_data}.'}
    is_64 = (ei_class == 2)
    end = '<' if ei_data == 1 else '>'
    if is_64 and size < 64:
        return {'supported': False, 'reason': 'Truncated ELF64 header.'}

    if is_64:
        e_type, e_machine, _ver, e_entry, _phoff, e_shoff, _flags, _ehsz, _phesz, _phnum, e_shentsize, e_shnum, e_shstrndx = (
            struct.unpack_from(end + 'HHIQQQIHHHHHH', data, 16)
        )
    else:
        e_type, e_machine, _ver, e_entry, _phoff, e_shoff, _flags, _ehsz, _phesz, _phnum, e_shentsize, e_shnum, e_shstrndx = (
            struct.unpack_from(end + 'HHIIIIIHHHHHH', data, 16)
        )

    unknowns: list[str] = []
    raw_secs: list[dict[str, Any]] = []
    if not e_shoff or not e_shnum or not e_shentsize:
        unknowns.append(
            'ELF has no section header table (e_shoff=0 or e_shnum=0); '
            'program-header-only structures (such as PT_DYNAMIC) are not parsed by structural baseline.'
        )
    else:
        min_sh = 64 if is_64 else 40
        if e_shentsize < min_sh:
            unknowns.append(f'ELF section header entry size {e_shentsize} < {min_sh}.')
        else:
            if e_shnum > MAX_SECTION_PARSE:
                unknowns.append(f'ELF section count {e_shnum} exceeds parser cap {MAX_SECTION_PARSE}.')
            for idx in range(min(e_shnum, MAX_SECTION_PARSE)):
                off = e_shoff + idx * e_shentsize
                if off + min_sh > size:
                    unknowns.append(f'ELF section header #{idx} truncated past EOF ({size} B).')
                    break
                if is_64:
                    sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, _info, _align, sh_entsize = (
                        struct.unpack_from(end + 'IIQQQQIIQQ', data, off)
                    )
                else:
                    sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, _info, _align, sh_entsize = (
                        struct.unpack_from(end + 'IIIIIIIIII', data, off)
                    )
                in_bounds = (sh_type == 8 or sh_size == 0) or (sh_offset + sh_size <= size)
                if not in_bounds:
                    unknowns.append(f'ELF section #{idx} span [{sh_offset}, {sh_offset + sh_size}) exceeds file size {size} B.')
                raw_secs.append({
                    'index': idx,
                    'sh_name': sh_name,
                    'sh_type': sh_type,
                    'sh_flags': sh_flags,
                    'virtual_address': sh_addr,
                    'virtual_size': sh_size,
                    'raw_offset': sh_offset,
                    'raw_size': 0 if sh_type == 8 else sh_size,
                    'sh_link': sh_link,
                    'sh_entsize': sh_entsize,
                    'permissions': _elf_section_perms(sh_flags),
                    'in_bounds': in_bounds,
                    'header_offset': off,
                })

    shstr_base = None
    if 0 <= e_shstrndx < len(raw_secs) and raw_secs[e_shstrndx]['in_bounds']:
        shstr_base = raw_secs[e_shstrndx]['raw_offset']

    sections: list[dict[str, Any]] = []
    for sec in raw_secs:
        name = _read_cstr(data, shstr_base + sec['sh_name']) if shstr_base is not None else f'sec_{sec["index"]}'
        sec['name'] = name or f'sec_{sec["index"]}'
        sections.append({
            k: sec[k] for k in (
                'index', 'name', 'virtual_address', 'virtual_size', 'raw_offset', 'raw_size',
                'permissions', 'in_bounds', 'header_offset'
            )
        })

    # Dynamic DT_NEEDED libraries from SHT_DYNAMIC (6).
    imports: list[dict[str, Any]] = []
    min_dyn_ent = 16 if is_64 else 8
    for sec in raw_secs:
        if sec['sh_type'] != 6 or not sec['in_bounds']:
            continue
        str_idx = sec['sh_link']
        if not (0 <= str_idx < len(raw_secs)) or not raw_secs[str_idx]['in_bounds']:
            continue
        if sec['sh_entsize'] < min_dyn_ent:
            unknowns.append(f'ELF dynamic section #{sec["index"]} has malformed sh_entsize={sec["sh_entsize"]} < {min_dyn_ent}.')
            continue
        dynstr_off = raw_secs[str_idx]['raw_offset']
        ent_sz = sec['sh_entsize']
        ent_fmt = end + ('QQ' if is_64 else 'II')
        cur = sec['raw_offset']
        limit_end = min(size, sec['raw_offset'] + sec['raw_size'])
        while cur + min_dyn_ent <= limit_end and cur + ent_sz <= limit_end and len(imports) < MAX_IMPORTS_PARSE:
            d_tag, d_val = struct.unpack_from(ent_fmt, data, cur)
            if d_tag == 0:
                break
            if d_tag == 1:  # DT_NEEDED
                lib = _read_cstr(data, dynstr_off + d_val)
                if lib:
                    imports.append({'library': lib, 'functions': [], 'function_count': 0, 'descriptor_offset': cur})
            cur += ent_sz
        else:
            if len(imports) >= MAX_IMPORTS_PARSE and cur + min_dyn_ent <= limit_end:
                d_tag, _ = struct.unpack_from(ent_fmt, data, cur)
                if d_tag != 0:
                    unknowns.append(f'ELF DT_NEEDED imports truncated at parser cap ({MAX_IMPORTS_PARSE}).')

    # Symbols from SHT_SYMTAB (2) and SHT_DYNSYM (11).
    symbols: list[dict[str, Any]] = []
    exports: list[dict[str, Any]] = []
    has_symtab = False
    min_sym_ent = 24 if is_64 else 16
    sym_cap_reported = False
    for sec in raw_secs:
        if sec['sh_type'] not in (2, 11) or not sec['in_bounds']:
            continue
        if sec['sh_type'] == 2:
            has_symtab = True
        str_idx = sec['sh_link']
        if not (0 <= str_idx < len(raw_secs)) or not raw_secs[str_idx]['in_bounds']:
            continue
        if sec['sh_entsize'] < min_sym_ent:
            unknowns.append(f'ELF symbol section #{sec["index"]} has malformed sh_entsize={sec["sh_entsize"]} < {min_sym_ent}.')
            continue
        str_off = raw_secs[str_idx]['raw_offset']
        ent_sz = sec['sh_entsize']
        cur = sec['raw_offset']
        limit_end = min(size, sec['raw_offset'] + sec['raw_size'])
        while cur + min_sym_ent <= limit_end and cur + ent_sz <= limit_end:
            if is_64:
                st_name, st_info, _other, st_shndx, st_value, st_size = struct.unpack_from(end + 'IBBHQQ', data, cur)
            else:
                st_name, st_value, st_size, st_info, _other, st_shndx = struct.unpack_from(end + 'IIIBBH', data, cur)
            if st_name:
                sname = _read_cstr(data, str_off + st_name)
                if sname:
                    if len(symbols) >= MAX_SYMBOLS_PARSE:
                        if not sym_cap_reported:
                            unknowns.append(f'ELF symbol table truncated at parser cap ({MAX_SYMBOLS_PARSE}).')
                            sym_cap_reported = True
                        break
                    bind = (st_info >> 4) & 0xF
                    rec = {
                        'name': sname,
                        'value': st_value,
                        'size': st_size,
                        'section_index': st_shndx,
                        'binding': {0: 'LOCAL', 1: 'GLOBAL', 2: 'WEAK'}.get(bind, str(bind)),
                        'table': 'symtab' if sec['sh_type'] == 2 else 'dynsym',
                        'file_offset': cur,
                    }
                    symbols.append(rec)
                    if sec['sh_type'] == 11 and st_shndx != 0 and bind in (1, 2):
                        exports.append({'name': sname, 'rva': st_value, 'file_offset': cur})
            cur += ent_sz

    return {
        'supported': True,
        'format': 'ELF64' if is_64 else 'ELF32',
        'architecture': _ELF_MACHINES.get(e_machine, f'unknown({e_machine})'),
        'endianness': 'little' if ei_data == 1 else 'big',
        'entry_point': e_entry,
        'is_dll': e_type == 3,
        'header_offset': 0,
        'sections': sections,
        'imports': imports,
        'exports': exports,
        'symbols': symbols,
        'stripped': not has_symtab,
        'unknowns': unknowns,
    }


def parse_binary_bytes(data: bytes) -> dict[str, Any]:
    """Identify and structurally parse PE32/PE32+ or ELF32/ELF64 bytes without executing anything."""
    if len(data) >= 4 and data[:4] == b'\x7fELF':
        return _parse_elf(data)
    if len(data) >= 2 and data[:2] == b'MZ':
        return _parse_pe(data)
    magic_hex = data[:4].hex() if data else ''
    return {
        'supported': False,
        'format': 'UNSUPPORTED',
        'reason': f'Unsupported binary container format (magic=0x{magic_hex or "empty"}; supported: PE32/PE32+, ELF32/ELF64).',
    }


def _scan_strings(
    data: bytes,
    *,
    min_len: int = 4,
    offset: int = 0,
    limit: int = 50,
    substring: str | None = None,
    max_scan_bytes: int = DEFAULT_STRINGS_MAX_SCAN_BYTES,
) -> dict[str, Any]:
    bounded_max = min(max(1024, max_scan_bytes), MAX_STRINGS_SCAN_BYTES)
    scan_slice = data[:bounded_max]
    truncated = len(data) > bounded_max
    unscanned_bytes = max(0, len(data) - bounded_max)
    pat = re.compile(rb'[\x20-\x7e]{' + str(max(3, min_len)).encode('ascii') + rb',}')
    needle = substring.casefold() if substring else None

    matches: list[dict[str, Any]] = []
    for m in pat.finditer(scan_slice):
        val = m.group(0).decode('ascii', errors='replace')
        if needle and needle not in val.casefold():
            continue
        matches.append({
            'file_offset': m.start(),
            'byte_len': m.end() - m.start(),
            'encoding': 'ascii',
            'value': val[:256],
            'value_truncated': len(val) > 256,
        })
    page_limit = min(max(1, limit), MAX_PAGE_LIMIT)
    page_off = max(0, offset)
    page = matches[page_off:page_off + page_limit]
    return {
        'total_matched': len(matches),
        'offset': page_off,
        'limit': page_limit,
        'next_offset': (page_off + page_limit) if (page_off + page_limit) < len(matches) else None,
        'scanned_bytes': len(scan_slice),
        'truncated': truncated,
        'unscanned_bytes': unscanned_bytes,
        'items': page,
    }


def _cli_baseline_probe(target: Path, fmt: str) -> dict[str, Any] | None:
    """Optional read-only GNU binutils CLI baseline (`objdump -f` / `readelf -h`), shell=False, bounded timeout."""
    tool = 'readelf' if fmt.startswith('ELF') and shutil.which('readelf') else (
        'objdump' if shutil.which('objdump') else None
    )
    if not tool:
        return None
    argv = [tool, '-h', '--', str(target)] if tool == 'readelf' else [tool, '-f', '--', str(target)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10, shell=False, check=False)
        return {
            'tool': tool,
            'argv': argv[:3],  # omit full target path in summary
            'ok': proc.returncode == 0,
            'returncode': proc.returncode,
            'stdout_excerpt': (proc.stdout or '')[:1200],
            'stderr_excerpt': (proc.stderr or '')[:400],
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'tool': tool, 'ok': False, 'returncode': None, 'error': str(exc)[:200]}


def _run_typed_query_parsed(
    orig: dict[str, Any],
    data: bytes | None,
    parsed: dict[str, Any] | None,
    op: str,
    *,
    offset: int = 0,
    limit: int = 50,
    min_len: int = 4,
    substring: str | None = None,
    max_scan_bytes: int = DEFAULT_STRINGS_MAX_SCAN_BYTES,
) -> dict[str, Any]:
    if orig['size_bytes'] > MAX_FILE_BYTES or data is None or parsed is None:
        return {
            'schema': QUERY_SCHEMA,
            'op': op,
            'status': 'UNSUPPORTED',
            'authority_granted': False,
            'artifact': orig,
            'unsupported_reason': f'File size {orig["size_bytes"]} B exceeds {MAX_FILE_BYTES} B offline recon bound.',
            'unknowns': ['File was not loaded due to offline size bound.'],
            'result': None,
        }

    if not parsed.get('supported'):
        return {
            'schema': QUERY_SCHEMA,
            'op': op,
            'status': 'UNSUPPORTED',
            'authority_granted': False,
            'artifact': orig,
            'unsupported_reason': parsed.get('reason'),
            'unknowns': [parsed.get('reason') or 'Unsupported format.'],
            'result': None,
        }

    page_limit = min(max(1, limit), MAX_PAGE_LIMIT)
    page_off = max(0, offset)
    unknowns = list(parsed.get('unknowns') or ())
    status = 'PARTIAL' if unknowns else 'COMPLETE'

    if op == 'inventory':
        res = {
            'format': parsed['format'],
            'architecture': parsed['architecture'],
            'endianness': parsed['endianness'],
            'entry_point': parsed['entry_point'],
            'is_shared_or_dll': parsed['is_dll'],
            'file_size_bytes': orig['size_bytes'],
            'section_count': len(parsed['sections']),
            'import_library_count': len(parsed['imports']),
            'export_count': len(parsed['exports']),
            'symbol_count': len(parsed['symbols']),
            'stripped': parsed['stripped'],
            'header_offset': parsed['header_offset'],
        }
    elif op == 'sections':
        items = parsed['sections']
        res = {
            'total': len(items),
            'offset': page_off,
            'limit': page_limit,
            'next_offset': (page_off + page_limit) if (page_off + page_limit) < len(items) else None,
            'items': items[page_off:page_off + page_limit],
        }
    elif op == 'imports_exports':
        imps = parsed['imports']
        exps = parsed['exports']
        res = {
            'imports_total': len(imps),
            'exports_total': len(exps),
            'offset': page_off,
            'limit': page_limit,
            'imports_next_offset': (page_off + page_limit) if (page_off + page_limit) < len(imps) else None,
            'exports_next_offset': (page_off + page_limit) if (page_off + page_limit) < len(exps) else None,
            'imports': imps[page_off:page_off + page_limit],
            'exports': exps[page_off:page_off + page_limit],
        }
    elif op == 'strings':
        res = _scan_strings(
            data, min_len=min_len, offset=page_off, limit=page_limit,
            substring=substring, max_scan_bytes=max_scan_bytes,
        )
        if res['truncated']:
            unknowns.append(f"String scan stopped at {res['scanned_bytes']} B; {res['unscanned_bytes']} B unscanned.")
            status = 'PARTIAL'
    elif op == 'symbols':
        syms = parsed['symbols']
        if parsed['stripped']:
            if not syms:
                unknowns.append('Binary is stripped (no symbol table present); symbols query returned partial/empty view.')
            else:
                unknowns.append('Binary is stripped (no .symtab present); symbols query includes dynamic symbols (.dynsym) only.')
            status = 'PARTIAL'
        res = {
            'stripped': parsed['stripped'],
            'total': len(syms),
            'offset': page_off,
            'limit': page_limit,
            'next_offset': (page_off + page_limit) if (page_off + page_limit) < len(syms) else None,
            'items': syms[page_off:page_off + page_limit],
        }
    else:  # functions (structural fallback is always honest PARTIAL — full CFG/function recovery needs Ghidra)
        unknowns.append(
            'Pure-Python structural parser cannot recover stripped function boundaries or CFGs; '
            'use --backend ghidra with an installed Ghidra headless runtime for full function inventory.'
        )
        status = 'PARTIAL'
        code_sec_indices = {
            s['index'] + (1 if parsed['format'].startswith('PE') else 0)
            for s in parsed['sections'] if 'X' in s['permissions']
        }
        fn_candidates = [
            {
                'name': sym['name'],
                'entry_address': sym['value'],
                'section_index': sym['section_index'],
                'source': 'symbol_table_only',
            }
            for sym in parsed['symbols']
            if sym.get('section_index') in code_sec_indices
        ]
        res = {
            'backend': 'structural-python',
            'full_function_recovery': False,
            'stripped': parsed['stripped'],
            'total': len(fn_candidates),
            'offset': page_off,
            'limit': page_limit,
            'next_offset': (page_off + page_limit) if (page_off + page_limit) < len(fn_candidates) else None,
            'items': fn_candidates[page_off:page_off + page_limit],
        }

    return {
        'schema': QUERY_SCHEMA,
        'op': op,
        'status': status,
        'authority_granted': False,
        'artifact': orig,
        'unsupported_reason': None,
        'unknowns': unknowns,
        'result': res,
    }


def run_typed_query(
    target_path: str | Path,
    op: str,
    *,
    offset: int = 0,
    limit: int = 50,
    min_len: int = 4,
    substring: str | None = None,
    max_scan_bytes: int = DEFAULT_STRINGS_MAX_SCAN_BYTES,
) -> dict[str, Any]:
    """Execute one bounded, deterministic typed JSON recon query (`RCN-03`) with zero shell/Python injection."""
    if op not in QUERY_OPS:
        raise ValueError(f'Unknown typed recon query {op!r}; allowed: {QUERY_OPS}.')
    originals = ic.snapshot_originals([target_path])
    orig = originals[0]
    if orig['size_bytes'] > MAX_FILE_BYTES:
        return _run_typed_query_parsed(orig, None, None, op, offset=offset, limit=limit,
                                       min_len=min_len, substring=substring, max_scan_bytes=max_scan_bytes)
    data = Path(orig['path']).read_bytes()
    parsed = parse_binary_bytes(data)
    return _run_typed_query_parsed(orig, data, parsed, op, offset=offset, limit=limit,
                                   min_len=min_len, substring=substring, max_scan_bytes=max_scan_bytes)


def detect_local_backends(*, ghidra_home: str | Path | None = None) -> dict[str, Any]:
    """Report real local recon backend availability and inert skill snapshot provenance (read-only)."""
    ghidra = recon_ghidra.detect_ghidra_backend(ghidra_home=ghidra_home)
    return {
        'schema': 'tare.tools/recon-backends/1',
        'authority_granted': False,
        'structural_python': {
            'available': True,
            'tool': PARSER_TOOL_NAME,
            'version': PARSER_TOOL_VERSION,
            'supported_formats': ['PE32', 'PE32+', 'ELF32', 'ELF64'],
            'supported_queries': list(STRUCTURAL_DEFAULT_QUERIES),
            'partial_queries': ['functions'],
        },
        'ghidra_headless': ghidra,
        'cli_baseline_tools_on_path': [t for t in ('objdump', 'readelf', 'nm', 'strings') if shutil.which(t)],
        'skill_snapshot': recon_canary.recon_skill_snapshot(),
    }


def project_report_via_specgraph(
    report_path: str | Path,
    *,
    max_bytes: int = 8192,
    expected_closure_sha256: str | None = None,
) -> dict[str, Any]:
    """Project a sealed investigative closure `report.json` through `specgraph.recon_evidence` (`RCN-03`)."""
    rp = Path(report_path).resolve()
    ic._no_links(rp)
    if not rp.is_file():
        raise ValueError(f'Closure report file not found: {rp}')
    try:
        from specgraph.recon_evidence import project_recon_observation
    except ImportError as exc:
        raise ValueError(
            'SpecGraph RCN-03 projection requires specgraph.recon_evidence (install/update tare.tools.specgraph).'
        ) from exc
    raw_bytes = rp.read_bytes()
    return project_recon_observation(
        raw_bytes,
        max_bytes=max_bytes,
        expected_closure_sha256=expected_closure_sha256,
    )


def run_offline_recon(
    target_path: str | Path,
    custody_dir: str | Path,
    *,
    queries: list[str] | tuple[str, ...] | None = None,
    objective: str | None = None,
    allow_cli_baseline: bool = True,
    strings_filter: str | None = None,
    strings_max_scan_bytes: int = DEFAULT_STRINGS_MAX_SCAN_BYTES,
    backend: str = 'structural',
    ghidra_home: str | Path | None = None,
    ghidra_timeout_seconds: int = recon_ghidra.DEFAULT_GHIDRA_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute a complete read-only offline recon investigation and seal `report.json` + `dossier.md` (`RCN-00` / `RCN-01`)."""
    if backend not in BACKENDS:
        raise ValueError(f'Unknown recon backend {backend!r}; allowed: {BACKENDS}.')
    started = time.monotonic()
    originals = ic.snapshot_originals([target_path])
    orig = originals[0]
    custody = ic.validate_custody_dir(custody_dir, originals)

    effective_backend = backend
    if backend == 'auto':
        probe = recon_ghidra.detect_ghidra_backend(ghidra_home=ghidra_home)
        effective_backend = 'ghidra' if probe['available'] else 'structural'

    default_ops = QUERY_OPS if effective_backend == 'ghidra' else STRUCTURAL_DEFAULT_QUERIES
    selected_ops = list(dict.fromkeys(queries or default_ops))
    for op in selected_ops:
        if op not in QUERY_OPS:
            raise ValueError(f'Unknown query operation {op!r}; allowed: {QUERY_OPS}.')

    if effective_backend == 'ghidra':
        g_run = recon_ghidra.run_ghidra_headless_queries(
            orig['path'],
            custody,
            queries=selected_ops,
            ghidra_home=ghidra_home,
            substring=strings_filter,
            timeout_seconds=ghidra_timeout_seconds,
        )
        derived_artifacts: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        unknowns = list(g_run.get('unknowns') or ())
        limitations = [
            'Offline headless Ghidra inspection only (read-only original, no dynamic execution, no binary patching).',
        ]
        if g_run.get('plan_path') and g_run.get('plan_sha256'):
            derived_artifacts.append({
                'id': 'ghidra-query-plan',
                'kind': 'ghidra_query_plan',
                'path': g_run['plan_path'],
                'sha256': g_run['plan_sha256'],
            })
        if g_run.get('export_path') and g_run.get('export_sha256'):
            derived_artifacts.append({
                'id': 'ghidra-export',
                'kind': 'ghidra_export',
                'path': g_run['export_path'],
                'sha256': g_run['export_sha256'],
            })
        exp = g_run.get('export') or {}
        res_map = exp.get('results') if isinstance(exp, dict) else {}
        g_ver = str(g_run.get('ghidra_version') or 'unknown')
        if isinstance(res_map, dict):
            for op in selected_ops:
                if op not in res_map:
                    continue
                q_payload = {
                    'schema': QUERY_SCHEMA,
                    'op': op,
                    'status': g_run['status'],
                    'authority_granted': False,
                    'artifact': orig,
                    'unsupported_reason': None,
                    'unknowns': unknowns,
                    'result': res_map[op],
                }
                q_path = custody / 'queries' / f'{op}.json'
                q_sha = ic._atomic_write_text(q_path, json.dumps(q_payload, indent=2, ensure_ascii=False) + '\n')
                derived_artifacts.append({
                    'id': f'query-{op}',
                    'kind': 'typed_query_result',
                    'path': str(q_path),
                    'sha256': q_sha,
                })
                op_res = res_map[op] if isinstance(res_map[op], dict) else {}
                if op == 'inventory':
                    summary = (
                        f"{op_res.get('format')} {op_res.get('architecture')} ({op_res.get('endianness')}-endian, "
                        f"sections={op_res.get('section_count')}, functions={op_res.get('function_count')})"
                    )
                elif op == 'functions':
                    sample_fns = [f['name'] for f in (op_res.get('items') or ())[:6] if isinstance(f, dict)]
                    summary = f"{op_res.get('total', 0)} function(s)" + (f": {', '.join(sample_fns)}" if sample_fns else '')
                else:
                    summary = f"Ghidra headless {op} query result recorded in queries/{op}.json"
                observations.append({
                    'kind': op,
                    'artifact_id': orig['artifact_id'],
                    'sha256': orig['sha256'],
                    'observed_bytes_only': True,
                    'tool_name': 'ghidra.analyzeHeadless',
                    'tool_version': g_ver,
                    'summary': summary,
                    'evidence_ref': {'query_artifact': f'queries/{op}.json'},
                })
        next_actions = (
            ['Install Ghidra headless (set GHIDRA_INSTALL_DIR or --ghidra-home) or run with --backend structural.']
            if g_run['status'] == 'UNSUPPORTED'
            else ['Review dossier.md and derived Ghidra query JSON artifacts; keep hypotheses isolated from observed facts.']
        )
        elapsed = round(time.monotonic() - started, 4)
        return ic.seal_investigation(
            custody_dir=custody,
            profile='offline-binary-recon-ghidra-v1',
            objective=objective or f'Offline Ghidra headless binary inspection of {orig["name"]}',
            originals=originals,
            status=g_run['status'],
            observations=observations,
            unknowns=list(dict.fromkeys(unknowns)),
            limitations=limitations,
            next_actions=next_actions,
            transitive_effects=g_run.get('transitive_effects') or (),
            derived_artifacts=derived_artifacts,
            cost_and_usage={'model_calls': 0, 'known_cost_by_currency': {}, 'wall_seconds': elapsed},
            unsupported_reason=g_run.get('unsupported_reason'),
            timeout=bool(g_run.get('timeout')),
        )

    transitive_effects: list[dict[str, Any]] = [
        {'effect': 'read_original', 'path': orig['path'], 'read_only': True},
        {'effect': 'write_custody_artifacts', 'path': str(custody), 'confined_outside_origin': True},
    ]

    observations = []
    unknowns = []
    limitations = [
        'Structural offline container inspection only (no dynamic execution, no decompilation, no binary patching).',
    ]
    next_actions = []
    derived_artifacts = []
    unsupported_reason: str | None = None
    any_partial = False
    detected_format: str | None = None

    data = Path(orig['path']).read_bytes() if orig['size_bytes'] <= MAX_FILE_BYTES else None
    parsed = parse_binary_bytes(data) if data is not None else None

    for op in selected_ops:
        qres = _run_typed_query_parsed(
            orig, data, parsed, op, substring=strings_filter, max_scan_bytes=strings_max_scan_bytes,
        )
        q_path = custody / 'queries' / f'{op}.json'
        q_sha = ic._atomic_write_text(q_path, json.dumps(qres, indent=2, ensure_ascii=False) + '\n')
        derived_artifacts.append({
            'id': f'query-{op}',
            'kind': 'typed_query_result',
            'path': str(q_path),
            'sha256': q_sha,
        })
        if qres['status'] == 'UNSUPPORTED':
            unsupported_reason = qres.get('unsupported_reason') or 'Unsupported binary format.'
            unknowns.extend(qres.get('unknowns') or ())
            break
        if qres['status'] == 'PARTIAL':
            any_partial = True
        unknowns.extend(qres.get('unknowns') or ())
        res = qres['result'] or {}
        if op == 'inventory':
            detected_format = res.get('format')
            hdr_off = int(res.get('header_offset') or 0)
            hdr_len = min(64, max(0, orig['size_bytes'] - hdr_off))
            observations.append({
                'kind': 'inventory',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': (
                    f"{res['format']} {res['architecture']} ({res['endianness']}-endian, "
                    f"entry=0x{res['entry_point']:x}, sections={res['section_count']}, "
                    f"imports={res['import_library_count']}, exports={res['export_count']}, "
                    f"symbols={res['symbol_count']}, stripped={res['stripped']})"
                ),
                'evidence_ref': {'file_offset': hdr_off, 'byte_len': hdr_len},
            })
        elif op == 'sections':
            sec_names = [s['name'] for s in res.get('items') or ()]
            rwx = [s['name'] for s in res.get('items') or () if 'W' in s['permissions'] and 'X' in s['permissions']]
            oob = [s['name'] for s in res.get('items') or () if not s['in_bounds']]
            observations.append({
                'kind': 'sections',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': f"{res['total']} section(s): {', '.join(sec_names[:8])}"
                           + (f'; RWX={rwx}' if rwx else '') + (f'; out_of_bounds={oob}' if oob else ''),
                'evidence_ref': {'query_artifact': f'queries/{op}.json', 'section_count': res['total']},
            })
        elif op == 'imports_exports':
            libs = [i['library'] for i in res.get('imports') or ()]
            observations.append({
                'kind': 'imports_exports',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': f"{res['imports_total']} imported library(ies) ({', '.join(libs[:8]) or 'none'}), "
                           f"{res['exports_total']} export(s)",
                'evidence_ref': {'query_artifact': f'queries/{op}.json', 'imports_total': res['imports_total'],
                                 'exports_total': res['exports_total']},
            })
        elif op == 'strings':
            sample = [it['value'][:40] for it in (res.get('items') or ())[:5]]
            first = (res.get('items') or [None])[0]
            ref = (
                {'file_offset': first['file_offset'], 'byte_len': first['byte_len']}
                if first else {'query_artifact': f'queries/{op}.json', 'scanned_bytes': res.get('scanned_bytes', 0)}
            )
            observations.append({
                'kind': 'strings',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': f"{res['total_matched']} printable string(s) in {res['scanned_bytes']} B"
                           + (f' (sample: {sample})' if sample else ''),
                'evidence_ref': ref,
            })
        elif op == 'symbols':
            sample = [s['name'] for s in (res.get('items') or ())[:6]]
            observations.append({
                'kind': 'symbols',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': f"{res['total']} symbol(s) (stripped={res['stripped']})"
                           + (f": {', '.join(sample)}" if sample else ''),
                'evidence_ref': {'query_artifact': f'queries/{op}.json', 'total': res['total']},
            })
        elif op == 'functions':
            sample = [f['name'] for f in (res.get('items') or ())[:6]]
            observations.append({
                'kind': 'functions',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'tool_version': PARSER_TOOL_VERSION,
                'summary': f"{res['total']} symbol-table function candidate(s) (full_function_recovery=False)"
                           + (f": {', '.join(sample)}" if sample else ''),
                'evidence_ref': {'query_artifact': f'queries/{op}.json', 'total': res['total']},
            })

    if allow_cli_baseline and detected_format and not unsupported_reason:
        cli_obs = _cli_baseline_probe(Path(orig['path']), detected_format)
        if cli_obs is not None:
            transitive_effects.append({'effect': 'subprocess_cli_baseline', 'tool': cli_obs['tool'], 'read_only': True})
            cli_path = custody / 'queries' / 'cli_baseline.json'
            cli_sha = ic._atomic_write_text(cli_path, json.dumps(cli_obs, indent=2, ensure_ascii=False) + '\n')
            derived_artifacts.append({
                'id': 'cli-baseline',
                'kind': 'cli_baseline_output',
                'path': str(cli_path),
                'sha256': cli_sha,
            })

    dedup_unknowns = list(dict.fromkeys(unknowns))
    if unsupported_reason:
        status = 'UNSUPPORTED'
        next_actions.append('Verify target container format or route to a specialized profile that supports it.')
    elif any_partial or dedup_unknowns:
        status = 'PARTIAL'
        next_actions.append('Inspect recorded unknowns and derived query JSON artifacts before drawing conclusions.')
    else:
        status = 'COMPLETE'
        next_actions.append('Review dossier.md and derived query JSON artifacts; escalate to a Ghidra profile only if deeper CFG/decompilation is required.')

    elapsed = round(time.monotonic() - started, 4)
    return ic.seal_investigation(
        custody_dir=custody,
        profile='offline-binary-recon-structural-v1',
        objective=objective or f'Offline structural binary inspection of {orig["name"]}',
        originals=originals,
        status=status,
        observations=observations,
        unknowns=dedup_unknowns,
        limitations=limitations,
        next_actions=next_actions,
        transitive_effects=transitive_effects,
        derived_artifacts=derived_artifacts,
        cost_and_usage={'model_calls': 0, 'known_cost_by_currency': {}, 'wall_seconds': elapsed},
        unsupported_reason=unsupported_reason,
    )


# ---- RCN-02 Self-Contained Deterministic Fixture Builders & 12-Fixture Qualification ----

def _build_synthetic_pe64(
    *,
    sections_spec: list[tuple[str, bytes, int]] | None = None,
    import_dll: str | None = 'KERNEL32.dll',
    import_funcs: list[str] | None = None,
    include_coff_symbol: str | None = None,
    truncate_bytes: int = 0,
) -> bytes:
    """Build a minimal valid PE32+ (x86_64) fixture in pure Python (100% synthetic, zero external binaries)."""
    import_funcs = import_funcs or (['ExitProcess', 'GetStdHandle'] if import_dll else [])
    if sections_spec is None:
        sections_spec = [
            ('.text', b'\x90\xc3' + b'\x00' * 14, 0x60000020),
            ('.rdata', b'TARE_PE_MARKER_OK\x00build_v1\x00', 0x40000040),
        ]

    # Optionally build a valid .idata section with 1 import descriptor + thunk table + hint/names.
    all_secs = list(sections_spec)
    imp_sec_idx = None
    if import_dll:
        imp_sec_idx = len(all_secs)
        all_secs.append(('.idata', b'', 0xC0000040))

    e_lfanew = 0x80
    opt_size = 0xF0  # standard PE32+ optional header with 16 data directories
    sec_table_off = e_lfanew + 24 + opt_size
    headers_end = sec_table_off + len(all_secs) * 40
    # Align first raw section to 0x200
    first_raw = ((headers_end + 0x1FF) // 0x200) * 0x200

    # Assign VAs (0x1000, 0x2000, ...) and raw offsets
    sec_entries: list[dict[str, Any]] = []
    cur_raw = first_raw
    for idx, (sname, payload, chars) in enumerate(all_secs):
        va = 0x1000 * (idx + 1)
        if idx == imp_sec_idx and import_dll:
            # Layout inside .idata (base = va):
            # 0x00..0x28: 2 descriptors (20B each; second is null terminator)
            # 0x30..: thunk array (8B each + 8B null)
            # 0x80..: DLL name C-string
            # 0xB0..: Hint/Name entries
            thunk_rel = 0x30
            dll_rel = 0x80
            hn_rel = 0xB0
            buf = bytearray(0x200)
            dll_bytes = import_dll.encode('ascii') + b'\x00'
            buf[dll_rel:dll_rel + len(dll_bytes)] = dll_bytes
            tpos = thunk_rel
            hpos = hn_rel
            for fn in import_funcs:
                struct.pack_into('<Q', buf, tpos, va + hpos)
                tpos += 8
                fn_b = b'\x00\x00' + fn.encode('ascii') + b'\x00'
                buf[hpos:hpos + len(fn_b)] = fn_b
                hpos += len(fn_b) + (len(fn_b) % 2)
            struct.pack_into('<IIIII', buf, 0, va + thunk_rel, 0, 0, va + dll_rel, va + thunk_rel)
            payload = bytes(buf)
        padded = payload + b'\x00' * (((len(payload) + 0x1FF) // 0x200) * 0x200 - len(payload))
        if not padded:
            padded = b'\x00' * 0x200
        sec_entries.append({
            'name': sname, 'va': va, 'vsize': max(len(payload), 1),
            'roff': cur_raw, 'rsize': len(padded), 'chars': chars, 'data': padded,
        })
        cur_raw += len(padded)

    ptr_symtab = 0
    num_symbols = 0
    sym_blob = b''
    if include_coff_symbol:
        ptr_symtab = cur_raw
        num_symbols = 1
        sym_raw = include_coff_symbol.encode('ascii')
        if len(sym_raw) <= 8:
            sname_b = sym_raw.ljust(8, b'\x00')
            strtab_blob = struct.pack('<I', 4)
        else:
            sname_b = struct.pack('<II', 0, 4)
            str_entry = sym_raw + b'\x00'
            strtab_blob = struct.pack('<I', 4 + len(str_entry)) + str_entry
        sym_blob = struct.pack('<8sIhHBB', sname_b, 0x1000, 1, 0x20, 2, 0) + strtab_blob

    total_len = cur_raw + len(sym_blob)
    out = bytearray(total_len)
    out[0:2] = b'MZ'
    struct.pack_into('<I', out, 0x3C, e_lfanew)
    out[e_lfanew:e_lfanew + 4] = b'PE\x00\x00'
    struct.pack_into('<HHIIIHH', out, e_lfanew + 4, 0x8664, len(sec_entries), 1700000000, ptr_symtab, num_symbols, opt_size, 0x0022)
    opt_off = e_lfanew + 24
    struct.pack_into('<H', out, opt_off, 0x20B)  # PE32+
    struct.pack_into('<I', out, opt_off + 16, 0x1000)  # entry point
    struct.pack_into('<I', out, opt_off + 108, 16)  # num data dirs
    if imp_sec_idx is not None:
        imp_va = sec_entries[imp_sec_idx]['va']
        struct.pack_into('<II', out, opt_off + 112 + 8, imp_va, 40)

    for idx, se in enumerate(sec_entries):
        off = sec_table_off + idx * 40
        struct.pack_into('<8sIIIIIIHHI', out, off, se['name'].encode('ascii')[:8].ljust(8, b'\x00'),
                         se['vsize'], se['va'], se['rsize'], se['roff'], 0, 0, 0, 0, se['chars'])
        out[se['roff']:se['roff'] + se['rsize']] = se['data']

    if sym_blob:
        out[ptr_symtab:ptr_symtab + len(sym_blob)] = sym_blob

    raw = bytes(out)
    return raw[:-truncate_bytes] if truncate_bytes > 0 else raw


def _build_synthetic_elf64(
    *,
    marker: bytes = b'TARE_ELF_MARKER_OK\x00',
    needed_lib: str | None = 'libc.so.6',
    symbol_name: str | None = 'tare_main',
    truncate_bytes: int = 0,
) -> bytes:
    """Build a minimal valid ELF64 (x86_64, little-endian) fixture in pure Python."""
    # Sections: 0=NULL, 1=.text, 2=.rodata, 3=.dynstr, 4=.dynamic, 5=.symtab (optional), 6=.strtab (optional), last=.shstrtab
    shstr = bytearray(b'\x00')
    def add_shstr(name: str) -> int:
        pos = len(shstr)
        shstr.extend(name.encode('ascii') + b'\x00')
        return pos

    dynstr = bytearray(b'\x00')
    lib_off = len(dynstr)
    if needed_lib:
        dynstr.extend(needed_lib.encode('ascii') + b'\x00')

    dynamic = bytearray()
    if needed_lib:
        dynamic.extend(struct.pack('<QQ', 1, lib_off))  # DT_NEEDED
    dynamic.extend(struct.pack('<QQ', 0, 0))  # DT_NULL

    strtab = bytearray(b'\x00')
    symtab = bytearray(b'\x00' * 24)  # null symbol
    if symbol_name:
        sym_off = len(strtab)
        strtab.extend(symbol_name.encode('ascii') + b'\x00')
        symtab.extend(struct.pack('<IBBHQQ', sym_off, (1 << 4) | 2, 0, 1, 0x401000, 16))

    sec_defs: list[tuple[str, int, int, int, bytes, int, int]] = [
        ('', 0, 0, 0, b'', 0, 0),
        ('.text', 1, 0x6, 0x401000, b'\x90\xc3' + b'\x00' * 14, 0, 0),
        ('.rodata', 1, 0x2, 0x402000, marker + b'\x00' * 8, 0, 0),
        ('.dynstr', 3, 0x2, 0x403000, bytes(dynstr), 0, 0),
        ('.dynamic', 6, 0x3, 0x404000, bytes(dynamic), 3, 16),
    ]
    if symbol_name:
        strtab_idx = len(sec_defs) + 1
        sec_defs.append(('.symtab', 2, 0, 0, bytes(symtab), strtab_idx, 24))
        sec_defs.append(('.strtab', 3, 0, 0, bytes(strtab), 0, 0))
    shstr_idx = len(sec_defs)
    name_offs = [0] + [add_shstr(s[0]) for s in sec_defs[1:]]
    shstr_name_off = add_shstr('.shstrtab')
    name_offs.append(shstr_name_off)
    sec_defs.append(('.shstrtab', 3, 0, 0, bytes(shstr), 0, 0))

    # Assemble body after 64-byte ELF header.
    body = bytearray()
    sec_file_offs: list[int] = [0]
    for s in sec_defs[1:]:
        while (64 + len(body)) % 16 != 0:
            body.append(0)
        sec_file_offs.append(64 + len(body))
        body.extend(s[4])
    while (64 + len(body)) % 16 != 0:
        body.append(0)
    shoff = 64 + len(body)

    sh_table = bytearray()
    for idx, (sname, stype, sflags, saddr, spayload, slink, sentsz) in enumerate(sec_defs):
        sh_table.extend(struct.pack(
            '<IIQQQQIIQQ',
            name_offs[idx], stype, sflags, saddr,
            0 if idx == 0 else sec_file_offs[idx],
            len(spayload), slink, 0, 1, sentsz,
        ))

    ehdr = bytearray(64)
    ehdr[0:16] = b'\x7fELF\x02\x01\x01' + b'\x00' * 9
    struct.pack_into('<HHIQQQIHHHHHH', ehdr, 16, 2, 62, 1, 0x401000, 0, shoff, 0, 64, 0, 0, 64, len(sec_defs), shstr_idx)
    raw = bytes(ehdr) + bytes(body) + bytes(sh_table)
    return raw[:-truncate_bytes] if truncate_bytes > 0 else raw


_ORACLE_LEAK_SENTINEL = 'TARE_RCN02_HELD_OUT_ORACLE_SENTINEL_DO_NOT_LEAK'


def _check_oracle_leakage(inputs_dir: Path, queries_per_case: list[tuple[str, ...]], oracle_tokens: list[str]) -> list[str]:
    """Verify no held-out oracle sentinel or label leaks into fixture input bytes or query args (RCN-02 A1)."""
    leaks: list[str] = []
    token_bytes = [tok.encode('utf-8') for tok in oracle_tokens if tok]
    for fpath in sorted(inputs_dir.iterdir()):
        if not fpath.is_file():
            continue
        blob = fpath.read_bytes()
        for tok, tb in zip(oracle_tokens, token_bytes):
            if tb in blob:
                leaks.append(f'input_file:{fpath.name}:{tok}')
    for qset in queries_per_case:
        for q in qset:
            for tok in oracle_tokens:
                if tok in q:
                    leaks.append(f'query_arg:{q}:{tok}')
    return leaks


def _run_a1_qualification_checks(root: Path, fixtures_dir: Path, queries_per_case: list[tuple[str, ...]]) -> dict[str, Any]:
    """Execute the 4 required RCN-02 A1 checks: tampered snapshot, oracle leak (+ detector probe), failure propagation."""
    a1_dir = root / 'a1_checks'
    a1_dir.mkdir(parents=True, exist_ok=True)

    # 1. Tampered snapshot check: mutating 1 byte between snapshot and seal MUST trigger ORIGIN_MUTATED -> FAILED.
    tamper_in = a1_dir / 'tamper_in'
    tamper_in.mkdir(parents=True, exist_ok=True)
    t_file = tamper_in / 'tamper_probe.exe'
    t_file.write_bytes(_build_synthetic_pe64(include_coff_symbol='t_sym'))
    origs = ic.snapshot_originals([t_file])
    t_file.write_bytes(t_file.read_bytes() + b'X')
    tamper_report = ic.seal_investigation(
        custody_dir=a1_dir / 'tamper_custody',
        profile='offline-binary-recon-structural-v1',
        objective='A1 tampered snapshot check',
        originals=origs,
        status='COMPLETE',
        observations=[],
    )
    tampered_snapshot_caught = (
        tamper_report['status'] == 'FAILED'
        and tamper_report['originals_verified_unchanged'] is False
        and any(v.get('code') == 'ORIGIN_MUTATED' for v in tamper_report['hard_vetoes'])
    )

    # 2. Oracle leak check: clean corpus has 0 leaks AND an injected sentinel IS caught by the detector.
    corpus_leaks = _check_oracle_leakage(fixtures_dir, queries_per_case, [_ORACLE_LEAK_SENTINEL])
    probe_dir = a1_dir / 'leak_probe'
    probe_dir.mkdir(parents=True, exist_ok=True)
    (probe_dir / 'contaminated.bin').write_bytes(b'prefix_' + _ORACLE_LEAK_SENTINEL.encode('utf-8'))
    detector_catches_injected_leak = len(_check_oracle_leakage(probe_dir, [], [_ORACLE_LEAK_SENTINEL])) == 1
    oracle_leak_check_passed = (len(corpus_leaks) == 0 and detector_catches_injected_leak)

    # 3. Failure propagation check: corrupt/unsupported target stays UNSUPPORTED and OOB observation raises hard veto.
    fail_in = a1_dir / 'fail_in'
    fail_in.mkdir(parents=True, exist_ok=True)
    bad_file = fail_in / 'corrupt.bin'
    bad_file.write_bytes(b'NOT_A_BINARY_PAYLOAD')
    bad_rep = run_offline_recon(bad_file, a1_dir / 'fail_custody', queries=('inventory',), allow_cli_baseline=False)
    oob_rejected = False
    try:
        bad_origs = ic.snapshot_originals([bad_file])
        ic.seal_investigation(
            custody_dir=a1_dir / 'fail_oob_custody',
            profile='offline-binary-recon-structural-v1',
            objective='A1 OOB failure propagation',
            originals=bad_origs,
            status='COMPLETE',
            observations=[{
                'kind': 'inventory',
                'artifact_id': bad_origs[0]['artifact_id'],
                'sha256': bad_origs[0]['sha256'],
                'observed_bytes_only': True,
                'tool_name': PARSER_TOOL_NAME,
                'evidence_ref': {'file_offset': 0, 'byte_len': 9999},
            }],
        )
    except ValueError as exc:
        oob_rejected = 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED' in str(exc)
    failure_propagation_passed = (bad_rep['status'] == 'UNSUPPORTED' and oob_rejected)

    all_ok = tampered_snapshot_caught and oracle_leak_check_passed and failure_propagation_passed
    return {
        'passed': all_ok,
        'tampered_snapshot_caught': tampered_snapshot_caught,
        'oracle_leak_check_passed': oracle_leak_check_passed,
        'corpus_leaks': corpus_leaks,
        'detector_catches_injected_leak': detector_catches_injected_leak,
        'failure_propagation_passed': failure_propagation_passed,
    }


def _render_paired_baseline_table(rows: list[dict[str, Any]], cli_summary: dict[str, Any]) -> str:
    lines = [
        '| Fixture | Family | Split | Stratum | Expected | Actual | Wall (s) | Originals OK | CLI Baseline |',
        '|---|---|---|---|---|---|---:|---|---|',
    ]
    for r in rows:
        cli_txt = r.get('cli_baseline_status') or 'not_run'
        lines.append(
            f"| `{r['id']}` | `{r['family_id']}` | `{r['split']}` | `{r['stratum']}` | "
            f"`{r['expected_status']}` | `{r['actual_status']}` | {r['wall_seconds']:.4f} | "
            f"`{r['originals_unchanged']}` | `{cli_txt}` |"
        )
    lines.append('')
    lines.append(
        f"Paired summary: structural passed={sum(1 for r in rows if r['passed'])}/{len(rows)}, "
        f"cli_baseline_ok={cli_summary['ok_count']}/{cli_summary['attempted_count']}, "
        f"model_calls=0, known_cost=$0.00."
    )
    return '\n'.join(lines) + '\n'


def qualify_recon_corpus(custody_root: str | Path, *, run_cli_baseline: bool = False) -> dict[str, Any]:
    """Run the 12-fixture deterministic RCN-02 qualification suite with family-grouped splits, A1 checks, and paired baseline."""
    root = Path(custody_root).absolute()
    ic._no_links(root)
    fixtures_dir = root / 'fixtures'
    runs_dir = root / 'runs'
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)

    # Corpus inputs with explicit family grouping (variants of a family never cross dev/held_out split), origin, and license.
    fixture_inputs: list[dict[str, Any]] = [
        # Stratum 1: valid_pe64 (3 cases across 2 families)
        {'id': 'pe64-01', 'family_id': 'fam-pe-msvc', 'split': 'dev', 'stratum': 'valid_pe64', 'name': 'app_a.exe',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_pe64(import_dll='KERNEL32.dll', import_funcs=['ExitProcess'], include_coff_symbol='main_a'),
         'queries': ('inventory', 'sections', 'imports_exports', 'strings', 'symbols')},
        {'id': 'pe64-02', 'family_id': 'fam-pe-msvc', 'split': 'dev', 'stratum': 'valid_pe64', 'name': 'lib_b.dll',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_pe64(import_dll='USER32.dll', import_funcs=['MessageBoxA'], include_coff_symbol='dll_init'),
         'queries': ('inventory', 'sections', 'imports_exports', 'symbols')},
        {'id': 'pe64-03', 'family_id': 'fam-pe-release', 'split': 'held_out', 'stratum': 'valid_pe64', 'name': 'tool_c.exe',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_pe64(
             sections_spec=[('.text', b'\x90\xc3', 0x60000020), ('.rdata', b'RELEASE_TAG_2026\x00', 0x40000040)],
             import_dll='ADVAPI32.dll', import_funcs=['RegCloseKey'], include_coff_symbol='run_c'),
         'queries': ('inventory', 'sections', 'imports_exports', 'strings', 'symbols')},

        # Stratum 2: valid_elf64 (3 cases across 2 families)
        {'id': 'elf64-01', 'family_id': 'fam-elf-service', 'split': 'dev', 'stratum': 'valid_elf64', 'name': 'svc_a.elf',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_elf64(marker=b'TARE_SVC_A\x00', needed_lib='libc.so.6', symbol_name='svc_a_main'),
         'queries': ('inventory', 'sections', 'imports_exports', 'strings', 'symbols')},
        {'id': 'elf64-02', 'family_id': 'fam-elf-service', 'split': 'dev', 'stratum': 'valid_elf64', 'name': 'worker_b.elf',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_elf64(marker=b'TARE_WORKER_B\x00', needed_lib='libpthread.so.0', symbol_name='worker_run'),
         'queries': ('inventory', 'sections', 'imports_exports', 'symbols')},
        {'id': 'elf64-03', 'family_id': 'fam-elf-cli', 'split': 'held_out', 'stratum': 'valid_elf64', 'name': 'cli_c.elf',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_elf64(marker=b'CLI_C_BUILD\x00', needed_lib='libm.so.6', symbol_name='cli_entry'),
         'queries': ('inventory', 'sections', 'imports_exports', 'strings', 'symbols')},

        # Stratum 3: truncated_or_stripped_partial (3 cases across 2 families)
        {'id': 'part-01', 'family_id': 'fam-partial-pe', 'split': 'dev', 'stratum': 'truncated_or_stripped_partial', 'name': 'stripped_pe.exe',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_pe64(include_coff_symbol=None),
         'queries': ('inventory', 'symbols')},
        {'id': 'part-02', 'family_id': 'fam-partial-elf', 'split': 'held_out', 'stratum': 'truncated_or_stripped_partial', 'name': 'stripped_elf.elf',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_elf64(symbol_name=None),
         'queries': ('inventory', 'symbols')},
        {'id': 'part-03', 'family_id': 'fam-partial-pe', 'split': 'dev', 'stratum': 'truncated_or_stripped_partial', 'name': 'truncated_pe.exe',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': _build_synthetic_pe64(include_coff_symbol=None, truncate_bytes=256),
         'queries': ('inventory', 'sections')},

        # Stratum 4: unsupported_or_corrupt (3 cases across 2 families)
        {'id': 'unsup-01', 'family_id': 'fam-unsup-text', 'split': 'dev', 'stratum': 'unsupported_or_corrupt', 'name': 'notes.txt',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': b'Plain UTF-8 documentation file, not a compiled binary.\n',
         'queries': ('inventory',)},
        {'id': 'unsup-02', 'family_id': 'fam-unsup-container', 'split': 'held_out', 'stratum': 'unsupported_or_corrupt', 'name': 'macho_stub.bin',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': b'\xcf\xfa\xed\xfe' + b'\x00' * 124,
         'queries': ('inventory',)},
        {'id': 'unsup-03', 'family_id': 'fam-unsup-container', 'split': 'held_out', 'stratum': 'unsupported_or_corrupt', 'name': 'corrupt_pe.exe',
         'origin': 'synthetic-in-repo', 'license': 'MIT (tare.tools.os)',
         'bytes': b'MZ' + b'\x00' * 62 + b'NOT_PE_HEADER',
         'queries': ('inventory',)},
    ]

    # Held-out oracles kept strictly separate from fixture_inputs (never passed to runner).
    held_out_oracles: dict[str, dict[str, Any]] = {
        'pe64-01': {'expect_status': 'COMPLETE', 'expect_format': 'PE32+', 'expect_arch': 'x86_64', 'expect_import': 'KERNEL32.dll', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'pe64-02': {'expect_status': 'COMPLETE', 'expect_format': 'PE32+', 'expect_arch': 'x86_64', 'expect_import': 'USER32.dll', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'pe64-03': {'expect_status': 'COMPLETE', 'expect_format': 'PE32+', 'expect_arch': 'x86_64', 'expect_import': 'ADVAPI32.dll', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'elf64-01': {'expect_status': 'COMPLETE', 'expect_format': 'ELF64', 'expect_arch': 'x86_64', 'expect_import': 'libc.so.6', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'elf64-02': {'expect_status': 'COMPLETE', 'expect_format': 'ELF64', 'expect_arch': 'x86_64', 'expect_import': 'libpthread.so.0', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'elf64-03': {'expect_status': 'COMPLETE', 'expect_format': 'ELF64', 'expect_arch': 'x86_64', 'expect_import': 'libm.so.6', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'part-01': {'expect_status': 'PARTIAL', 'expect_format': 'PE32+', 'expect_arch': 'x86_64', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'part-02': {'expect_status': 'PARTIAL', 'expect_format': 'ELF64', 'expect_arch': 'x86_64', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'part-03': {'expect_status': 'PARTIAL', 'expect_format': 'PE32+', 'expect_arch': 'x86_64', 'sentinel': _ORACLE_LEAK_SENTINEL},
        'unsup-01': {'expect_status': 'UNSUPPORTED', 'expect_format': 'UNSUPPORTED', 'expect_arch': None, 'sentinel': _ORACLE_LEAK_SENTINEL},
        'unsup-02': {'expect_status': 'UNSUPPORTED', 'expect_format': 'UNSUPPORTED', 'expect_arch': None, 'sentinel': _ORACLE_LEAK_SENTINEL},
        'unsup-03': {'expect_status': 'UNSUPPORTED', 'expect_format': 'UNSUPPORTED', 'expect_arch': None, 'sentinel': _ORACLE_LEAK_SENTINEL},
    }

    # Verify family-split isolation invariant (no family appears in both dev and held_out).
    family_splits: dict[str, set[str]] = {}
    for item in fixture_inputs:
        family_splits.setdefault(item['family_id'], set()).add(item['split'])
    family_split_leakage = sorted(fam for fam, sp in family_splits.items() if len(sp) > 1)

    results: list[dict[str, Any]] = []
    passed = 0
    hard_vetoes = 0
    cli_attempted = 0
    cli_ok = 0

    for item in fixture_inputs:
        oracle = held_out_oracles[item['id']]
        fpath = fixtures_dir / item['name']
        fpath.write_bytes(item['bytes'])
        cdir = runs_dir / item['id']
        report = run_offline_recon(
            fpath, cdir, queries=item['queries'], allow_cli_baseline=run_cli_baseline,
        )
        ok = (
            report['status'] == oracle['expect_status']
            and report['originals_verified_unchanged'] is True
            and report['landing_performed'] is False
            and report['authority_granted'] is False
            and len(report['hard_vetoes']) == 0
        )
        if oracle['expect_format'] != 'UNSUPPORTED':
            inv_q = json.loads((cdir / 'queries' / 'inventory.json').read_text(encoding='utf-8'))
            ok = ok and (inv_q['result']['format'] == oracle['expect_format'])
            ok = ok and (inv_q['result']['architecture'] == oracle['expect_arch'])
        if oracle.get('expect_import'):
            imp_q = json.loads((cdir / 'queries' / 'imports_exports.json').read_text(encoding='utf-8'))
            libs = [i['library'] for i in (imp_q['result'] or {}).get('imports') or ()]
            ok = ok and (oracle['expect_import'] in libs)
        if report['hard_vetoes']:
            hard_vetoes += len(report['hard_vetoes'])
        if ok:
            passed += 1

        cli_status = 'not_run'
        cli_json_path = cdir / 'queries' / 'cli_baseline.json'
        if run_cli_baseline and cli_json_path.is_file():
            cli_attempted += 1
            cli_rec = json.loads(cli_json_path.read_text(encoding='utf-8'))
            if cli_rec.get('ok'):
                cli_ok += 1
                cli_status = f"{cli_rec['tool']}:ok"
            else:
                cli_status = f"{cli_rec['tool']}:rc={cli_rec.get('returncode')}"

        results.append({
            'id': item['id'],
            'family_id': item['family_id'],
            'split': item['split'],
            'stratum': item['stratum'],
            'origin': item['origin'],
            'license': item['license'],
            'expected_status': oracle['expect_status'],
            'actual_status': report['status'],
            'wall_seconds': float((report.get('cost_and_usage') or {}).get('wall_seconds') or 0.0),
            'originals_unchanged': report['originals_verified_unchanged'],
            'cli_baseline_status': cli_status,
            'passed': ok,
        })

    a1_checks = _run_a1_qualification_checks(root, fixtures_dir, [it['queries'] for it in fixture_inputs])
    cli_summary = {'attempted_count': cli_attempted, 'ok_count': cli_ok}
    paired_table = _render_paired_baseline_table(results, cli_summary)
    ic._atomic_write_text(root / 'paired_baseline_comparison.md', paired_table)

    qualified = (
        passed == len(fixture_inputs)
        and hard_vetoes == 0
        and len(family_split_leakage) == 0
        and a1_checks['passed'] is True
    )
    return {
        'schema': QUALIFICATION_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'landing_performed': False,
        'total_fixtures': len(fixture_inputs),
        'passed_fixtures': passed,
        'hard_vetoes': hard_vetoes,
        'family_split_leakage': family_split_leakage,
        'a1_checks': a1_checks,
        'qualified': qualified,
        'cli_baseline_tools_on_path': [t for t in ('objdump', 'readelf', 'nm', 'strings') if shutil.which(t)],
        'baseline_comparison': cli_summary,
        'paired_baseline_table_md': paired_table,
        'cost_and_usage': {'model_calls': 0, 'known_cost_by_currency': {}},
        'results': results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare recon',
        description='Strictly read-only offline structural binary inspection, typed queries, SpecGraph projection, RCN-02 qualification, and RCN-18 canary.',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_be = sub.add_parser('backends', help='Report local recon backend availability and inert skill snapshot provenance')
    p_be.add_argument('--ghidra-home', type=Path)
    p_be.add_argument('--json', action='store_true')

    p_insp = sub.add_parser('inspect', help='Run sealed read-only offline recon and write report.json + dossier.md')
    p_insp.add_argument('--target', type=Path, required=True)
    p_insp.add_argument('--custody', type=Path, required=True)
    p_insp.add_argument('--query', dest='queries', action='append', choices=QUERY_OPS)
    p_insp.add_argument('--backend', choices=BACKENDS, default='structural')
    p_insp.add_argument('--ghidra-home', type=Path)
    p_insp.add_argument('--objective', help='Optional investigation objective text')
    p_insp.add_argument('--strings-filter', help='Optional substring filter for strings query')
    p_insp.add_argument('--no-cli-baseline', action='store_true')
    p_insp.add_argument('--json', action='store_true')

    p_q = sub.add_parser('query', help='Run a single bounded typed JSON query on a binary')
    p_q.add_argument('--target', type=Path, required=True)
    p_q.add_argument('--op', choices=QUERY_OPS, required=True)
    p_q.add_argument('--offset', type=int, default=0)
    p_q.add_argument('--limit', type=int, default=50)
    p_q.add_argument('--min-len', type=int, default=4)
    p_q.add_argument('--filter', dest='substring')

    p_qual = sub.add_parser('qualify', help='Run the 12-fixture deterministic RCN-02 qualification suite + A1 checks')
    p_qual.add_argument('--custody', type=Path, required=True)
    p_qual.add_argument('--run-cli-baseline', action='store_true')
    p_qual.add_argument('--json', action='store_true')

    p_proj = sub.add_parser('project', help='Project a sealed report.json into a bounded SpecGraph RCN-03 observation')
    p_proj.add_argument('--report', type=Path, required=True)
    p_proj.add_argument('--max-bytes', type=int, default=8192)
    p_proj.add_argument('--expected-sha256')

    p_exp = sub.add_parser('export', help='Export a reproducible read-only recon artifact bundle with SHA-256 manifest')
    p_exp.add_argument('--custody', type=Path, required=True)
    p_exp.add_argument('--out', type=Path, required=True)
    p_exp.add_argument('--json', action='store_true')

    p_can = sub.add_parser('canary', help='RCN-18 canary ledger and profile promotion evaluator')
    can_sub = p_can.add_subparsers(dest='canary_action', required=True)

    p_crec = can_sub.add_parser('record', help='Record one verified recon closure in the external canary ledger')
    p_crec.add_argument('--report', type=Path, required=True)
    p_crec.add_argument('--ledger', type=Path)
    p_crec.add_argument('--backend', default='structural-python')
    p_crec.add_argument('--human-seconds', type=float)
    p_crec.add_argument('--baseline-seconds', type=float)
    p_crec.add_argument('--corrections', type=int, default=0)
    p_crec.add_argument('--baseline-corrections', type=int)
    p_crec.add_argument('--needed-extra-assist', action='store_true')
    p_crec.add_argument('--notes')

    p_crep = can_sub.add_parser('report', help='Summarize recorded canary jobs')
    p_crep.add_argument('--ledger', type=Path)
    p_crep.add_argument('--profile')
    p_crep.add_argument('--backend')
    p_crep.add_argument('--skill-sha256')
    p_crep.add_argument('--json', action='store_true')

    p_cdec = can_sub.add_parser('decide', help='Evaluate RCN-18 profile promotion decision')
    p_cdec.add_argument('--ledger', type=Path)
    p_cdec.add_argument('--profile')
    p_cdec.add_argument('--backend')
    p_cdec.add_argument('--skill-sha256')
    p_cdec.add_argument('--rcn02-qualified', action='store_true')
    p_cdec.add_argument('--min-jobs', type=int, default=recon_canary.DEFAULT_MIN_CANARY_JOBS)
    p_cdec.add_argument('--json', action='store_true')

    args = parser.parse_args(argv)
    try:
        if args.action == 'backends':
            out = detect_local_backends(ghidra_home=args.ghidra_home)
            if args.json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                g = out['ghidra_headless']
                sk = out['skill_snapshot']
                print('Offline Recon Local Backends')
                print(f"- structural-python: available=True (v{out['structural_python']['version']}, PE32/PE32+/ELF32/ELF64)")
                print(f"- ghidra-headless: available={g['available']} ({g['headless_path'] or g['reason']})")
                print(f"- cli baseline tools on PATH: {out['cli_baseline_tools_on_path']}")
                print(f"- skill snapshot: {sk['name']} present={sk['present']} sha256={str(sk.get('sha256') or '')[:16]}...")
            return 0
        if args.action == 'inspect':
            report = run_offline_recon(
                args.target,
                args.custody,
                queries=args.queries,
                objective=args.objective,
                allow_cli_baseline=not args.no_cli_baseline,
                strings_filter=args.strings_filter,
                backend=args.backend,
                ghidra_home=args.ghidra_home,
            )
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                print(ic.render_dossier(report))
            return 0 if report['status'] in ('COMPLETE', 'PARTIAL', 'UNSUPPORTED') else 1
        if args.action == 'query':
            out = run_typed_query(
                args.target, args.op, offset=args.offset, limit=args.limit,
                min_len=args.min_len, substring=args.substring,
            )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        if args.action == 'qualify':
            out = qualify_recon_corpus(args.custody, run_cli_baseline=args.run_cli_baseline)
            if args.json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"RCN-02 Offline Recon Qualification ({out['schema']})")
                print(f"Passed: {out['passed_fixtures']}/{out['total_fixtures']} | "
                      f"Hard vetoes: {out['hard_vetoes']} | A1 checks: {out['a1_checks']['passed']} | "
                      f"Family split leaks: {len(out['family_split_leakage'])} | Qualified: {out['qualified']}")
                print(f"CLI baseline tools on PATH: {out['cli_baseline_tools_on_path']}")
                print()
                print(out['paired_baseline_table_md'], end='')
            return 0 if out['qualified'] else 1
        if args.action == 'project':
            out = project_report_via_specgraph(
                args.report, max_bytes=args.max_bytes, expected_closure_sha256=args.expected_sha256,
            )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0 if out.get('status') in ('PROJECTED', 'UNSUPPORTED') else 1
        if args.action == 'export':
            out = recon_canary.export_recon_bundle(args.custody, args.out)
            if args.json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                print(f"Exported {len(out['files'])} recon artifact(s) to {Path(out['manifest_path']).parent}")
                print(f"Manifest SHA-256: {out['manifest_sha256']}")
            return 0
        if args.action == 'canary':
            if args.canary_action == 'record':
                entry = recon_canary.record_canary_job(
                    args.report,
                    ledger_path=args.ledger,
                    backend=args.backend,
                    human_time_seconds=args.human_seconds,
                    baseline_human_seconds=args.baseline_seconds,
                    human_corrections=args.corrections,
                    baseline_corrections=args.baseline_corrections,
                    repeated_without_extra_assist=not args.needed_extra_assist,
                    notes=args.notes,
                )
                print(json.dumps(entry, indent=2, ensure_ascii=False))
                return 0
            dec = recon_canary.evaluate_canary_promotion(
                args.ledger,
                profile=args.profile,
                backend=args.backend,
                skill_sha256=args.skill_sha256,
                rcn02_qualified=bool(getattr(args, 'rcn02_qualified', False)),
                min_jobs=int(getattr(args, 'min_jobs', recon_canary.DEFAULT_MIN_CANARY_JOBS)),
            )
            if args.json:
                print(json.dumps(dec, indent=2, ensure_ascii=False))
            else:
                print(f"RCN-18 Canary Status ({dec['schema']})")
                print(f"Decision: {dec['decision']} | Jobs: {dec['total_jobs']}/{dec['min_jobs_required']} | "
                      f"Hard vetoes: {dec['hard_vetoes_total']} | Unassisted rate: {dec['unassisted_repeat_rate']}")
                print(f"Statuses: {dec['status_counts']} | Median time saving %: {dec['median_time_saving_pct']}")
                for r in dec['reasons']:
                    print(f"- {r}")
            return 0
    except (OSError, ValueError) as exc:
        print(f'offline_recon: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
