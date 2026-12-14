"""Find installed vendor CLIs and offer their qualified profiles, without spending a call.

A CLI is 'found' when installed and 'ready' once it answered a proof the owner asked for (tare setup --prove,
/setup): one real, tiny generation through the normal inference path, cached per executable file.
Codex models come from Codex's own per-account cache (~/.codex/models_cache.json) when it
exists, otherwise from the shipped templates. Claude Code has no listing: a model id that one of its family aliases
resolves to and no template names yet is offered too (alias_models), read once per executable file. AGY lists its
models (`agy models`, per account): a newer version of a line its templates have, or a known Google line
without an AGY template yet (while explicitly excluding AGY Orchestrator meta-agents), is offered too
(agy_profiles), read again when the file changes or the reading is a day old. A model a CLI lists is
mirrored to that vendor's API too (api_mirror) when it is newer than the bundled API profiles of its line or
belongs to a known unbundled line, once the API's own list confirms it: the CLIs are the whitelist, the API's list only a check.
Discovery keeps the profiles it wrote current (the
cache records each written file's hash); a profile the user wrote or edited is never replaced.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from compute_plane.managed_process import host_executable
import subprocess
import tempfile
import urllib.request
from urllib.parse import urlsplit

from packaging.version import InvalidVersion, Version

from .relay_io import sha256_hex, write_json_atomic

TEMPLATES = Path(__file__).with_name('native_deployments')/'vendor_cli_templates.json'
# Name on PATH, then the vendors' default Windows install folders.
LOCATIONS = {
    'cli://claude': ('claude', ['%USERPROFILE%/.local/bin/claude.exe',
                                '%APPDATA%/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe']),
    'cli://codex': ('codex', ['%LOCALAPPDATA%/Programs/OpenAI/Codex/bin/codex.exe']),
    'cli://agy': ('agy', ['%LOCALAPPDATA%/agy/bin/agy.exe']),
}
ACK_PROFILE = {'cli://claude': 'claude-opus-5-5-cli', 'cli://codex': 'codex-cli', 'cli://agy': 'agy-cli'}
LABEL = {'cli://claude': 'Claude CLI', 'cli://codex': 'Codex CLI', 'cli://agy': 'AGY CLI'}


def locate(endpoint):
    name, known = LOCATIONS[endpoint]
    found = host_executable(name)
    for path in [found, *map(os.path.expandvars, known)]:
        # The Kernel refuses .cmd/.bat shims: arguments would pass through cmd.exe.
        if path and Path(path).is_file() and Path(path).suffix.lower() not in {'.cmd', '.bat'}:
            # Keep the launcher path as found: resolving it follows Codex's link into a versioned
            # release folder, and the profile then keeps running that release after updates.
            return os.path.abspath(path)
    return None


def deployment(template, executable):
    value = json.loads(json.dumps(template))
    value['native_cli'] = {'executable': executable, **value['native_cli']}
    return value


def _codex_version(value):
    try:
        return Version(str(value))
    except InvalidVersion:
        return None


def _codex_record(model, *, for_profile):
    if not isinstance(model, dict) or not isinstance(model.get('slug'), str) or not model['slug']:
        return False
    if not isinstance(model.get('visibility'), str):
        return False
    if not for_profile or model['visibility'] != 'list' or not model['slug'].startswith('gpt-'):
        return True
    levels = model.get('supported_reasoning_levels')
    return (type(model.get('context_window')) is int and model['context_window'] > 0
            and isinstance(levels, list) and all(isinstance(level, dict) for level in levels))


def _codex_login_stamp(home, data):
    """A cache identity can vary between clients. Compare login file metadata without opening the file."""
    try:
        stat = (home/'auth.json').stat()
    except OSError:  # A keyring-backed login has no file to compare.
        return sha256_hex(json.dumps(data.get('identity'), sort_keys=True))
    return sha256_hex(f'{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}')


def codex_models(cache, executable=None):
    """Use one snapshot for CLI profiles and API mirrors. Older clients can overwrite the shared Codex file."""
    home = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    home_key = sha256_hex(os.path.normcase(str(home.resolve())))
    held = cache.get('codex_catalog') or {}
    if (not isinstance(held, dict) or held.get('home') != home_key or not isinstance(held.get('ids'), list)
            or (executable and held.get('fingerprint') != fingerprint(executable))):
        held = {}
    try:
        data = json.loads((home/'models_cache.json').read_text(encoding='utf-8'))
        models = data['models']
    except (OSError, ValueError, KeyError, TypeError):
        models = None
    if not (isinstance(models, list) and models and all(
            _codex_record(m, for_profile=bool(executable or held)) for m in models)):
        return {'keep': bool(held), 'ids': held.get('ids', []), 'models': None}
    login = _codex_login_stamp(home, data)
    previous = _codex_version(held.get('version')) if held.get('login') == login else None
    version = _codex_version(data.get('client_version'))
    if previous and (not version or version < previous):
        return {'keep': True, 'ids': held['ids'], 'models': None}
    ids = [m['slug'] for m in models if m.get('visibility') == 'list']
    if executable:
        # Save only the names needed for replacement suggestions. Exact records stay in managed CLI profiles.
        cache['codex_catalog'] = {'fingerprint': fingerprint(executable), 'home': home_key, 'login': login,
                                  'version': str(version) if version else None, 'ids': ids}
    return {'models': models, 'ids': ids}


def codex_slugs():
    """Use the same client-version rule for the model picker as for discovery."""
    reading = codex_models(_read_cache())
    return reading['ids'] if reading['models'] or reading.get('keep') else None


def claude_aliases(executable):
    """Which model id each Claude Code family alias resolves to, read with zero tokens (four CLI starts)."""
    from compute_plane.vendor_guidance import claude_models
    from .vendor_models import LINES
    return claude_models(executable, [r['claude_code_alias'] for r in LINES.values() if 'claude_code_alias' in r])


def alias_models(cache, executable):
    """The alias reading of this executable file: taken once, then kept in the cache until the file changes. A
    reading that fails is kept as empty (the templates alone are used) so a broken CLI is not started on every
    discovery; the next Claude Code update reads again."""
    held = cache.get('claude_aliases')
    if not (isinstance(held, dict) and held.get('fingerprint') == fingerprint(executable)):
        try:
            reading = claude_aliases(executable)
            held = {'cli_version': reading['cli_version'], 'models': reading['models']}
        except Exception:
            held = {'cli_version': '', 'models': {}}
        held['fingerprint'] = fingerprint(executable)
        cache['claude_aliases'] = held
    return held


def alias_profiles(wanted, reading):
    """Profiles for the models Claude Code's aliases resolve to that are a newer version of a line the templates
    have (claude-fable-5-3 beside claude-fable-5-2-cli), copied from that line's newest template."""
    from .vendor_models import line, parse
    found = {}
    models = reading.get('models') if isinstance(reading.get('models'), dict) else {}
    for alias, model in sorted(models.items()):
        # The id becomes a file name: only claude-<line>-<one or two numbers>.
        if not isinstance(model, str) or not re.fullmatch(r'claude-[a-z]+-\d+(-\d+)?', model) or not line(model):
            continue
        vendor, name, version = parse(model)
        same = {n: parse(t['native_profile']['model'])[2] for n, t in wanted.items()
                if parse(t['native_profile']['model'])[:2] == (vendor, name)}
        if not same or version <= max(same.values()):
            continue
        base = max(same, key=lambda n: (same[n], n))  # claude-opus-5-5-cli before the claude-cli base
        value = deepcopy(wanted[base])
        value['id'] = model+'-cli'
        value['model'] = value['native_profile']['model'] = model
        value['native_profile'].pop('expected_response_model', None)
        value['native_profile']['source'] = (f"Claude Code {reading.get('cli_version')} alias reading ({alias} -> {model}), "
                                             f"copied from {base}; account availability unchecked")
        found[value['id']] = value
    return found


def _agy_orchestrator(model_id, display=''):
    """AGY Orchestrator meta-agents overlap tare's own coordinator/workflow and are never admitted as model routes."""
    return ('orchestrator' in (model_id or '').casefold()
            or (display or '').strip().casefold().startswith('orchestrator'))


class _AgyListing(list):
    """Filtered AGY model IDs, remembering whether `agy models` emitted any model rows before Orchestrator filtering."""

    def __init__(self, items=(), *, saw_rows=False):
        super().__init__(items)
        self.saw_rows = saw_rows


def agy_listing(executable):
    """The model ids `agy models` prints for the signed-in account (no model call): one 'id<TAB>Display' per line."""
    from compute_plane.vendor_cli_sandbox import strict_cli_env
    done = subprocess.run([executable, 'models'], capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, cwd=str(Path(executable).absolute().parent),
                          env=strict_cli_env('cli://agy'))
    if done.returncode:
        raise OSError(f'agy models exited {done.returncode}')
    ids, saw_rows = [], False
    for line_text in done.stdout.splitlines():
        if '\t' not in line_text:
            continue
        model_id, _, display = line_text.partition('\t')
        model_id = model_id.strip()
        if _agy_orchestrator(model_id, display):
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', model_id):
                saw_rows = True
            continue
        # The id becomes a profile name: lowercase letters, digits, dots and hyphens only.
        if re.fullmatch(r'[a-z0-9][a-z0-9.-]*', model_id):
            saw_rows = True
            ids.append(model_id)
    return _AgyListing(ids, saw_rows=saw_rows)


def agy_models(cache, executable):
    """The `agy models` reading, kept in the cache and taken again when the executable file changes or the last
    attempt is a day old (the list depends on the account too). An attempt that fails, or produces no recognizable
    rows, keeps the last ids while counting as the attempt; a valid reading whose rows were all excluded (for example,
    Orchestrator-only output) clears the cached ids so retired profiles are removed. `read_at` moves only when the
    ids change, so a profile's source does not change every day."""
    held = cache.get('agy_models')
    held = held if isinstance(held, dict) else {}
    now = datetime.now(timezone.utc)
    try:
        fresh = held.get('fingerprint') == fingerprint(executable) and now - datetime.fromisoformat(held['checked_at']) < timedelta(days=1)
    except (KeyError, TypeError, ValueError):
        fresh = False
    if not fresh:
        try:
            ids = agy_listing(executable)
        except Exception:
            ids = None
        held = {'ids': held.get('ids') or [], 'read_at': held.get('read_at', ''), 'fingerprint': fingerprint(executable),
                'checked_at': now.isoformat()}
        if ids is not None and (ids or getattr(ids, 'saw_rows', False)):
            cleaned = list(ids)
            if sorted(cleaned) != sorted(held['ids']):
                held['read_at'] = now.isoformat()
            held['ids'] = cleaned
        cache['agy_models'] = held
    return held


def agy_profiles(wanted, reading):
    """Profiles for the AGY models that are either a newer version of a line the templates have (gemini-4.1-argon
    beside agy-gemini-4-argon-cli) or the newest listed version of a known Google line without an AGY template yet
    (gemini-4-carbon, gemini-4-neon), copied from that line's newest template or the newest Google AGY template. AGY
    Orchestrator meta-agents are ignored, and the effort map keeps only the efforts the template maps (the Kernel takes
    only those)."""
    from .vendor_models import AGY_EFFORT, line, origin_line, parse
    efforts = {}
    for i in reading.get('ids') or []:
        if _agy_orchestrator(i):
            continue
        if AGY_EFFORT.search(i):
            efforts.setdefault(AGY_EFFORT.sub('', i), set()).add(AGY_EFFORT.search(i)[1])
    found = {}
    google_templates = {
        n: parse(AGY_EFFORT.sub('', t['native_profile']['model']))[2]
        for n, t in wanted.items()
        if (line(t['native_profile']['model']) or {}).get('vendor') == 'Google'
    }
    for base, listed in sorted(efforts.items()):
        known = origin_line(f'{base}-high', 'cli://agy')
        if not known:
            continue
        vendor, name, version = parse(base)
        same = {n: parse(AGY_EFFORT.sub('', t['native_profile']['model']))[2] for n, t in wanted.items()
                if parse(AGY_EFFORT.sub('', t['native_profile']['model']))[:2] == (vendor, name)}
        if same:
            if version <= max(same.values()):
                continue
            template = max(same, key=lambda n: (same[n], n))
        else:
            if known['vendor'] != 'Google' or not google_templates:
                continue
            max_listed = max(parse(b)[2] for b in efforts if parse(b)[:2] == (vendor, name))
            if version < max_listed:
                continue
            template = max(google_templates, key=lambda n: (google_templates[n], n))
        value = deepcopy(wanted[template])
        mapped = [e for e in value['native_reasoning_models'] if e in listed]
        params = json.loads(value['native_profile'].get('parameters_json') or '{}')
        if not mapped:
            continue
        effort = params.get('effort')
        rule = f"the template's effort {effort}"
        if effort not in mapped:  # nearest listed effort, the lower one on a tie
            order = ('low', 'medium', 'high', 'xhigh', 'max')
            effort = min(mapped, key=lambda e: (abs(order.index(e)-order.index(params.get('effort', 'high'))), order.index(e)))
            rule = f"nearest listed effort {effort}, the template's {params.get('effort')} is not listed"
        params['effort'] = effort
        value['id'] = f'agy-{base.replace(".", "-")}-cli'
        value['model'] = value['native_profile']['model'] = f'{base}-{effort}'
        value['native_profile']['parameters_json'] = json.dumps(params, separators=(',', ':'))
        value['native_reasoning_models'] = {e: f'{base}-{e}' for e in mapped}
        value['native_profile'].pop('expected_response_model', None)
        value['native_profile']['source'] = (f"Exact model IDs from agy models {reading.get('read_at', '')[:10]}, copied from "
                                             f"{template}, {rule}; account availability unchecked")
        found[value['id']] = value
    return found


# vendor -> (bundled base API profile, what its naming drops from a model id, the CLI that whitelists the vendor)
API = {'Anthropic': ('claude-api', 'claude-', 'Claude Code'), 'OpenAI': ('openai-api', '', 'Codex'),
       'Google': ('gemini-api', 'gemini-', 'AGY')}
# The only hosts a stored key is ever sent to (the bundled profiles' own endpoints).
API_HOSTS = ('api.anthropic.com', 'api.openai.com', 'generativelanguage.googleapis.com')


def cli_ids(endpoint, reading):
    """The model ids a CLI lists, as the API mirror's whitelist: Codex's catalogue slugs, the ids Claude Code's
    aliases resolve to, AGY's Gemini bases (the effort suffix stripped). Each CLI speaks for its own vendor only: a
    Claude model AGY carries is not AGY's to whitelist."""
    from .vendor_models import AGY_EFFORT
    if endpoint == 'cli://codex':
        own = 'gpt-'
        found = reading['ids']
    elif endpoint == 'cli://claude':
        own = 'claude-'
        found = list(((reading or {}).get('models') or {}).values())
    else:
        own = 'gemini-'
        found = [AGY_EFFORT.sub('', i) for i in (reading or {}).get('ids') or []
                 if AGY_EFFORT.search(i) and not _agy_orchestrator(i)]
    return {i for i in found if isinstance(i, str) and i.startswith(own)}


def api_key(name):
    """The stored key: environment, then the vault (the way native_routes.credential_available checks)."""
    from .native_generation import vault_secret
    return os.environ.get(name) or vault_secret(name)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect would carry the key's header to another host


def api_listing(deployment, key):
    """The ids of a vendor's own model list: one GET to the bundled profile's endpoint, over https and only to
    API_HOSTS, the key in a header (never in the URL), no redirect, 15 s. An error carries the class name only."""
    profile = deployment['native_profile']
    url = urlsplit(profile['endpoint'])
    if url.scheme != 'https' or url.hostname not in API_HOSTS:
        raise ValueError('api_list_host_not_allowed')
    anthropic = profile['protocol'] == 'anthropic-messages'
    headers = {'x-api-key': key, 'anthropic-version': '2023-06-01'} if anthropic else {'Authorization': 'Bearer '+key}
    request = urllib.request.Request(profile['endpoint']+'/models'+('?limit=1000' if anthropic else ''),
                                     headers={**headers, 'Accept': 'application/json', 'User-Agent': 'tare.tools'})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=15) as reply:
            data = json.loads(reply.read(4_000_000))['data']
        return sorted({m['id'].removeprefix('models/') for m in data if isinstance(m, dict) and isinstance(m.get('id'), str)})
    except Exception as exc:
        failure = type(exc).__name__
    raise OSError(f'{url.hostname} model list failed: {failure}')  # outside the handler: no chained text


def api_models(cache, vendor, deployment, key):
    """A vendor's API list, kept in the cache (ids only) and read at most once a day. An attempt that fails, or
    lists no id, keeps the last ids and counts as the attempt. `read_at` moves only when the ids change."""
    reads = cache.setdefault('api_models', {})
    held = reads.get(vendor) if isinstance(reads.get(vendor), dict) else {}
    now = datetime.now(timezone.utc)
    try:
        fresh = now - datetime.fromisoformat(held['checked_at']) < timedelta(days=1)
    except (KeyError, TypeError, ValueError):
        fresh = False
    if not fresh:
        try:
            ids = api_listing(deployment, key)
        except Exception:
            ids = None
        held = {'ids': held.get('ids') or [], 'read_at': held.get('read_at', ''), 'checked_at': now.isoformat()}
        if ids:
            if ids != held['ids']:
                held['read_at'] = now.isoformat()
            held['ids'] = ids
        reads[vendor] = held
    return held


def api_mirror(cache, listed, managed):
    """Profiles for a model a vendor's CLI lists that is either a newer version of a line than every bundled profile of
    that line on the vendor's API (openai-api-gpt-6-2-sol beside openai-api) or the newest listed version of a known
    line with no bundled API file yet (gemini-api-4-neon), once the API's own list has it; copied from that line's
    newest non-Pro bundled profile (or a same-vendor/same-class non-Pro profile when unbundled). Only with the vendor's
    key stored and its API not declined here: otherwise nothing is read or written for that vendor. Returns (profiles,
    {name prefix: endpoint} of the vendors checked), so a profile whose id a CLI or the API list no longer has is
    retired."""
    from .environment import allows
    from .execution_scope import is_pro
    from .native_catalog import LOCAL, bundled
    from .vendor_models import line, parse
    wanted, checked = {}, {}
    for vendor, (base, strip, cli) in API.items():
        # The id becomes a profile name; the pattern keeps parse() and the name safe.
        ids = {i for i in listed if re.fullmatch(r'[a-z0-9]+([.-][a-z0-9]+)*', i) and (line(i) or {}).get('vendor') == vendor}
        mine = [n for n in managed if n.startswith(base+'-')]
        bundle = {n: bundled(n) for n in LOCAL if n == base or n.startswith(base+'-')}
        top, sibling = {}, {}  # per line (family, name): its newest version, and its newest profile that is not Pro
        for name, value in bundle.items():
            family, version = parse(value['native_profile']['model'])[:2], parse(value['native_profile']['model'])[2]
            top[family] = max(top.get(family, ()), version)
            if not is_pro(value):
                sibling[family] = max(sibling.get(family, ((), '')), (version, name))
        newest_unbundled = {}
        for i in ids:
            family, version = parse(i)[:2], parse(i)[2]
            if family not in top and version > newest_unbundled.get(family, ((), None))[0]:
                newest_unbundled[family] = (version, i)
        candidates = {i for i in ids if parse(i)[:2] in top and parse(i)[2] > top[parse(i)[:2]]}
        candidates |= {model for _, model in newest_unbundled.values()}
        if not ids or not (candidates or mine):
            continue  # no CLI reading to judge by, or nothing to add or retire: no key read, no request
        deployment = bundle[base]
        if not allows(deployment)[0]:
            continue
        # Retiring what a CLI dropped needs no key: it is read only when there is an id to confirm.
        key = api_key(deployment['native_credential_env']) if candidates else None
        if candidates and not key:
            continue
        checked[base+'-'] = deployment['native_profile']['endpoint']
        held = api_models(cache, vendor, deployment, key) if candidates else {}
        for model in sorted(candidates & set(held.get('ids') or [])):
            family = parse(model)[:2]
            if family in sibling:
                template = sibling[family][1]
            else:
                want_class = (line(model) or {}).get('class')
                same_class = [n for n, v in bundle.items()
                              if not is_pro(v) and (line(v['native_profile']['model']) or {}).get('class') == want_class]
                template = max(same_class) if same_class else base
            value = deepcopy(bundle[template])
            value['id'] = f"{base}-{model.removeprefix(strip).replace('.', '-')}"
            value['model'] = value['native_profile']['model'] = model
            value['native_profile'].pop('expected_response_model', None)
            value['native_profile']['source'] = (f"Mirrors {model}, which {cli} lists; confirmed on the {vendor} API's own model "
                                                 f"list {held.get('read_at', '')[:10]}; limits and parameters copied from {template}")
            wanted[value['id']] = value
    return wanted, checked


def desired_profiles(templates, endpoint, executable, reading=None):
    wanted = {name: deployment(template, executable) for name, template in templates.items()
              if template['native_profile']['endpoint'] == endpoint}
    models = reading['models'] if endpoint == 'cli://codex' and reading else None
    if models:
        from .native_profiles import local_path
        from .native_generation import load_deployment
        from .vendor_models import expand
        # ponytail: the shipped Codex templates are only the fallback when Codex has no cache.
        wanted = {n: v for n, v in wanted.items() if not n.startswith('codex-cli')}
        bases = {'codex-cli': deployment(templates['codex-cli'], executable)}
        if local_path('codex-native').is_file():  # the owner's direct ChatGPT route: its models follow Codex too
            bases['codex-native'] = load_deployment(local_path('codex-native'))
        wanted.update(expand(bases, models))
    if endpoint == 'cli://claude' and reading:
        wanted.update(alias_profiles(wanted, reading))
    if endpoint == 'cli://agy' and reading:
        wanted.update(agy_profiles(wanted, reading))
    return wanted


def write_profile(name, value, managed):
    """Create, or replace a profile discovery wrote itself; returns 'added', 'updated' or None."""
    from .native_generation import load_deployment, MAX_DEPLOYMENT_BYTES
    from .native_profiles import local_path
    target = local_path(name)
    raw = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')
    if len(raw) > MAX_DEPLOYMENT_BYTES:
        raise ValueError('native_deployment_file_over_budget')
    digest = hashlib.sha256(raw).hexdigest()
    if target.exists():
        current = hashlib.sha256(target.read_bytes()).hexdigest()
        if current == digest:
            managed[name] = digest  # exactly what discovery writes: adopt it
            return None
        if managed.get(name) != current:
            return None  # written or edited by the user
    with tempfile.TemporaryDirectory(prefix='tare-cli-profile-') as folder:
        source = Path(folder)/'profile.json'
        source.write_bytes(raw)
        load_deployment(source)  # validate before it can replace anything
        target.parent.mkdir(parents=True, exist_ok=True)
        state = 'updated' if target.exists() else 'added'
        staged = target.with_suffix('.json.tmp')
        staged.write_bytes(raw)
        os.replace(staged, target)
    managed[name] = digest
    return state


def retire_profile(name, endpoint, managed):
    """Delete a profile discovery wrote for this CLI and no longer offers; user-edited files stay."""
    from .native_profiles import local_path
    target = local_path(name)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        managed.pop(name, None)
        return False
    if (hashlib.sha256(raw).hexdigest() != managed[name]
            or json.loads(raw)['native_profile']['endpoint'] != endpoint):
        return False
    target.unlink()
    managed.pop(name)
    return True


def acknowledge(value):
    """One real generation; (ready, reason)."""
    from .native_generation import generate_text, load_deployment
    with tempfile.TemporaryDirectory(prefix='tare-cli-ack-') as folder:
        path = Path(folder)/'profile.json'
        path.write_text(json.dumps(value), encoding='utf-8')
        loaded = load_deployment(path)
        ok, content, receipt = generate_text(loaded, loaded['native_profile']['model'],
                                             'Reply with exactly: OK', 120, attempt_label='cli-discovery')
        from .provider_spend import record_receipt
        record_receipt(loaded, receipt)
    if ok and content.strip():
        return True, ''
    return False, str(receipt.get('failure_class') or 'empty reply')[:200]


def cache_file():
    from .native_installation import storage_root
    return storage_root()/'cli-discovery.json'


def fingerprint(executable):
    stat = Path(executable).stat()
    return [executable, stat.st_size, stat.st_mtime_ns]


def _read_cache():
    try:
        cache = json.loads(cache_file().read_text(encoding='utf-8'))
        return cache if isinstance(cache, dict) else {}
    except (OSError, ValueError):
        return {}


def proven(endpoint, executable):
    """Record a CLI that answered a proof (tare setup --prove), so discovery offers its models."""
    cache = _read_cache()
    cache[endpoint] = {'fingerprint': fingerprint(executable), 'checked_at': datetime.now(timezone.utc).isoformat()}
    write_json_atomic(cache_file(), cache)


LOGIN = {'cli://codex': (['login', 'status'], 'codex login'), 'cli://claude': (['auth', 'status'], 'claude auth login')}


def logged_in(endpoint, executable):
    """Whether a CLI is signed in, asked locally (no model call, no quota); None when it cannot tell (AGY)."""
    if endpoint not in LOGIN:
        return None
    try:
        from compute_plane.vendor_cli_sandbox import strict_cli_env
        done = subprocess.run([executable, *LOGIN[endpoint][0]], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL, cwd=str(Path(executable).absolute().parent),
                              env=strict_cli_env(endpoint))
    except (OSError, subprocess.SubprocessError):
        return None
    if endpoint == 'cli://claude':
        try:
            return json.loads(done.stdout).get('loggedIn') is True
        except ValueError:
            return None
    return done.returncode == 0


def discover():
    """Offer the models of every installed CLI this machine does not decline, without spending a call: a proof
    (tare setup --prove, /setup) is the owner's choice, and a CLI that answered one is 'ready'."""
    templates = json.loads(TEMPLATES.read_text(encoding='utf-8'))
    cache = _read_cache()
    report = []
    listed = set()
    from .environment import allows
    for endpoint in ACK_PROFILE:
        row = {'endpoint': endpoint, 'label': LABEL[endpoint], 'added': [], 'updated': [], 'removed': []}
        report.append(row)
        if not allows({'native_profile': {'protocol': 'vendor-cli', 'endpoint': endpoint}})[0]:
            row['status'] = 'not used'  # declined on this machine: never located
            continue
        executable = locate(endpoint)
        if executable is None:
            row['status'] = 'missing'
            continue
        if logged_in(endpoint, executable) is False:  # its models would fail when chosen: say how to sign in
            row.update(status='failed', reason=f'not signed in (run {LOGIN[endpoint][1]})')
            continue
        row['status'] = 'ready' if cache.get(endpoint, {}).get('fingerprint') == fingerprint(executable) else 'found'
        managed = cache.setdefault('managed', {})
        reading = {'cli://claude': alias_models, 'cli://agy': agy_models, 'cli://codex': codex_models}[endpoint](cache, executable)
        if endpoint == 'cli://codex' and reading.get('keep'):
            continue  # Neither retire nor authorize models from a stale reading.
        wanted = desired_profiles(templates, endpoint, executable, reading)
        listed |= cli_ids(endpoint, reading)
        for name, value in sorted(wanted.items()):
            state = write_profile(name, value, managed)
            if state:
                row[state].append(name)
        for name in sorted(set(managed) - set(wanted)):
            if retire_profile(name, endpoint, managed):
                row['removed'].append(name)
    managed = cache.setdefault('managed', {})
    mirrored, checked = api_mirror(cache, listed, managed)
    row = {'endpoint': 'api://mirror', 'label': 'API mirror', 'status': 'checked', 'added': [], 'updated': [], 'removed': []}
    for name, value in sorted(mirrored.items()):
        if state := write_profile(name, value, managed):
            row[state].append(name)
    for name in sorted(n for n in managed if n not in mirrored):
        for prefix, endpoint in checked.items():
            if name.startswith(prefix) and retire_profile(name, endpoint, managed):
                row['removed'].append(name)
    if row['added'] or row['updated'] or row['removed']:
        report.append(row)
    write_json_atomic(cache_file(), cache)
    return report


def summary(report):
    """One line for the TUI, or '' when nothing changed and nothing failed."""
    report = list(report)
    parts = [f"{r['label']} {r['status']} · {len(r['added'])} model(s) added" for r in report if r['added']]
    parts += [f"{r['label']} · {len(r['updated'])} model(s) updated" for r in report if r.get('updated')]
    parts += [f"{r['label']} · {len(r['removed'])} retired model(s) removed" for r in report if r.get('removed')]
    parts += [f"{r['label']} found but not usable: {r['reason']}" for r in report if r['status'] == 'failed']
    return '; '.join(parts)
