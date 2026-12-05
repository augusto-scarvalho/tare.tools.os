"""Tests for RCN-00 investigative closure contract and offline structural binary recon (RCN-02 / RCN-03)."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import sys

import pytest

from relay import investigative_closure as ic
from relay import offline_recon as recon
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
    assert out['qualified'] is True
    assert out['authority_granted'] is False
    assert out['landing_performed'] is False
    strata = {r['stratum'] for r in out['results']}
    assert strata == {'valid_pe64', 'valid_elf64', 'truncated_or_stripped_partial', 'unsupported_or_corrupt'}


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


def test_tare_ops_recon_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = _write_fixture(tmp_path, 'cli_demo.exe', recon._build_synthetic_pe64(include_coff_symbol='cli_sym'))
    custody = tmp_path / 'cli_custody'

    rc_insp = tare_ops.main(['recon', 'inspect', '--target', str(target), '--custody', str(custody), '--no-cli-baseline', '--json'])
    assert rc_insp == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed['status'] == 'COMPLETE'
    assert parsed['originals_verified_unchanged'] is True

    rc_q = tare_ops.main(['recon', 'query', '--target', str(target), '--op', 'symbols'])
    assert rc_q == 0
    q_out = json.loads(capsys.readouterr().out)
    assert q_out['result']['items'][0]['name'] == 'cli_sym'

    rc_qual = tare_ops.main(['recon', 'qualify', '--custody', str(tmp_path / 'cli_qual'), '--json'])
    assert rc_qual == 0
    qual_out = json.loads(capsys.readouterr().out)
    assert qual_out['qualified'] is True
    assert qual_out['passed_fixtures'] == 12
