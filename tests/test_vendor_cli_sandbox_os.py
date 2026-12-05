"""OS integration tests for vendor CLI OS transport sandbox (ISO-W6)."""
from __future__ import annotations

from pathlib import Path

import pytest

from relay import command_protection, native_diagnostics, native_generation, project_permissions, turn_engine


def test_vendor_cli_sandbox_status_modes_and_probe_handling(monkeypatch):
    monkeypatch.setenv('TARE_VENDOR_CLI_SANDBOX', 'off')
    probed = []
    monkeypatch.setattr(command_protection, '_probe_vendor_cli_sandbox_cached', lambda: probed.append(1) or {'available': True})
    off = command_protection.vendor_cli_sandbox_status()
    assert off == {
        'mode': 'off', 'available': False, 'backend': None, 'network': None,
        'env_scrubbed': True, 'reason': 'disabled_by_config',
    }
    assert probed == []

    monkeypatch.setenv('TARE_VENDOR_CLI_SANDBOX', 'required')
    monkeypatch.setattr(
        command_protection, '_probe_vendor_cli_sandbox_cached',
        lambda: {'available': True, 'backend': 'windows-mxc', 'network': 'public-egress', 'reason': None},
    )
    req = command_protection.vendor_cli_sandbox_status()
    assert req == {
        'mode': 'required', 'available': True, 'backend': 'windows-mxc',
        'network': 'public-egress', 'env_scrubbed': True, 'reason': None,
    }

    monkeypatch.setenv('TARE_VENDOR_CLI_SANDBOX', 'bogus')
    invalid = command_protection.vendor_cli_sandbox_status()
    assert invalid['mode'] == 'invalid'
    assert invalid['available'] is False
    assert invalid['env_scrubbed'] is True
    assert 'sandbox_mode' in invalid['reason']


@pytest.mark.parametrize(
    'status,expected_fragments',
    [
        (
            {'mode': 'auto', 'available': True, 'backend': 'windows-mxc', 'network': 'public-egress',
             'env_scrubbed': True, 'reason': None},
            ('Vendor CLIs (Claude Code, Codex, AGY): in the Windows sandbox (windows-mxc, public-egress',
             'Tailscale blocked', 'environment scrubbed'),
        ),
        (
            {'mode': 'required', 'available': True, 'backend': 'linux-bwrap', 'network': 'host-egress',
             'env_scrubbed': True, 'reason': None},
            ('Vendor CLIs (Claude Code, Codex, AGY): in the Linux sandbox (linux-bwrap, host-egress',
             'credential and cross-vendor masks', 'Mode: required (fails closed if unavailable).'),
        ),
        (
            {'mode': 'off', 'available': False, 'backend': None, 'network': None,
             'env_scrubbed': True, 'reason': 'disabled_by_config'},
            ('OS sandbox off (TARE_VENDOR_CLI_SANDBOX=off)', 'environment scrubbed'),
        ),
        (
            {'mode': 'required', 'available': False, 'backend': None, 'network': None,
             'env_scrubbed': True, 'reason': 'mxc_dll_init_failed: exit 3221225794'},
            ('OS sandbox required (TARE_VENDOR_CLI_SANDBOX=required)', 'CLI_SANDBOX_UNAVAILABLE',
             'mxc_dll_init_failed'),
        ),
        (
            {'mode': 'auto', 'available': False, 'backend': None, 'network': None,
             'env_scrubbed': True, 'reason': 'bwrap_userns_refused'},
            ('not OS-sandboxed on this host', 'environment scrubbed', 'bwrap_userns_refused'),
        ),
    ],
)
def test_permissions_view_surfaces_honest_vendor_cli_isolation(tmp_path, monkeypatch, status, expected_fragments):
    project = tmp_path / 'repo'
    project.mkdir()
    monkeypatch.setattr(command_protection, 'vendor_cli_sandbox_status', lambda: dict(status))
    view = project_permissions.permissions_view(tmp_path / 'prefs', project, tmp_path / 'control')
    text = view['effective_text']
    for fragment in expected_fragments:
        assert fragment in text


def test_native_diagnostics_doctor_reports_vendor_cli_sandbox_status(monkeypatch):
    status = {
        'mode': 'auto', 'available': True, 'backend': 'windows-mxc',
        'network': 'public-egress', 'env_scrubbed': True, 'reason': None,
    }
    monkeypatch.setattr(command_protection, 'vendor_cli_sandbox_status', lambda: dict(status))
    report = native_diagnostics.doctor()
    assert report['vendor_cli_sandbox'] == status


def test_inference_client_passes_resolved_sandbox_mode_to_vendor_cli_client(tmp_path, monkeypatch):
    from compute_plane.native_models import ModelProfile

    monkeypatch.setenv('TARE_VENDOR_CLI_SANDBOX', 'required')
    monkeypatch.setattr('relay.execution_scope.require', lambda dep: None)
    monkeypatch.setattr('relay.environment.allows', lambda dep: (True, None))
    fake_exe = tmp_path / 'claude.exe'
    fake_exe.write_bytes(b'bin')
    profile = ModelProfile(
        protocol='vendor-cli', endpoint='cli://claude', model='claude-sonnet-5-5',
        context_window=200000, output_tokens=8192, source='test',
    )
    deployment = {
        'id': 'claude-cli-test',
        'native_profile': {
            'protocol': 'vendor-cli', 'endpoint': 'cli://claude', 'model': 'claude-sonnet-5-5',
            'context_window': 200000, 'output_tokens': 8192,
        },
        'native_cli': {'executable': str(fake_exe), 'version': '2.1.325'},
        'native_counter_protocol': 'utf8-envelope-estimate-v1',
    }
    client = native_generation.inference_client(deployment, profile, credential=lambda: None)
    assert client.sandbox_mode == 'required'

    explicit_client = native_generation.inference_client(
        deployment, profile, credential=lambda: None, sandbox_mode='off',
    )
    assert explicit_client.sandbox_mode == 'off'


def test_turn_engine_cli_env_strips_ambient_cloud_and_vcs_secrets(monkeypatch):
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'aws-os-secret')
    monkeypatch.setenv('GITHUB_TOKEN', 'ghp-os-secret')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-os-secret')
    monkeypatch.setenv('NPM_TOKEN', 'npm-os-secret')
    monkeypatch.setenv('TARE_API_KEY', 'tare-os-secret')
    env = turn_engine.cli_env()
    for secret in ('AWS_SECRET_ACCESS_KEY', 'GITHUB_TOKEN', 'OPENAI_API_KEY', 'NPM_TOKEN', 'TARE_API_KEY'):
        assert secret not in env
    assert 'PATH' in env or 'Path' in env


def test_turn_engine_vision_see_fails_closed_when_sandbox_required(tmp_path, monkeypatch):
    img = tmp_path / 'sample.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n')
    monkeypatch.setenv('TARE_VENDOR_CLI_SANDBOX', 'required')
    dispatched = []
    monkeypatch.setattr(turn_engine, '_run_cancellable_subprocess', lambda *a, **k: dispatched.append((a, k)))
    deployment = {
        'id': 'claude-vision',
        'native_profile': {'protocol': 'vendor-cli', 'endpoint': 'cli://claude', 'model': 'claude-sonnet-5-5'},
        'native_cli': {'executable': str(tmp_path / 'claude.exe'), 'version': '2.1.325'},
    }
    with pytest.raises(RuntimeError, match='CLI_SANDBOX_UNAVAILABLE'):
        turn_engine.see(deployment, [img], 'Describe image')
    assert dispatched == []


def test_cli_discovery_login_and_agy_listing_scrub_ambient_secrets(tmp_path, monkeypatch):
    from relay import cli_discovery

    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'aws-disc-secret')
    monkeypatch.setenv('GITHUB_TOKEN', 'gh-disc-secret')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex-home'))
    captured = []

    class _Done:
        returncode = 0
        stdout = '{"loggedIn": true}'

    def fake_run(argv, **kwargs):
        captured.append((argv, kwargs))
        return _Done()

    monkeypatch.setattr(cli_discovery.subprocess, 'run', fake_run)
    assert cli_discovery.logged_in('cli://claude', str(tmp_path / 'claude.exe')) is True
    assert len(captured) == 1
    env = captured[0][1]['env']
    assert 'AWS_SECRET_ACCESS_KEY' not in env
    assert 'GITHUB_TOKEN' not in env
    assert 'CODEX_HOME' not in env
