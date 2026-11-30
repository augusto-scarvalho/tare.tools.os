"""Explicit price snapshots for delivery studies, and the models.dev reference prices of pay-per-token routes;
no inference or billing credentials."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import math
import re
import time
from urllib.parse import urlsplit

from compute_plane.choice_assessment import digest
from compute_plane.model_facts import read_json_observation
from compute_plane.native_usage import BILLABLE, deployment_contract
from .route_facts import OPENROUTER, advertised_price

CODEX = 'https://help.openai.com/en/articles/20001415-chatgpt-rate-card-enterprise-token-based-pricing'
GOOGLE = 'https://ai.google.dev/gemini-api/docs/pricing'
ANTHROPIC = 'https://www-cdn.anthropic.com/files/4zrzovbb/website/3684c2faafb97418665782cea0001f439f74b1d2.pdf'
OBSERVED = '2026-09-23'
# models.dev: an open, community-maintained price list (docs/guides/HTTP_API_PROVIDERS.md, Prices). A tariff whose
# source starts with REFERENCE came from it: a reference, never a confirmed tariff, wherever it is shown or spent.
MODELS_DEV = 'https://models.dev/api.json'
REFERENCE = 'models.dev reference price'
READING = 'tare.tools/reference-prices/1'
# The routes a models.dev entry prices, under models.dev's provider id: the first-party APIs by endpoint (the API
# hosts of vendor_models.ORIGINS) and Bedrock by the exact wire id it sends, whose regional prefix changes the price.
REFERENCE_HOSTS = {'api.anthropic.com': 'anthropic', 'api.openai.com': 'openai',
                   'generativelanguage.googleapis.com': 'google'}
BEDROCK = re.compile(r'https://bedrock-runtime\.([a-z0-9-]+)\.amazonaws\.com')
PROVIDERS = (*REFERENCE_HOSTS.values(), 'amazon-bedrock')
# Their keys: with none of them set, or all declined in tare setup, models.dev is not read.
REFERENCE_KEYS = ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'GEMINI_API_KEY', 'AWS_BEARER_TOKEN_BEDROCK')
# A price per million tokens below this is no price: a zero, or a positive number JSON reads as 0.0 (1e-324), would
# reserve and charge nothing under a cap. An input or output price below it leaves the model out (unknown, as if
# unlisted); a cache price below it is unknown, never free; tiers alike. It sits far below every real price in these
# providers today: the cheapest first-party route, gpt-6-luna, costs 0.1 / 0.5, and the smallest real cache price is
# 0.005 (gpt-5-nano's cache read); only true zeros (embeddings, free previews) fall under it.
PRICE_FLOOR = Decimal('0.001')
_DAY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def rates(inp, cache, write, out):
    return dict(zip(BILLABLE, (inp, cache, write, out)))


def reading_path():
    from .native_installation import storage_root
    return storage_root()/'serve'/'reference-prices.json'


_reading = (None, None)  # (file stamp, reading): one tuple, so a thread never sees half of it


def reading():
    """The last good models.dev reading ({'read_at', 'models': {'provider/id': {'rates', 'tiers', 'since'}}}), or
    None: nothing read yet, and every price stays as it was without one. Read once per change of the file."""
    global _reading
    path = reading_path()
    try:
        stamp = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    seen, value = _reading
    if seen != stamp:
        value = _local_json(path)
        # read_at must be a time every platform can show (Windows stops at the year 3000): else a damaged file. A
        # clock moved back is refresh_reading's concern, which reads again rather than wait.
        valid = isinstance(value, dict) and value.get('schema') == READING and \
            _when(value.get('read_at'), 32503680000) is not None and isinstance(value.get('models'), dict)
        # The saved file passes the same checks as a fresh reading: a damaged or edited entry prices nothing, and a
        # file left without a priced model for each provider is no reading at all (so it is read again).
        models = {k: e for k, v in value['models'].items() if (e := _valid(v))
                  and isinstance(e.get('since'), str) and e['since'].strip()} if valid else {}
        raw_history = value.get('history') if valid and isinstance(value.get('history'), dict) else {}
        history = {}
        for k, v in raw_history.items():
            if (e := _valid(v)) and isinstance(e.get('since'), str) and e['since'].strip():
                e.pop('pending_drops', None)
                history[k] = e
        value = {**value, 'models': models, **({'history': history} if history else {})} \
            if all(any(k.startswith(p+'/') for k in models) for p in PROVIDERS) else None
        if value is not None and not history:
            value.pop('history', None)
        _reading = (stamp, value)
    return value


def _local_json(path):
    """One of tare's own files decoded, or None when it cannot be read or decoded for any reason (missing,
    unreadable, not JSON, nested too deep for the decoder): a damaged file, which the next refresh replaces."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        return None


def _when(value, now):
    """A recorded epoch that may hold a reading back: a finite number from 0 to `now`. Anything else (a string, a
    negative or overflowing number, a time after now from a clock moved back) is no record."""
    if type(value) not in (int, float):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and 0 <= value <= now else None


def _rate(value):
    """A price per million tokens as a decimal string at or above PRICE_FLOOR, else None."""
    try:
        price = Decimal(value) if isinstance(value, str) else None
    except ArithmeticError:  # not a decimal number
        return None
    return str(price) if price is not None and price.is_finite() and price >= PRICE_FLOOR else None


def _clean_day(value):
    return value if isinstance(value, str) and _DAY_RE.fullmatch(value) else None


def _clean_pending_rate(value):
    if not isinstance(value, dict):
        return None
    val = _rate(value.get('value'))
    day = _clean_day(value.get('first_seen'))
    return {'value': val, 'first_seen': day} if val and day else None


def _clean_pending_drops(value):
    if not isinstance(value, dict):
        return {}
    out = {}
    raw_base = value.get('base')
    if isinstance(raw_base, dict):
        base = {k: c for k, v in raw_base.items() if k in BILLABLE and (c := _clean_pending_rate(v))}
        if base:
            out['base'] = base
    raw_tiers = value.get('tiers')
    if isinstance(raw_tiers, dict):
        tiers = {}
        for above_key, block in raw_tiers.items():
            if isinstance(above_key, str) and above_key.isdigit() and isinstance(block, dict):
                cleaned = {k: c for k, v in block.items() if k in BILLABLE and (c := _clean_pending_rate(v))}
                if cleaned:
                    tiers[above_key] = cleaned
        if tiers:
            out['tiers'] = tiers
    return out


def _valid(entry):
    """The one check of a price entry, read from models.dev or loaded from tare's file: {'rates', 'tiers': [{'above':
    context size, 'rates'}], ...} with input and output at or above PRICE_FLOOR (a cache rate under it is unknown,
    never free) and every tier as well formed. The entry cleaned, or None: unknown, as if unlisted."""
    def checked(found):
        found = {k: _rate(found.get(k)) for k in BILLABLE} if isinstance(found, dict) else {}
        return found if found.get('uncached_input_tokens') and found.get('output_tokens') else None
    if not isinstance(entry, dict) or not isinstance(entry.get('tiers'), list):
        return None
    base = checked(entry.get('rates'))
    tiers = [{'above': t.get('above'), 'rates': checked(t.get('rates'))} if isinstance(t, dict) else None
             for t in entry['tiers']]
    if base is None or any(t is None or type(t['above']) is not int or t['above'] < 0 or t['rates'] is None
                           for t in tiers):
        return None
    cleaned = {**entry, 'rates': base, 'tiers': tiers}
    pending = _clean_pending_drops(entry.get('pending_drops'))
    if pending:
        cleaned['pending_drops'] = pending
    else:
        cleaned.pop('pending_drops', None)
    return cleaned


def _apply_rate_guard(old_val, new_val, pending, day):
    """Per-rate price transition: increases apply immediately; drops wait for confirmation on a later UTC day.

    Returns (effective_val, next_pending_or_None). Unknown (None) new cache prices apply immediately so a missing
    price never under-reserves. When two distinct UTC days observe lower prices (e.g. 40 -> 20 -> 10), the higher
    confirmed ceiling (20) takes effect immediately while the deeper drop (10) starts a fresh confirmation window.
    """
    if new_val is None or old_val is None:
        return new_val, None
    old_d, new_d = Decimal(old_val), Decimal(new_val)
    if new_d >= old_d:
        return new_val, None
    prev = _clean_pending_rate(pending)
    if prev is not None and prev['first_seen'] < day:
        pend_d = Decimal(prev['value'])
        if pend_d >= old_d:
            return old_val, {'value': new_val, 'first_seen': day}
        if new_d < pend_d:
            # Confirm the conservative ceiling seen on the earlier day; hold the deeper drop for another day.
            return prev['value'], {'value': new_val, 'first_seen': day}
        # Both distinct UTC days were <= new_d < old_d: confirm drop to new_val.
        return new_val, None
    # First day seeing a drop (or same UTC day / clock moved back): keep old_val and track conservative ceiling.
    if prev is not None and prev['first_seen'] == day:
        held = str(max(Decimal(prev['value']), new_d))
        return old_val, {'value': held, 'first_seen': day}
    return old_val, {'value': new_val, 'first_seen': day}


def _collapse_tiers_by_above(tiers):
    """Group tiers by `above`, merging duplicate thresholds with conservative max (unknown propagates)."""
    grouped = {}
    for tier in tiers:
        above = tier['above']
        if above not in grouped:
            grouped[above] = dict(tier['rates'])
        else:
            prev = grouped[above]
            grouped[above] = {
                k: None if (prev[k] is None or tier['rates'][k] is None)
                else str(max(Decimal(prev[k]), Decimal(tier['rates'][k])))
                for k in BILLABLE
            }
    return grouped


def _schedule_rates_at(base_rates, pos_tiers_map, above):
    """Effective rates for calls strictly above `above` under a piecewise-constant context-tier schedule."""
    best = None
    for threshold in sorted(pos_tiers_map):
        if threshold <= above:
            best = pos_tiers_map[threshold]
        else:
            break
    return best if best is not None else base_rates


def _apply_model_guard(old_entry, new_entry, day, *, allow_pending=True):
    """Apply per-rate and piecewise-constant tier drop confirmation against `old_entry`.

    Guarantees at every context size x >= 0 that effective(x) >= new(x) immediately on increases,
    and effective(x) drops below old(x) only after confirmation across two distinct UTC days —
    including when surcharge tiers disappear or new lower tiers are inserted at higher thresholds.
    """
    if not isinstance(old_entry, dict):
        return {'rates': dict(new_entry['rates']), 'tiers': list(new_entry['tiers'])}
    old_pending = _clean_pending_drops(old_entry.get('pending_drops')) if allow_pending else {}
    old_base_pending = old_pending.get('base', {})
    old_tiers_pending = old_pending.get('tiers', {})

    eff_rates = {}
    next_base_pending = {}
    for key in BILLABLE:
        eff, pend = _apply_rate_guard(old_entry['rates'].get(key), new_entry['rates'].get(key),
                                      old_base_pending.get(key), day)
        eff_rates[key] = eff
        if pend:
            next_base_pending[key] = pend

    old_tiers_map = _collapse_tiers_by_above(old_entry.get('tiers') or ())
    new_tiers_map = _collapse_tiers_by_above(new_entry.get('tiers') or ())
    eff_tiers = []
    next_tiers_pending = {}

    # Always-on (above == 0) unknown-kind tiers: compare against prior above==0 or base.
    if 0 in old_tiers_map or 0 in new_tiers_map:
        old_zero = old_tiers_map.get(0, old_entry['rates'])
        new_zero = new_tiers_map.get(0, new_entry['rates'])
        t_rates, t_pend = {}, {}
        prev_tp = old_tiers_pending.get('0', {})
        for key in BILLABLE:
            eff, pend = _apply_rate_guard(old_zero.get(key), new_zero.get(key), prev_tp.get(key), day)
            t_rates[key] = eff
            if pend:
                t_pend[key] = pend
        if 0 in new_tiers_map or t_rates != eff_rates:
            eff_tiers.append({'above': 0, 'rates': t_rates})
        if t_pend:
            next_tiers_pending['0'] = t_pend

    # Context tiers (above > 0): evaluate at every breakpoint of old ∪ new schedules.
    old_pos = {a: r for a, r in old_tiers_map.items() if a > 0}
    new_pos = {a: r for a, r in new_tiers_map.items() if a > 0}
    prev_eff = eff_rates
    for above in sorted(set(old_pos) | set(new_pos)):
        akey = str(above)
        old_at = _schedule_rates_at(old_entry['rates'], old_pos, above)
        new_at = _schedule_rates_at(new_entry['rates'], new_pos, above)
        t_rates, t_pend = {}, {}
        prev_tp = old_tiers_pending.get(akey, {})
        for key in BILLABLE:
            eff, pend = _apply_rate_guard(old_at.get(key), new_at.get(key), prev_tp.get(key), day)
            t_rates[key] = eff
            if pend:
                t_pend[key] = pend
        if t_rates != prev_eff:
            eff_tiers.append({'above': above, 'rates': t_rates})
            prev_eff = t_rates
        if t_pend:
            next_tiers_pending[akey] = t_pend

    next_pending = {}
    if next_base_pending:
        next_pending['base'] = next_base_pending
    if next_tiers_pending:
        next_pending['tiers'] = next_tiers_pending
    return {'rates': eff_rates, 'tiers': eff_tiers, **({'pending_drops': next_pending} if next_pending else {})}


def _numbers(cost):
    """A models.dev cost block in tare's categories as decimal strings; only a JSON number is a price."""
    def number(key):
        value = cost.get(key)
        return str(Decimal(str(value))) if type(value) in (int, float) and math.isfinite(value) else None
    return rates(number('input'), number('cache_read'), number('cache_write'), number('output'))


def _tier(tier):
    """{'above': context size, 'rates'} of one models.dev price tier, or None when it is not an object. A tier of
    another kind, or without a readable size, is taken to apply always: an upper bound."""
    if not isinstance(tier, dict):
        return None
    limit = tier.get('tier')
    size = limit.get('size') if isinstance(limit, dict) and limit.get('type') == 'context' else None
    return {'above': size if type(size) is int and size > 0 else 0, 'rates': _numbers(tier)}


def parse_reading(data):
    """{'provider/id': {'rates', 'tiers'}} for the providers whose routes take a reference price, or None when the
    file is not shaped as expected (one of them missing, or without a single priced model). Unknown fields are
    ignored; a model without input and output prices, or with a tier tare cannot read (so cannot bound), is left
    out."""
    if not isinstance(data, dict):
        return None
    models = {}
    for provider in PROVIDERS:
        entries = data.get(provider).get('models') if isinstance(data.get(provider), dict) else None
        if not isinstance(entries, dict):
            return None
        priced = 0
        for key, entry in entries.items():
            cost = entry.get('cost') if isinstance(entry, dict) else None
            if not isinstance(cost, dict):
                continue
            # Absent (or null) is no tier; present but not a list (tiers) or an object (context_over_200k) cannot be
            # bounded, so it leaves the model out rather than letting the base price stand for a higher one.
            over, listed = cost.get('context_over_200k'), cost.get('tiers')
            tiers = [] if over is None else [
                _tier({**over, 'tier': {'type': 'context', 'size': 200000}}) if isinstance(over, dict) else None]
            tiers += [] if listed is None else [_tier(t) for t in listed] if isinstance(listed, list) else [None]
            found = _valid({'rates': _numbers(cost), 'tiers': tiers})
            if found:
                models[provider+'/'+key] = found
                priced += 1
        if not priced:
            return None
    return models


def fetch_models_dev():
    """GET models.dev. Its CDN refuses urllib's own user agent, so it is sent a generic one; nothing else is sent:
    no key, no detail of this machine or its user."""
    from urllib.request import Request, urlopen
    with urlopen(Request(MODELS_DEV, headers={'Accept': 'application/json', 'User-Agent': 'tare.tools'}),
                 timeout=30) as reply:
        raw = reply.read(32*1024*1024 + 1)
    if len(raw) > 32*1024*1024:
        raise ValueError('models.dev reading over 32 MiB')
    return json.loads(raw)


def _subscription_here():
    """Whether a vendor CLI tare may use is installed: its plan's use is valued at these prices (plan_consumption)."""
    from .cli_discovery import ACK_PROFILE, locate
    from .environment import allows
    return any(allows({'native_profile': {'protocol': 'vendor-cli', 'endpoint': endpoint}})[0] and locate(endpoint)
               for endpoint in ACK_PROFILE)


def attempt_path():
    return reading_path().with_name('reference-prices-attempt.json')


def last_attempt():
    """The last models.dev refresh attempt record ({'at', 'status', ...}), or None when absent/unusable."""
    record = _local_json(attempt_path())
    if not isinstance(record, dict) or _when(record.get('at'), 32503680000) is None:
        return None
    return record


def record_attempt_failure(reason, now=None):
    """Persist a diagnostic record when a startup or refresh attempt fails unexpectedly."""
    from .relay_io import write_json_atomic
    now = time.time() if now is None else now
    path = attempt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (type(reason).__name__ + ': ' + str(reason)) if isinstance(reason, BaseException) else str(reason)
    write_json_atomic(path, {'at': now, 'status': 'failed', 'reason': text[:240]})


def refresh_reading(now=None, fetch=None, setup=None, failed=None):
    """Read models.dev at most once a day (after an attempt that failed, at most once an hour) and keep it with the
    day it was read. A failed, empty or reshaped reading keeps the last good one and records the failure reason in
    reference-prices-attempt.json. Increases take effect immediately; per-rate downward drops and tier removals wait
    for confirmation on a later UTC day, and removed models keep their price history so remove+re-add cannot bypass
    the guard. `setup`: the machine's choices as tare setup is about to save them; else the saved ones. `failed`:
    called with a few words when an attempt was made and read nothing usable (tare setup says so; start-up stays quiet)."""
    global _reading
    now = time.time() if now is None else now
    saved = reading()
    if saved and _when(saved['read_at'], now) is not None and now - saved['read_at'] < 86400:
        return saved
    from .environment import declined, read
    from .provider_quota import secret
    setup = read() if setup is None else setup
    api = setup.get('api_providers') or {}
    if 'error' in setup or api.get('use') is False:
        return saved  # the machine's choice (tare setup --no-use api): nothing leaves it for a reading
    keyed = any(not declined((api.get('items') or {}).get(key)) and secret(key) for key in REFERENCE_KEYS)
    if not (keyed or _subscription_here()):
        return saved  # no route that would use it is set up here
    # Each attempt's time, so an outage costs one GET an hour, not one per start; the first reading never waits.
    attempt = attempt_path()
    record = _local_json(attempt)  # an unusable record (damaged, not a number, negative, after now) is no record
    last = _when(record.get('at'), now) if isinstance(record, dict) else None
    if last is not None and now - last < 3600:
        return saved
    from .relay_io import write_json_atomic
    attempt.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(attempt, {'at': now, 'status': 'started'})
    try:  # reading and parsing a third party's file is one step: whatever fails in it, the last good reading stays
        models, why = parse_reading((fetch or fetch_models_dev)()), 'the file was not shaped as expected'
    except AssertionError:
        raise  # a failed check (a test's, or tare's own) is a bug, never an outage
    except Exception as exc:  # the network (DNS, TLS, HTTP, a cut), or an answer shaped as nobody foresaw: no reading now
        models, why = None, (type(exc).__name__ + ': ' + str(exc))[:160]
    if not models:
        write_json_atomic(attempt, {'at': now, 'status': 'failed', 'reason': why})
        if failed:
            failed(why)
        return saved
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    before = (saved or {}).get('models', {})
    prior_history = (saved or {}).get('history', {})
    guarded_models = {}
    for key, entry in models.items():
        if key in before and isinstance(before.get(key), dict):
            old = before[key]
            guarded = _apply_model_guard(old, entry, day, allow_pending=True)
            same = (old.get('rates'), old.get('tiers')) == (guarded['rates'], guarded['tiers'])
            guarded['since'] = old['since'] if same and isinstance(old.get('since'), str) else day
        elif key in prior_history and isinstance(prior_history.get(key), dict):
            # A previously removed model keeps its last active price history so remove+re-add cannot bypass drop checks.
            old = prior_history[key]
            guarded = _apply_model_guard(old, entry, day, allow_pending=False)
            guarded['since'] = day
        else:
            guarded = {'rates': dict(entry['rates']), 'tiers': list(entry['tiers']), 'since': day}
        guarded_models[key] = guarded

    # Retain history for models absent from the new reading (they stay unlisted/unknown until models.dev lists them).
    next_history = {k: v for k, v in prior_history.items() if k not in guarded_models and isinstance(v, dict)}
    for key, old in before.items():
        if key not in guarded_models and isinstance(old, dict):
            next_history[key] = {
                'rates': dict(old['rates']),
                'tiers': list(old['tiers']),
                'since': old['since'],
                'removed_at': day,
            }

    value = {'schema': READING, 'source': MODELS_DEV, 'read_at': now, 'models': guarded_models,
             **({'history': next_history} if next_history else {})}
    reading_path().parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(reading_path(), value)
    write_json_atomic(attempt, {'at': now, 'status': 'ok', 'read_at': now})
    _reading = (None, None)
    return value


def priced_mode(value):
    """Whether request parameters choose a mode with its own price (a service tier, fast speed), which a reference
    for the standard mode does not cover."""
    if isinstance(value, list):
        return any(priced_mode(v) for v in value)
    return isinstance(value, dict) and any(
        k in {'service_tier', 'serviceTier', 'speed'} and (v.get('type') if isinstance(v, dict) else v)
        not in ('default', 'auto', 'standard') or priced_mode(v) for k, v in value.items())


def reference(profile, saved=None):
    """The models.dev reference price of this route's model on the provider it is on, as a native_usage_tariff, or
    None: no reading, a route of another kind, a priced mode, or a model the reading does not list under exactly
    that id and provider (never another version's or another provider's price)."""
    try:
        endpoint = str(profile.get('endpoint') or '').rstrip('/')
        provider = ('amazon-bedrock' if profile.get('protocol') == 'bedrock-converse' and BEDROCK.fullmatch(endpoint)
                    else REFERENCE_HOSTS.get(urlsplit(endpoint).hostname) if endpoint.startswith('https://') else None)
        saved = (reading() if saved is None else saved) if provider else None
        if not saved:
            return None
        key = provider+'/'+str(profile.get('model'))
        entry = _valid(saved['models'].get(key))  # the same check as a fresh reading, whatever it was loaded from
        if not entry or priced_mode(json.loads(profile.get('parameters_json') or '{}')):
            return None
        # Fold always-on bounds (above == 0, e.g. unknown tier kinds) into the base and every reachable context tier;
        # keep reachable context tiers (above > 0) in tiers_json so Kernel price_usage() and SpendModel apply each
        # call's actual context tier instead of charging every small call at the highest tier.
        window = profile.get('context_window')
        always = [t['rates'] for t in entry['tiers'] if t['above'] == 0]
        def _merge_max(rate_list):
            return {k: None if any(r[k] is None for r in rate_list) else str(max(Decimal(r[k]) for r in rate_list))
                    for k in BILLABLE}
        base = _merge_max([entry['rates'], *always])
        reachable = [{'above': t['above'], 'rates': _merge_max([t['rates'], *always]) if always else t['rates']}
                     for t in entry['tiers']
                     if t['above'] > 0 and (type(window) is not int or window > t['above'])]
        since = entry.get('since')
        if not isinstance(since, str) or not since.strip():
            return None
    except (ValueError, TypeError):  # a damaged profile (endpoint, parameters): unknown
        return None
    result = {'currency': 'USD', 'source': f'{REFERENCE} (not a confirmed tariff) for {key}, {MODELS_DEV}',
              'effective_at': since, 'rates_json': json.dumps(base, sort_keys=True)}
    if reachable:
        result['tiers_json'] = json.dumps(reachable, sort_keys=True)
    return result


def is_reference(tariff):
    """Whether a tariff (or a call's cost['tariff']) is a models.dev reference price."""
    return isinstance(tariff, dict) and str(tariff.get('source', '')).startswith(REFERENCE)


def reference_note(tariff):
    """How a cost valued at this reference is labelled wherever it is shown."""
    return f"models.dev reference price read {tariff['effective_at']}, not a confirmed tariff"


def reference_totals(calls):
    """For a usage total: how many started calls were valued at a reference price, the days those were read and
    their sources (which model's entry)."""
    found = [c['cost']['tariff'] for c in calls
             if isinstance(c, dict) and c.get('execution') != 'not_started' and isinstance(c.get('cost'), dict)
             and is_reference(c['cost'].get('tariff'))]
    return {'reference_priced_calls': len(found),
            'reference_prices_read': sorted({str(t.get('effective_at')) for t in found}),
            'reference_sources': sorted({t['source'] for t in found})} if found else {}


def bedrock_rates(data, model, region):
    """Exact on-demand runtime SKU; never select Mantle, batch or tiered rates."""
    names = {'zai.glm-5': 'GLM 5'}
    values, skus = {k: [] for k in BILLABLE}, []
    for sku, product in data.get('products', {}).items():
        a = product.get('attributes', {})
        if (model not in names or a.get('model') != names[model] or a.get('regionCode') != region
                or a.get('feature') != 'On-demand Inference'):
            continue
        field = {'Input tokens': 'uncached_input_tokens', 'Output tokens': 'output_tokens',
                 'Cache read tokens': 'cache_read_tokens', 'Cache write tokens': 'cache_write_tokens'}.get(a.get('inferenceType'))
        if field is None:
            continue
        for term in data.get('terms', {}).get('OnDemand', {}).get(sku, {}).values():
            for dim in term.get('priceDimensions', {}).values():
                factor = {'1K tokens': 1000, '1M tokens': 1, 'tokens': 1000000}.get(dim.get('unit'))
                if factor and dim.get('beginRange') == '0' and dim.get('endRange') == 'Inf':
                    value = Decimal(dim['pricePerUnit']['USD']) * factor
                    if value.is_finite() and value >= 0:
                        values[field].append(str(value)); skus.append(sku)
    return {k: v[0] if len(v) == 1 else None for k, v in values.items()}, sorted(set(skus))


def quote(deployment, *, live=False, cache=None):
    cache = {} if cache is None else cache
    p = deployment['native_profile']; model = p['model']; endpoint = p.get('endpoint', '')
    contract = deployment_contract(deployment)
    row = {'profile_sha256': digest(deployment), 'model': model, 'usage_contract': contract,
           'mode': 'unknown', 'currency': 'USD', 'source': None, 'observed_at': OBSERVED,
           'scope': 'Estimate at snapshot prices; discounts, taxes and other costs belong in additional_cost_usd.'}
    tariff = deployment.get('native_usage_tariff')
    if tariff:
        return {**row, 'mode': 'tokens', 'currency': tariff['currency'], 'source': tariff['source'],
                'observed_at': tariff['effective_at'], 'rates': json.loads(tariff['rates_json']),
                **({'tiers': json.loads(tariff['tiers_json'])} if tariff.get('tiers_json') else {})}

    def fetch(url, size=4*1024*1024):
        if url not in cache:
            cache[url] = read_json_observation(url, timeout=10, ttl=3600, max_bytes=size)
        return cache[url]

    if endpoint.rstrip('/') == 'https://openrouter.ai/api/v1':
        row.update(mode='reported', source='openrouter.usage.cost', scope='Reported account charge, excluding external BYOK charges.')
        if live:
            obs = fetch(OPENROUTER)
            cards = obs.get('value', {}).get('data', [])
            card = next((c for c in cards if c.get('id') == model), None)
            row['catalog_status'] = obs['status']
            if card:
                price = advertised_price(card, obs)
                row['catalog_reference'] = price
                # A flat quote cannot safely apply a conditional provider schedule.
                if not price['schedule_overrides']:
                    row.update(rates=price['per_million_tokens'], price_source=OPENROUTER,
                               observed_at=datetime.fromtimestamp(obs['observed_at'], timezone.utc).isoformat())
    elif deployment.get('native_opencode'):
        row.update(mode='reported', source='opencode.usage.cost',
                   scope='OpenCode balance charge: $0 for subscription use within its allowance; list_cost and allowance inform only.')
    elif endpoint == 'cli://claude':
        row.update(mode='client_estimate', source='claude.result.total_cost_usd',
                   scope='CLI estimate of API-equivalent usage; subscription invoice not inferred.')
    elif endpoint == 'cli://codex' or p.get('protocol') == 'openai-codex-responses':
        prices = {'gpt-6-astra': ('10', '1', '0', '50'), 'gpt-6-sol': ('2', '.2', '0', '10'),
                  'gpt-6-luna': ('.1', '.01', '0', '.5'), 'gpt-5.6-sol': ('4', '.4', '0', '20'),
                  'gpt-5.6-terra': ('2', '.2', '0', '12'), 'gpt-5.6-luna': ('.2', '.02', '0', '1.2'),
                  'gpt-5.5': ('5', '.5', '0', '30')}
        row.update(source=CODEX, scope='Codex token-based USD reference; included subscription usage is not an invoice.')
        if model in prices:
            row.update(mode='tokens', rates=rates(*prices[model]), valid_until='2026-10-23')
            # Cache creation has no surcharge in Codex; its input still receives
            # the ordinary input rate. Normalized categories are disjoint.
            row['rates']['cache_write_tokens'] = row['rates']['uncached_input_tokens']
            params = json.loads(p.get('parameters_json', '{}'))
            tier = params.get('service_tier', 'default')
            if tier not in ('default', 'auto', 'priority'):
                row['mode'] = 'unknown'
            if tier == 'priority':
                row['rates'] = {k: str(Decimal(v)*Decimal('2.5')) for k, v in row['rates'].items()}
            if model != 'gpt-6-astra':
                row['long_context_above'] = 272000
                row['long_rates'] = {k: str(Decimal(v)*Decimal('1.5' if k == 'output_tokens' else '2'))
                                     for k, v in row['rates'].items()}
    elif endpoint == 'cli://agy':
        row.update(source=GOOGLE, scope='Gemini paid API-equivalent estimate; AGY subscription invoice not inferred.')
        if model in {'gemini-3.8-flash', 'gemini-3.8-flash-high', 'gemini-3.8-flash-low'}:
            row.update(mode='tokens', rates=rates('.75', '.075', '0', '3.75'), valid_until='2026-10-23')
    elif p.get('protocol') == 'bedrock-converse':
        match = BEDROCK.fullmatch(endpoint.rstrip('/'))
        if not match:
            return row
        region = match[1]; row['region'] = region
        params = json.loads(p.get('parameters_json', '{}'))
        if params.get('serviceTier', {}).get('type', 'default') not in ('default', 'standard'):
            return row
        # These marketplace SKUs are absent from the AmazonBedrock bulk offer.
        table = {'us.anthropic.claude-opus-4-6-v1': ('5.5', '.55', '6.875', '27.5'),
                 'us.anthropic.claude-sonnet-4-6': ('3.3', '.33', '4.125', '16.5')}
        if model in table and region in {'us-east-1', 'us-east-2', 'us-west-2'}:
            row.update(mode='tokens', rates=rates(*table[model]), source=ANTHROPIC,
                       observed_at=OBSERVED, valid_until='2026-10-23',
                       scope='Bedrock standard US geo inference, 5-minute cache writes; list estimate.')
        elif live:
            url = f'https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/{region}/index.json'
            obs = fetch(url, 32*1024*1024)
            values, skus = bedrock_rates(obs.get('value', {}), model, region)
            row.update(source=url, catalog_status=obs['status'], skus=skus)
            if skus:
                row.update(mode='tokens', rates=values,
                           observed_at=datetime.fromtimestamp(obs['observed_at'], timezone.utc).isoformat())
    elif deployment.get('native_counter_protocol') == 'slop-fleet-v1':
        row.update(mode='hourly', usd_per_hour=None, source='operator infrastructure allocation',
                   scope='Allocated cost per active session hour, including inference, verification and retries.')
    # Without a price of tare's own that still holds, a pay-per-token API route takes its model's models.dev
    # reference (only first-party APIs and Bedrock have one; other routes and a missing reading keep the row).
    if row['mode'] == 'unknown' or row.get('valid_until', '9999-12-31') < date.today().isoformat():
        price = reference(p)
        if price:
            for stale in ('valid_until', 'skus', 'catalog_status'):
                row.pop(stale, None)
            row.update(mode='tokens', basis='reference', rates=json.loads(price['rates_json']), source=price['source'],
                       observed_at=datetime.fromtimestamp(reading()['read_at'], timezone.utc).isoformat(),
                       effective_at=price['effective_at'],
                       **({'tiers': json.loads(price['tiers_json'])} if price.get('tiers_json') else {}),
                       scope=reference_note(price) + ': an open community list that can be wrong; a spending cap '
                             'and a declared balance are only as exact as it.')
    return row


def snapshot(names=(), *, live=False):
    from .native_catalog import select, LOCAL
    from .native_profiles import names as imported
    cache = {}; rows = {}
    for name in names or sorted(set(LOCAL) | set(imported())):
        try:
            deployment = select(name)
            key = deployment['id']
            if key not in rows:
                rows[key] = {**quote(deployment, live=live, cache=cache), 'aliases': []}
            rows[key]['aliases'].append(name)
        except (OSError, ValueError, KeyError, TypeError):
            rows[name] = {'mode': 'unknown', 'reason': 'INVALID_PROFILE_OR_PRICE_SOURCE'}
    return {'schema': 'tare.tools/delivery-costs/1', 'basis': 'estimated_delivery_cost',
            'profiles': rows, 'generation_calls': 0,
            'note': 'Set study.costs to the absolute path of this snapshot. For paid plans/local infrastructure, '
                    'replace the route mode with hourly and set usd_per_hour plus source. Unknown is not zero.'}
