"""Tests for RCN-00 investigative closure contract and offline structural binary recon (RCN-02 / RCN-03)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import sys

import pytest

from relay import investigative_closure as ic
from relay import offline_recon as recon
from relay import recon_canary
from relay import recon_ghidra
import tare_ops


def _write_fixture(tmp_path: Path, name: str, content: bytes) -> Path:
    fixtures = tmp_path / 'inputs'
    fixtures.mkdir(parents=True, exist_ok=True)
    path = fixtures / name
    path.write_bytes(content)
    return path


def _valid_base_report(orig: dict) -> dict:
    return {
        'schema': ic.CLOSURE_SCHEMA,
        'profile': 'offline-binary-recon-structural-v1',
        'objective': 'Inspect binary headers',
        'status': 'COMPLETE',
        'authority_granted': False,
        'effects_authorized': False,
        'landing_performed': False,
        'model_self_attestation_forbidden': True,
        'originals_verified_unchanged': True,
        'originals': [orig],
        'observations': [
            {
                'kind': 'inventory',
                'artifact_id': orig['artifact_id'],
                'sha256': orig['sha256'],
                'observed_bytes_only': True,
                'tool_name': 'tare.offline_recon',
                'tool_version': '1.0',
                'summary': 'PE32+ x86_64',
                'evidence_ref': {'file_offset': 0, 'byte_len': min(16, orig['size_bytes'])},
            },
        ],
        'hypotheses': [],
        'unknowns': [],
        'limitations': [],
        'next_actions': [],
        'unsupported_reason': None,
        'timeout': False,
        'transitive_effects': [],
        'artifact_refs': [],
        'hard_vetoes': [],
    }


# ---- RCN-00 Investigative Closure Hard Vetoes ----

def test_custody_must_be_strictly_outside_original_directory(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'app.exe', recon._build_synthetic_pe64())
    originals = ic.snapshot_originals([target])

    # Same directory as original: refused without mutating.
    with pytest.raises(ValueError, match='strictly outside'):
        ic.validate_custody_dir(target.parent, originals)

    # Subdirectory inside original directory: refused BEFORE mkdir!
    nested = target.parent / 'custody_inside'
    with pytest.raises(ValueError, match='strictly outside'):
        ic.validate_custody_dir(nested, originals)
    assert not nested.exists()

    # Parent directory enclosing original: refused.
    with pytest.raises(ValueError, match='must not enclose'):
        ic.validate_custody_dir(tmp_path, originals)

    # Sibling external directory: allowed.
    ok_dir = ic.validate_custody_dir(tmp_path / 'custody_ext', originals)
    assert ok_dir.is_dir()


def test_origin_mutated_hard_veto_forces_failed_status(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'sample.exe', recon._build_synthetic_pe64())
    originals = ic.snapshot_originals([target])

    # Simulate an out-of-band modification of the original before sealing.
    target.write_bytes(target.read_bytes() + b'TAMPER')

    report = ic.seal_investigation(
        custody_dir=tmp_path / 'custody',
        profile='offline-binary-recon-structural-v1',
        objective='Detect original tampering',
        originals=originals,
        status='COMPLETE',
        observations=[],
    )
    assert report['status'] == 'FAILED'
    assert report['originals_verified_unchanged'] is False
    assert any(v['code'] == 'ORIGIN_MUTATED' for v in report['hard_vetoes'])
    assert report['landing_performed'] is False
    assert report['authority_granted'] is False


def test_validate_closure_report_enforces_all_hard_vetoes(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'mini.bin', b'0123456789abcdef')
    orig = ic.snapshot_originals([target])[0]

    # Clean valid report passes with 0 violations.
    assert ic.validate_closure_report(_valid_base_report(orig)) == []

    # 1. Authority / landing invariant violation.
    rep = _valid_base_report(orig)
    rep['landing_performed'] = True
    assert any(v['code'] == 'INVARIANT_VIOLATION' for v in ic.validate_closure_report(rep))

    # 2. TIMEOUT or unsupported_reason with COMPLETE.
    rep = _valid_base_report(orig)
    rep['timeout'] = True
    assert any(v['code'] == 'HARD_VETO_UNSUPPORTED_AS_COMPLETE' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['unsupported_reason'] = 'Mach-O not supported'
    assert any(v['code'] == 'HARD_VETO_UNSUPPORTED_AS_COMPLETE' for v in ic.validate_closure_report(rep))

    # 3. Open unknowns with COMPLETE.
    rep = _valid_base_report(orig)
    rep['unknowns'] = ['Stripped symbols']
    assert any(v['code'] == 'HARD_VETO_UNKNOWNS_WITH_COMPLETE' for v in ic.validate_closure_report(rep))

    # 4. Out-of-bounds byte span, partial span missing byte_len, unregistered query_artifact, or arbitrary dict.
    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'file_offset': 10, 'byte_len': 20}
    assert any(v['code'] == 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'file_offset': 99999}
    assert any(v['code'] == 'HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'query_artifact': 'queries/nonexistent.json'}
    assert any(v['code'] == 'HARD_VETO_UNGROUNDED_OBSERVATION' for v in ic.validate_closure_report(rep))

    rep = _valid_base_report(orig)
    rep['observations'][0]['evidence_ref'] = {'freeform': 'unverified'}
    assert any(v['code'] == 'HARD_VETO_UNGROUNDED_OBSERVATION' for v in ic.validate_closure_report(rep))

    # 5. Unregistered artifact or mismatched SHA-256.
    rep = _valid_base_report(orig)
    rep['observations'][0]['sha256'] = '0' * 64
    assert any(v['code'] == 'HARD_VETO_UNGROUNDED_OBSERVATION' for v in ic.validate_closure_report(rep))

    # 6. Hypothesis promoted to verified fact.
    rep = _valid_base_report(orig)
    rep['hypotheses'] = [{'claim': 'Probably UPX', 'epistemic_status': 'OBSERVED_FACT', 'verified': True}]
    assert any(v['code'] == 'HARD_VETO_HYPOTHESIS_AS_FACT' for v in ic.validate_closure_report(rep))

    # Valid unverified hypothesis is allowed and rendered explicitly as HYPOTHESIS.
    rep = _valid_base_report(orig)
    rep['hypotheses'] = [{'claim': 'Likely C runtime binary', 'basis': 'imports', 'epistemic_status': 'HYPOTHESIS', 'verified': False}]
    assert ic.validate_closure_report(rep) == []
    dossier = ic.render_dossier(rep)
    assert '## Hypotheses (Unverified' in dossier
    assert '[HYPOTHESIS]' in dossier


def test_seal_investigation_refuses_ungrounded_observation(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'tiny.bin', b'abcd')
    originals = ic.snapshot_originals([target])
    with pytest.raises(ValueError, match='HARD_VETO_UNKNOWN_BYTES_AS_OBSERVED'):
        ic.seal_investigation(
            custody_dir=tmp_path / 'custody',
            profile='offline-binary-recon-structural-v1',
            objective='Out of bounds test',
            originals=originals,
            status='COMPLETE',
            observations=[{
                'kind': 'strings',
                'artifact_id': originals[0]['artifact_id'],
                'sha256': originals[0]['sha256'],
                'observed_bytes_only': True,
                'tool_name': 'tare.offline_recon',
                'evidence_ref': {'file_offset': 2, 'byte_len': 10},
            }],
        )


# ---- Pure-Python PE / ELF Parser & 5 Typed Queries (RCN-03) ----

def test_pe64_all_five_typed_queries_and_sealed_closure(tmp_path: Path) -> None:
    pe_bytes = recon._build_synthetic_pe64(
        sections_spec=[
            ('.text', b'\x90\xc3' + b'\x00' * 14, 0x60000020),
            ('.rdata', b'TARE_UNIQUE_RELEASE_MARKER\x00another_token\x00', 0x40000040),
        ],
        import_dll='KERNEL32.dll',
        import_funcs=['ExitProcess', 'CreateFileW'],
        include_coff_symbol='tare_entry',
    )
    target = _write_fixture(tmp_path, 'demo_app.exe', pe_bytes)

    q_inv = recon.run_typed_query(target, 'inventory')
    assert q_inv['status'] == 'COMPLETE'
    assert q_inv['authority_granted'] is False
    assert q_inv['result']['format'] == 'PE32+'
    assert q_inv['result']['architecture'] == 'x86_64'
    assert q_inv['result']['stripped'] is False

    q_sec = recon.run_typed_query(target, 'sections', offset=0, limit=2)
    assert q_sec['result']['total'] == 3
    assert len(q_sec['result']['items']) == 2
    assert q_sec['result']['next_offset'] == 2

    q_imp = recon.run_typed_query(target, 'imports_exports')
    assert q_imp['result']['imports_total'] == 1
    assert q_imp['result']['imports'][0]['library'] == 'KERNEL32.dll'
    assert q_imp['result']['imports'][0]['functions'] == ['ExitProcess', 'CreateFileW']

    q_str = recon.run_typed_query(target, 'strings', substring='UNIQUE_RELEASE')
    assert q_str['status'] == 'COMPLETE'
    assert q_str['result']['total_matched'] == 1
    assert 'TARE_UNIQUE_RELEASE_MARKER' in q_str['result']['items'][0]['value']

    q_sym = recon.run_typed_query(target, 'symbols')
    assert q_sym['status'] == 'COMPLETE'
    assert q_sym['result']['total'] == 1
    assert q_sym['result']['items'][0]['name'] == 'tare_entry'

    report = recon.run_offline_recon(target, tmp_path / 'custody', allow_cli_baseline=False)
    assert report['status'] == 'COMPLETE'
    assert report['originals_verified_unchanged'] is True
    assert report['landing_performed'] is False
    assert (tmp_path / 'custody' / 'report.json').is_file()
    assert (tmp_path / 'custody' / 'dossier.md').is_file()
    assert ic.validate_closure_report(report) == []


def test_elf64_parsing_and_stripped_partial_semantics(tmp_path: Path) -> None:
    elf_full = _write_fixture(
        tmp_path, 'full.elf',
        recon._build_synthetic_elf64(marker=b'ELF_BUILD_ID_99\x00', needed_lib='libz.so.1', symbol_name='init_worker'),
    )
    q_inv = recon.run_typed_query(elf_full, 'inventory')
    assert q_inv['status'] == 'COMPLETE'
    assert q_inv['result']['format'] == 'ELF64'
    assert q_inv['result']['architecture'] == 'x86_64'
    assert q_inv['result']['stripped'] is False

    q_imp = recon.run_typed_query(elf_full, 'imports_exports')
    assert q_imp['result']['imports'][0]['library'] == 'libz.so.1'

    q_sym = recon.run_typed_query(elf_full, 'symbols')
    assert q_sym['status'] == 'COMPLETE'
    assert q_sym['result']['items'][0]['name'] == 'init_worker'

    # Stripped ELF must report PARTIAL on symbols query (never silently COMPLETE).
    elf_stripped = _write_fixture(tmp_path, 'stripped.elf', recon._build_synthetic_elf64(symbol_name=None))
    q_sym_s = recon.run_typed_query(elf_stripped, 'symbols')
    assert q_sym_s['status'] == 'PARTIAL'
    assert any('stripped' in u.lower() for u in q_sym_s['unknowns'])


def test_strings_truncation_marks_partial_and_unknown_query_rejected(tmp_path: Path) -> None:
    # Build a PE larger than 1024 B so max_scan_bytes=1024 triggers explicit PARTIAL truncation.
    pe_bytes = recon._build_synthetic_pe64(include_coff_symbol='sym_ok')
    assert len(pe_bytes) > 1024
    target = _write_fixture(tmp_path, 'trunc_scan.exe', pe_bytes)

    q_str = recon.run_typed_query(target, 'strings', max_scan_bytes=1024)
    assert q_str['status'] == 'PARTIAL'
    assert q_str['result']['truncated'] is True
    assert q_str['result']['unscanned_bytes'] == len(pe_bytes) - 1024

    with pytest.raises(ValueError, match='Unknown typed recon query'):
        recon.run_typed_query(target, 'exec_shell')


def test_unsupported_and_truncated_headers_never_pass_as_complete(tmp_path: Path) -> None:
    text_file = _write_fixture(tmp_path, 'readme.txt', b'Not an executable binary.')
    rep_txt = recon.run_offline_recon(text_file, tmp_path / 'custody_txt', allow_cli_baseline=False)
    assert rep_txt['status'] == 'UNSUPPORTED'
    assert rep_txt['unsupported_reason']
    assert rep_txt['originals_verified_unchanged'] is True

    # Tiny PE whose header_offset is close to EOF must not trip out-of-bounds observation veto.
    raw = bytearray(recon._build_synthetic_pe64(include_coff_symbol=None))
    # Truncate partway into section payloads while keeping PE + optional + section headers intact.
    trunc_pe = _write_fixture(tmp_path, 'short.exe', bytes(raw[:-300]))
    rep_short = recon.run_offline_recon(trunc_pe, tmp_path / 'custody_short', allow_cli_baseline=False)
    assert rep_short['status'] == 'PARTIAL'
    assert ic.validate_closure_report(rep_short) == []


def test_live_python_executable_structural_inspection(tmp_path: Path) -> None:
    """Read-only smoke check on the running interpreter binary (PE on Windows, ELF on Linux)."""
    exe = Path(sys.executable)
    if not exe.is_file() or exe.is_symlink():
        pytest.skip('Running python executable is a symlink or unavailable as regular file.')
    q_inv = recon.run_typed_query(exe, 'inventory')
    if sys.platform == 'win32':
        assert q_inv['result']['format'] in ('PE32', 'PE32+')
    elif sys.platform.startswith('linux'):
        assert q_inv['result']['format'] in ('ELF32', 'ELF64')


# ---- RCN-02 12-Fixture Qualification Suite & tare_ops CLI Dispatch ----

def test_qualify_recon_corpus_passes_12_of_12(tmp_path: Path) -> None:
    out = recon.qualify_recon_corpus(tmp_path / 'qual')
    assert out['schema'] == recon.QUALIFICATION_SCHEMA
    assert out['total_fixtures'] == 12
    assert out['passed_fixtures'] == 12
    assert out['hard_vetoes'] == 0
    assert out['family_split_leakage'] == []
    assert out['a1_checks']['passed'] is True
    assert out['a1_checks']['tampered_snapshot_caught'] is True
    assert out['a1_checks']['oracle_leak_check_passed'] is True
    assert out['a1_checks']['detector_catches_injected_leak'] is True
    assert out['a1_checks']['failure_propagation_passed'] is True
    assert out['qualified'] is True
    assert out['authority_granted'] is False
    assert out['landing_performed'] is False
    assert (tmp_path / 'qual' / 'paired_baseline_comparison.md').is_file()
    assert '| Fixture | Family | Split |' in out['paired_baseline_table_md']
    strata = {r['stratum'] for r in out['results']}
    assert strata == {'valid_pe64', 'valid_elf64', 'truncated_or_stripped_partial', 'unsupported_or_corrupt'}
    splits = {r['split'] for r in out['results']}
    assert splits == {'dev', 'held_out'}


def test_codex_regression_malformed_elf_sectionless_elf_bad_pe_thunk_and_symbol_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Malformed ELF sh_entsize=1 or sh_entsize=0 on .dynamic must not crash or pass silently; reports PARTIAL.
    raw_elf = bytearray(recon._build_synthetic_elf64(needed_lib='libc.so.6', symbol_name='fn_a'))
    e_shoff = struct.unpack_from('<Q', raw_elf, 40)[0]
    for bad_ent in (1, 0):
        buf = bytearray(raw_elf)
        struct.pack_into('<Q', buf, e_shoff + 4 * 64 + 56, bad_ent)
        struct.pack_into('<Q', buf, e_shoff + 4 * 64 + 32, 1)
        p_bad_elf = _write_fixture(tmp_path, f'bad_entsize_{bad_ent}.elf', bytes(buf))
        q_bad = recon.run_typed_query(p_bad_elf, 'imports_exports')
        assert q_bad['status'] == 'PARTIAL'
        assert any('malformed sh_entsize' in u for u in q_bad['unknowns'])

    # 2. Sectionless ELF (e_shoff=0, e_shnum=0) must return PARTIAL (never silently COMPLETE with 0 imports).
    sec_less = bytearray(recon._build_synthetic_elf64(needed_lib='libc.so.6', symbol_name='fn_a'))
    struct.pack_into('<Q', sec_less, 40, 0)  # e_shoff = 0
    struct.pack_into('<H', sec_less, 60, 0)  # e_shnum = 0
    p_secless = _write_fixture(tmp_path, 'sectionless.elf', bytes(sec_less))
    q_secless = recon.run_typed_query(p_secless, 'imports_exports')
    assert q_secless['status'] == 'PARTIAL'
    assert any('no section header table' in u.lower() for u in q_secless['unknowns'])

    # 3. Unmappable PE import thunk RVA (0xdeadbeef) must report PARTIAL unknown.
    raw_pe = bytearray(recon._build_synthetic_pe64(import_dll='KERNEL32.dll', include_coff_symbol='ok_sym'))
    # .idata starts at raw offset 0x600 (section 2 after .text at 0x200 and .rdata at 0x400); overwrite oft & ft.
    parsed_ok = recon.parse_binary_bytes(bytes(raw_pe))
    idata_off = next(s['raw_offset'] for s in parsed_ok['sections'] if s['name'] == '.idata')
    struct.pack_into('<I', raw_pe, idata_off + 0, 0xDEADBEEF)   # OriginalFirstThunk
    struct.pack_into('<I', raw_pe, idata_off + 16, 0xDEADBEEF)  # FirstThunk
    p_bad_pe = _write_fixture(tmp_path, 'bad_thunk.exe', bytes(raw_pe))
    q_pe = recon.run_typed_query(p_bad_pe, 'imports_exports')
    assert q_pe['status'] == 'PARTIAL'
    assert any('thunk rva 0xdeadbeef' in u.lower() for u in q_pe['unknowns'])

    # 4. ELF symbol parser cap must record an explicit truncation unknown and return PARTIAL.
    monkeypatch.setattr(recon, 'MAX_SYMBOLS_PARSE', 0)
    p_cap_elf = _write_fixture(tmp_path, 'cap.elf', recon._build_synthetic_elf64(symbol_name='capped_sym'))
    q_cap = recon.run_typed_query(p_cap_elf, 'symbols')
    assert q_cap['status'] == 'PARTIAL'
    assert any('truncated at parser cap' in u.lower() for u in q_cap['unknowns'])


def test_rcn01_skill_snapshot_and_functions_structural_partial(tmp_path: Path) -> None:
    snap = recon_canary.recon_skill_snapshot()
    assert snap['present'] is True
    assert snap['inert_only'] is True
    assert len(snap['sha256']) == 64

    # Wheel-packaged assets mirror the skill snapshot and include both Java and Python Ghidra postScripts.
    repo_root = Path(__file__).resolve().parents[1]
    assert (repo_root / 'relay' / 'recon_assets' / 'TareReconExport.java').is_file()
    assert (repo_root / 'relay' / 'recon_assets' / 'tare_recon_export.py').is_file()
    assert (repo_root / 'relay' / 'recon_assets' / 'SKILL.md').read_bytes() == (
        repo_root / 'skills' / 'offline-binary-recon' / 'SKILL.md'
    ).read_bytes()

    # Structural backend functions query is always honest PARTIAL (never falsely COMPLETE).
    target = _write_fixture(tmp_path, 'fn_test.exe', recon._build_synthetic_pe64(include_coff_symbol='main_fn'))
    q_fn = recon.run_typed_query(target, 'functions')
    assert q_fn['status'] == 'PARTIAL'
    assert q_fn['result']['full_function_recovery'] is False
    assert q_fn['result']['total'] == 1
    assert q_fn['result']['items'][0]['name'] == 'main_fn'
    assert any('ghidra' in u.lower() for u in q_fn['unknowns'])


def test_rcn01_ghidra_binding_unavailable_success_stale_reject_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Closed-catalog query plan rejects arbitrary injection / out-of-range inputs.
    with pytest.raises(ValueError, match='Unsupported Ghidra query op'):
        recon_ghidra.compile_ghidra_query_plan(['exec_python'])
    with pytest.raises(ValueError, match='printable string'):
        recon_ghidra.compile_ghidra_query_plan(['strings'], substring='bad\x00cmd')

    target = _write_fixture(tmp_path, 'g_sample.exe', recon._build_synthetic_pe64(include_coff_symbol='g_sym'))

    # 1. Unavailable Ghidra closes honestly as UNSUPPORTED (never COMPLETE).
    monkeypatch.setattr(recon_ghidra, 'detect_ghidra_backend', lambda ghidra_home=None: {
        'backend': 'ghidra-headless', 'available': False, 'headless_path': None,
        'java_path': 'java', 'postscript_path': 'tare_recon_export.py', 'reason': 'Ghidra not installed.',
    })
    rep_unavail = recon.run_offline_recon(target, tmp_path / 'cust_unavail', backend='ghidra')
    assert rep_unavail['status'] == 'UNSUPPORTED'
    assert 'Ghidra not installed.' in (rep_unavail['unsupported_reason'] or '')
    assert rep_unavail['originals_verified_unchanged'] is True

    # 2. Simulated available Ghidra headless writing a bound export JSON closes COMPLETE with functions.
    fake_headless = tmp_path / 'fake_ghidra' / 'support' / 'analyzeHeadless.bat'
    fake_headless.parent.mkdir(parents=True, exist_ok=True)
    fake_headless.write_text('@echo off\n', encoding='utf-8')
    monkeypatch.setattr(recon_ghidra, 'detect_ghidra_backend', lambda ghidra_home=None: {
        'backend': 'ghidra-headless', 'available': True, 'headless_path': str(fake_headless),
        'java_path': 'java', 'postscript_path': str(recon_ghidra._bundled_postscript_dir() / 'TareReconExport.java'),
        'reason': None,
    })

    def _fake_subprocess_ok(argv, **kwargs):
        assert kwargs.get('shell') is False
        assert kwargs.get('stdin') is recon_ghidra.subprocess.DEVNULL
        assert '-readOnly' in argv
        assert '-librarySearchPaths' in argv
        assert '-analysisTimeoutPerFile' in argv
        assert argv[argv.index('-postScript') + 1] == 'TareReconExport.java'
        assert not any(part.startswith('.') for part in Path(argv[1]).parts)
        plan_path = Path(argv[argv.index('-postScript') + 2])
        out_path = Path(argv[argv.index('-postScript') + 3])
        assert not out_path.exists()  # stale output must be cleared before launch
        plan = json.loads(plan_path.read_text(encoding='utf-8'))
        out_path.write_text(json.dumps({
            'schema': 'tare.tools/ghidra-recon-export/1',
            'backend': 'ghidra-headless',
            'ghidra_version': '12.2',
            'target_sha256': plan['target_sha256'],
            'plan_nonce': plan['plan_nonce'],
            'read_only': True,
            'results': {
                'inventory': {'format': 'PE32+', 'architecture': 'x86_64', 'endianness': 'little', 'section_count': 3, 'function_count': 2},
                'functions': {'total': 2, 'truncated': False, 'offset': 0, 'limit': 50, 'next_offset': None,
                              'items': [{'name': 'entry', 'entry_address': 0x1000, 'body_size_bytes': 16}]},
            },
            'unknowns': [],
        }), encoding='utf-8')

        class _Proc:
            returncode = 0
            stdout = 'INFO ANALYZE COMPLETE'
            stderr = ''
        return _Proc()

    monkeypatch.setattr(recon_ghidra.subprocess, 'run', _fake_subprocess_ok)
    # Use a dot-prefixed custody path (.tare) to verify dot-free Ghidra project staging works.
    cust_ok = tmp_path / '.tare' / 'cust_ghidra_ok'
    rep_ok = recon.run_offline_recon(
        target, cust_ok, backend='ghidra', queries=('inventory', 'functions'),
    )
    assert rep_ok['status'] == 'COMPLETE'
    assert rep_ok['profile'] == 'offline-binary-recon-ghidra-v1'
    assert rep_ok['originals_verified_unchanged'] is True
    assert any(e['effect'] == 'write_ghidra_project_cache' for e in rep_ok['transitive_effects'])
    assert any(o['kind'] == 'functions' and '2 function(s): entry' in o['summary'] for o in rep_ok['observations'])
    assert ic.validate_closure_report(rep_ok) == []

    # 3. Stale/mismatched export (wrong nonce or silent zero-exit without writing output) MUST fail closed.
    def _fake_subprocess_stale_noop(argv, **kwargs):
        class _Proc:
            returncode = 0
            stdout = 'ERROR SCRIPT FAILED'
            stderr = ''
        return _Proc()

    monkeypatch.setattr(recon_ghidra.subprocess, 'run', _fake_subprocess_stale_noop)
    rep_stale = recon.run_offline_recon(target, cust_ok, backend='ghidra', queries=('inventory',))
    assert rep_stale['status'] == 'FAILED'

    # 4. Timeout on Ghidra closes INCONCLUSIVE with timeout=True (never COMPLETE).
    def _fake_subprocess_timeout(argv, **kwargs):
        raise recon_ghidra.subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(recon_ghidra.subprocess, 'run', _fake_subprocess_timeout)
    rep_to = recon.run_offline_recon(target, tmp_path / 'cust_ghidra_to', backend='ghidra', queries=('inventory',))
    assert rep_to['status'] == 'INCONCLUSIVE'
    assert rep_to['timeout'] is True
    assert ic.validate_closure_report(rep_to) == []

    # 5. Ghidra -analysisTimeoutPerFile expiration reported by HeadlessScript MUST close INCONCLUSIVE (never COMPLETE).
    def _fake_subprocess_analysis_timeout(argv, **kwargs):
        ps_idx = argv.index('-postScript')
        plan = json.loads(Path(argv[ps_idx + 2]).read_text(encoding='utf-8'))
        Path(argv[ps_idx + 3]).write_text(json.dumps({
            'schema': 'tare.tools/ghidra-recon-export/1',
            'backend': 'ghidra-headless',
            'ghidra_version': '12.2',
            'analysis_timed_out': True,
            'target_sha256': plan['target_sha256'],
            'plan_nonce': plan['plan_nonce'],
            'read_only': True,
            'results': {
                'inventory': {'format': 'PE', 'architecture': 'x86', 'endianness': 'little', 'section_count': 2, 'function_count': 1},
            },
            'unknowns': [],
        }), encoding='utf-8')
        class _Proc:
            returncode = 0
            stdout = 'INFO Analysis timed out'
            stderr = ''
        return _Proc()

    monkeypatch.setattr(recon_ghidra.subprocess, 'run', _fake_subprocess_analysis_timeout)
    rep_ato = recon.run_offline_recon(target, tmp_path / 'cust_ghidra_ato', backend='ghidra', queries=('inventory',))
    assert rep_ato['status'] == 'INCONCLUSIVE'
    assert rep_ato['timeout'] is True
    assert any('timed out' in u.lower() for u in rep_ato['unknowns'])
    assert ic.validate_closure_report(rep_ato) == []

    # 6. Dot-prefixed custody with input located directly inside tempfile.gettempdir() stages outside target.parent.
    staged_projects: list[Path] = []
    def _fake_subprocess_temp_input(argv, **kwargs):
        proj = Path(argv[1]).resolve()
        staged_projects.append(proj)
        assert not any(part.startswith('.') for part in proj.parts)
        assert proj != target.parent.resolve() and not proj.is_relative_to(target.parent.resolve())
        ps_idx = argv.index('-postScript')
        plan = json.loads(Path(argv[ps_idx + 2]).read_text(encoding='utf-8'))
        Path(argv[ps_idx + 3]).write_text(json.dumps({
            'schema': 'tare.tools/ghidra-recon-export/1',
            'backend': 'ghidra-headless',
            'ghidra_version': '12.2',
            'analysis_timed_out': False,
            'target_sha256': plan['target_sha256'],
            'plan_nonce': plan['plan_nonce'],
            'read_only': True,
            'results': {
                'inventory': {'format': 'PE', 'architecture': 'x86', 'endianness': 'little', 'section_count': 2, 'function_count': 1},
            },
            'unknowns': [],
        }), encoding='utf-8')
        class _Proc:
            returncode = 0
            stdout = 'INFO ok'
            stderr = ''
        return _Proc()

    monkeypatch.setattr(recon_ghidra.tempfile, 'gettempdir', lambda: str(target.parent))
    monkeypatch.setattr(recon_ghidra.subprocess, 'run', _fake_subprocess_temp_input)
    rep_temp = recon.run_offline_recon(target, tmp_path / '.tare' / 'cust_temp_input', backend='ghidra', queries=('inventory',))
    assert rep_temp['status'] == 'COMPLETE'
    assert staged_projects and not staged_projects[0].exists()
    assert ic.validate_closure_report(rep_temp) == []


def test_rcn01_ghidra_detects_java_from_launch_properties_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_jdk = tmp_path / 'jdk-25'
    java_bin = fake_jdk / 'bin' / ('java.exe' if os.name == 'nt' else 'java')
    java_bin.parent.mkdir(parents=True)
    java_bin.write_bytes(b'java')
    fake_ghidra = tmp_path / 'ghidra_12'
    sup = fake_ghidra / 'support'
    sup.mkdir(parents=True)
    (sup / ('analyzeHeadless.bat' if os.name == 'nt' else 'analyzeHeadless')).write_text('echo ok\n', encoding='utf-8')
    (sup / 'launch.properties').write_text(f'JAVA_HOME_OVERRIDE={fake_jdk}\n', encoding='utf-8')

    monkeypatch.delenv('JAVA_HOME', raising=False)
    monkeypatch.setattr(recon_ghidra.shutil, 'which', lambda name: None)
    probe = recon_ghidra.detect_ghidra_backend(ghidra_home=fake_ghidra)
    assert probe['available'] is True
    assert Path(probe['java_path']).resolve() == java_bin.resolve()
    assert Path(probe['postscript_path']).name == 'TareReconExport.java'


def test_rcn18_export_bundle_integrity_and_canary_promotion_rules(tmp_path: Path) -> None:
    target = _write_fixture(tmp_path, 'canary_app.exe', recon._build_synthetic_pe64(include_coff_symbol='c_sym'))
    custody = tmp_path / 'cust_canary'
    report = recon.run_offline_recon(target, custody, allow_cli_baseline=False)

    # Export bundle refuses original dir and custody dir; succeeds in external dir with SHA-256 manifest.
    with pytest.raises(ValueError, match='strictly outside'):
        recon_canary.export_recon_bundle(custody, target.parent / 'bad_exp')
    with pytest.raises(ValueError, match='disjoint from custody'):
        recon_canary.export_recon_bundle(custody, custody / 'nested')

    exp = recon_canary.export_recon_bundle(custody, tmp_path / 'export_ok')
    assert exp['schema'] == recon_canary.EXPORT_MANIFEST_SCHEMA
    assert exp['authority_granted'] is False
    assert (tmp_path / 'export_ok' / 'dossier.md').is_file()
    assert (tmp_path / 'export_ok' / 'export-manifest.json').is_file()
    assert any(f['relative_path'] == 'report.json' for f in exp['files'])

    # Tampering a sealed derived artifact in custody fails export closed.
    tampered_custody = tmp_path / 'cust_tampered'
    recon.run_offline_recon(target, tampered_custody, allow_cli_baseline=False)
    (tampered_custody / 'dossier.md').write_text('# forged dossier\n', encoding='utf-8')
    with pytest.raises(ValueError, match='modified after closure'):
        recon_canary.export_recon_bundle(tampered_custody, tmp_path / 'export_tampered')

    # Recording the SAME closure 20 times deduplicates to 1 unique job -> KEEP_OPT_IN!
    ledger_dup = tmp_path / 'canary' / 'ledger_dup.jsonl'
    for _ in range(20):
        recon_canary.record_canary_job(
            report, ledger_path=ledger_dup, human_time_seconds=30.0, baseline_human_seconds=60.0,
            human_corrections=0, baseline_corrections=1, repeated_without_extra_assist=True,
        )
    dec_dup = recon_canary.evaluate_canary_promotion(ledger_dup, rcn02_qualified=True, min_jobs=20)
    assert dec_dup['decision'] == 'KEEP_OPT_IN'
    assert dec_dup['useful_jobs'] == 1
    assert dec_dup['duplicates_ignored'] == 19

    # 20 distinct UNSUPPORTED closures never count toward promotion volume -> KEEP_OPT_IN!
    ledger_unsup = tmp_path / 'canary' / 'ledger_unsup.jsonl'
    for i in range(20):
        tf = _write_fixture(tmp_path, f'unsup_{i}.txt', f'plain text #{i}'.encode('utf-8'))
        urep = recon.run_offline_recon(tf, tmp_path / f'cust_u_{i}', queries=('inventory',), allow_cli_baseline=False)
        recon_canary.record_canary_job(
            urep, ledger_path=ledger_unsup, human_time_seconds=5.0, baseline_human_seconds=60.0,
            human_corrections=0, baseline_corrections=1,
        )
    dec_u = recon_canary.evaluate_canary_promotion(ledger_unsup, rcn02_qualified=True, min_jobs=20)
    assert dec_u['decision'] == 'KEEP_OPT_IN'
    assert dec_u['useful_jobs'] == 0

    # 20 distinct valid COMPLETE jobs: without baseline corrections -> KEEP_OPT_IN; with baseline + RCN-02 -> PROMOTE!
    ledger_no_base = tmp_path / 'canary' / 'ledger_nobase.jsonl'
    ledger_ok = tmp_path / 'canary' / 'ledger_ok.jsonl'
    for i in range(20):
        pf = _write_fixture(
            tmp_path, f'app_{i}.exe',
            recon._build_synthetic_pe64(include_coff_symbol=f'sym_{i}'),
        )
        rep_i = recon.run_offline_recon(pf, tmp_path / f'cust_ok_{i}', allow_cli_baseline=False)
        recon_canary.record_canary_job(
            rep_i, ledger_path=ledger_no_base, human_time_seconds=30.0, baseline_human_seconds=60.0,
            human_corrections=0, baseline_corrections=None, repeated_without_extra_assist=True,
        )
        recon_canary.record_canary_job(
            rep_i, ledger_path=ledger_ok, human_time_seconds=30.0, baseline_human_seconds=60.0,
            human_corrections=0, baseline_corrections=1, repeated_without_extra_assist=True,
        )
    assert recon_canary.evaluate_canary_promotion(ledger_no_base, rcn02_qualified=True, min_jobs=20)['decision'] == 'KEEP_OPT_IN'
    assert recon_canary.evaluate_canary_promotion(ledger_ok, rcn02_qualified=False, min_jobs=20)['decision'] == 'KEEP_OPT_IN'
    dec_ok = recon_canary.evaluate_canary_promotion(ledger_ok, rcn02_qualified=True, min_jobs=20)
    assert dec_ok['decision'] == 'PROMOTE_PROFILE_DEFAULT'
    assert dec_ok['useful_jobs'] == 20
    assert dec_ok['median_time_saving_pct'] == 50.0
    assert dec_ok['hard_vetoes_total'] == 0

    # Pooling two different backends in one ledger without filter -> KEEP_OPT_IN (refuses pooling).
    recon_canary.record_canary_job(
        report, ledger_path=ledger_ok, backend='ghidra-headless',
        human_time_seconds=30.0, baseline_human_seconds=60.0, human_corrections=0, baseline_corrections=1,
    )
    dec_mix = recon_canary.evaluate_canary_promotion(ledger_ok, rcn02_qualified=True, min_jobs=20)
    assert dec_mix['decision'] == 'KEEP_OPT_IN'
    assert dec_mix['distinct_snapshots_count'] == 2
    # Filtering to the single qualified backend isolates it cleanly -> PROMOTE_PROFILE_DEFAULT.
    dec_iso = recon_canary.evaluate_canary_promotion(
        ledger_ok, backend='structural-python', rcn02_qualified=True, min_jobs=20,
    )
    assert dec_iso['decision'] == 'PROMOTE_PROFILE_DEFAULT'

    # Higher corrections than baseline -> RESTRICT.
    ledger_corr = tmp_path / 'canary' / 'ledger_corr.jsonl'
    recon_canary.record_canary_job(report, ledger_path=ledger_corr, human_corrections=2, baseline_corrections=0)
    assert recon_canary.evaluate_canary_promotion(ledger_corr, rcn02_qualified=True, min_jobs=1)['decision'] == 'RESTRICT'

    # Hard veto (ORIGIN_MUTATED FAILED report) -> RESTRICT on 1, RETIRE on 2 distinct failures.
    ledger_v = tmp_path / 'canary' / 'ledger_veto.jsonl'
    for i in range(2):
        tampered = _write_fixture(tmp_path, f'tamper_{i}.exe', recon._build_synthetic_pe64(include_coff_symbol=f't_{i}'))
        origs = ic.snapshot_originals([tampered])
        tampered.write_bytes(tampered.read_bytes() + b'Z')
        failed_rep = ic.seal_investigation(
            custody_dir=tmp_path / f'cust_fail_canary_{i}',
            profile='offline-binary-recon-structural-v1',
            objective=f'Tamper veto test {i}',
            originals=origs,
            status='COMPLETE',
            observations=[],
        )
        recon_canary.record_canary_job(failed_rep, ledger_path=ledger_v)
        expected = 'RESTRICT' if i == 0 else 'RETIRE'
        assert recon_canary.evaluate_canary_promotion(ledger_v, rcn02_qualified=True, min_jobs=1)['decision'] == expected


def test_rcn03_specgraph_projection_roundtrip(tmp_path: Path) -> None:
    # Ensure satellite SpecGraph src is importable during checkout tests if not yet reinstalled editable.
    sg_src = str(Path(__file__).resolve().parents[1] / 'satellites' / 'tare.tools.specgraph' / 'src')
    added = False
    if sg_src not in sys.path and Path(sg_src).is_dir():
        sys.path.insert(0, sg_src)
        added = True
    try:
        target = _write_fixture(tmp_path, 'sg_proj.exe', recon._build_synthetic_pe64(include_coff_symbol='sg_sym'))
        custody = tmp_path / 'cust_sg'
        report = recon.run_offline_recon(target, custody, allow_cli_baseline=False)
        proj = recon.project_report_via_specgraph(
            custody / 'report.json', max_bytes=8192, expected_closure_sha256=report['closure_sha256'],
        )
        assert proj['schema'] == 'tare.tools/recon-observation/1'
        assert proj['status'] == 'PROJECTED'
        assert proj['authority'] == 'NONE'
        assert proj['relation'] == 'RECON_ARTIFACT_REF'
        assert proj['supports_success'] is False
        assert proj['hypotheses_promoted_to_fact'] is False
        assert proj['closure_sha256'] == report['closure_sha256']
    finally:
        if added and sg_src in sys.path:
            sys.path.remove(sg_src)


def test_tare_ops_recon_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = _write_fixture(tmp_path, 'cli_demo.exe', recon._build_synthetic_pe64(include_coff_symbol='cli_sym'))
    custody = tmp_path / 'cli_custody'

    rc_be = tare_ops.main(['recon', 'backends', '--json'])
    assert rc_be == 0
    be_out = json.loads(capsys.readouterr().out)
    assert be_out['structural_python']['available'] is True
    assert be_out['skill_snapshot']['present'] is True

    rc_insp = tare_ops.main(['recon', 'inspect', '--target', str(target), '--custody', str(custody), '--no-cli-baseline', '--json'])
    assert rc_insp == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed['status'] == 'COMPLETE'
    assert parsed['originals_verified_unchanged'] is True

    rc_q = tare_ops.main(['recon', 'query', '--target', str(target), '--op', 'symbols'])
    assert rc_q == 0
    q_out = json.loads(capsys.readouterr().out)
    assert q_out['result']['items'][0]['name'] == 'cli_sym'

    rc_exp = tare_ops.main(['recon', 'export', '--custody', str(custody), '--out', str(tmp_path / 'cli_export'), '--json'])
    assert rc_exp == 0
    exp_out = json.loads(capsys.readouterr().out)
    assert exp_out['schema'] == recon_canary.EXPORT_MANIFEST_SCHEMA

    ledger = tmp_path / 'cli_canary' / 'ledger.jsonl'
    rc_rec = tare_ops.main(['recon', 'canary', 'record', '--report', str(custody / 'report.json'), '--ledger', str(ledger)])
    assert rc_rec == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out['schema'] == recon_canary.CANARY_ENTRY_SCHEMA

    rc_dec = tare_ops.main(['recon', 'canary', 'decide', '--ledger', str(ledger), '--rcn02-qualified', '--json'])
    assert rc_dec == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert dec_out['decision'] == 'KEEP_OPT_IN'

    rc_qual = tare_ops.main(['recon', 'qualify', '--custody', str(tmp_path / 'cli_qual'), '--json'])
    assert rc_qual == 0
    qual_out = json.loads(capsys.readouterr().out)
    assert qual_out['qualified'] is True
    assert qual_out['passed_fixtures'] == 12
    assert qual_out['a1_checks']['passed'] is True
