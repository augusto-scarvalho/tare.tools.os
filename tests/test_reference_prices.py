"""models.dev reference prices: the daily reading, matching a route to its entry, and every price consumer."""
import json
import time
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from relay import provider_prices as prices
from relay.native_catalog import select
from relay.native_spend import settings
from test_native_agent import Client, deployment as agent_deployment, setup as agent_setup, steps  # noqa: F401
from test_work_run import NativeFixtureClient, _git, native_fixture_arguments, os_root  # noqa: F401

# An excerpt of the real file (MIT, attribution inside): whole entries for a few models of five providers.
FIXTURE = Path(__file__).resolve().parent/'fixtures'/'models_dev_api_20261114.json'
NOW = 1794628000.0  # 2026-11-14 UTC
POLICY = {'max_amount': '1', 'currency': 'USD'}


def models_dev():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


@pytest.fixture
def keys(monkeypatch):
    """An API key is set on this machine (never a real one: the reading only asks whether one is)."""
    monkeypatch.setattr('relay.provider_quota.secret', lambda name: 'key' if name == 'GEMINI_API_KEY' else None)


@pytest.fixture
def reading(keys):
    return prices.refresh_reading(NOW, fetch=models_dev)


def route(model, endpoint='https://api.anthropic.com/v1', protocol='anthropic-messages', window=131072, **parameters):
    return {'id': 'fixture', 'native_profile': {'protocol': protocol, 'model': model, 'endpoint': endpoint,
            'context_window': window, 'output_tokens': 1024, 'parameters_json': json.dumps(parameters)},
            'native_usage_contract': {'layout': 'anthropic-exclusive', 'source': 'fixture'}}


def rates(deployment):
    _, tariff = settings(deployment)
    return tariff and json.loads(tariff.rates_json)


def test_reading_keeps_priced_models_of_the_route_providers_with_the_day(reading):
    assert reading['read_at'] == NOW and prices.reading()['models'] == reading['models']
    assert set(reading['models']) == {'anthropic/claude-haiku-5-5', 'anthropic/claude-fable-5-2', 'openai/gpt-6.1-terra',
        'google/gemini-4-carbon', 'google/gemini-4-hydrogen', 'amazon-bedrock/us.anthropic.claude-fable-5-2',
        'amazon-bedrock/global.anthropic.claude-fable-5-2', 'amazon-bedrock/zai.glm-5'}  # no OpenRouter, no _source
    assert {m['since'] for m in reading['models'].values()} == {'2026-11-14'}


def test_first_party_api_route_takes_its_models_reference_price_labelled_everywhere(reading):
    from relay import native_profiles, route_facts
    from relay.environment import cost_line
    deployment = select('claude-api-fable-5-2')
    _, tariff = settings(deployment)
    assert json.loads(tariff.rates_json) == {'uncached_input_tokens': '8', 'output_tokens': '40',
                                             'cache_read_tokens': '0.2', 'cache_write_tokens': '10'}
    assert prices.is_reference({'source': tariff.source}) and 'not a confirmed tariff' in tariff.source
    assert tariff.source.endswith('anthropic/claude-fable-5-2, https://models.dev/api.json')
    assert tariff.effective_at == '2026-11-14'
    quote = prices.quote(deployment)
    assert quote['mode'] == 'tokens' and quote['basis'] == 'reference' and quote['source'] == tariff.source
    assert 'not a confirmed tariff' in quote['scope'] and 'only as exact as it' in quote['scope']
    assert native_profiles.describe('claude-api-fable-5-2')['cost_accounting'] == 'reference_price'
    facts = route_facts.collect(deployment)['price']
    assert facts['status'] == 'REFERENCE_PRICE' and 'read 2026-11-14' in facts['scope']
    line = cost_line(deployment)  # the minimal call is priced by the reference; the short task after it is not
    assert '(at a models.dev reference price read 2026-11-14, not a confirmed tariff), then one short task' in line
    assert line.endswith('at the same rates, its tokens unknown before it runs')


def test_own_tariff_comes_first(reading):
    from relay import route_facts
    own = {'currency': 'USD', 'source': 'operator contract', 'effective_at': '2026-11-01', 'rates_json': json.dumps(
        {'uncached_input_tokens': '1', 'cache_read_tokens': '1', 'cache_write_tokens': '1', 'output_tokens': '1'})}
    deployment = {**route('claude-fable-5-2'), 'native_usage_tariff': own}
    assert settings(deployment)[1].source == 'operator contract'
    assert prices.quote(deployment)['source'] == 'operator contract'
    assert route_facts.collect({**select('claude-api-fable-5-2'), 'native_usage_tariff': own})['price']['status'] \
        == 'CONFIGURED_TARIFF'


def test_a_model_the_reading_lacks_is_unknown_and_refused_under_a_cap_as_before(reading):
    from relay.challenger_variants import price
    missing = route('claude-fable-5-3')
    assert rates(missing) is None and prices.quote(missing)['mode'] == 'unknown'
    with pytest.raises(ValueError, match='spend_limit_requires_matching_tariff_and_usage_contract'):
        settings({**missing, 'native_spend_policy': POLICY})
    with pytest.raises(ValueError, match='unavailable or conditional'):
        price({**missing, 'native_profile': {**missing['native_profile']}})


@pytest.mark.parametrize('model,endpoint,protocol', [
    ('claude-fable-5-1', 'https://api.anthropic.com/v1', 'anthropic-messages'),  # an older version of a listed line
    ('claude-opus-4.6', 'https://api.anthropic.com/v1', 'anthropic-messages'),  # listed only by OpenRouter
    ('claude-fable-5-2', 'https://api.openai.com/v1', 'openai-responses'),  # another provider's model
    ('anthropic.claude-fable-5-2', 'https://bedrock-runtime.us-east-1.amazonaws.com', 'bedrock-converse'),
    ('us.anthropic.claude-haiku-5-5', 'https://bedrock-runtime.us-east-1.amazonaws.com', 'bedrock-converse'),
    ('claude-fable-5-2', 'https://openrouter.ai/api/v1', 'openai-chat'),  # OpenRouter keeps its own price source
    ('claude-fable-5-2', 'https://opencode.ai/zen/v1', 'anthropic-messages'),
    ('claude-fable-5-2', 'http://127.0.0.1:8080', 'openai-chat'),
    ('claude-fable-5-2', 'cli://claude', 'vendor-cli')])
def test_no_price_is_inherited_from_another_version_provider_or_route(reading, model, endpoint, protocol):
    assert prices.reference(route(model, endpoint, protocol)['native_profile']) is None


def test_a_context_tier_is_never_priced_below_the_window_that_reaches_it(reading):
    from compute_plane.native_usage import UsageContract, normalize_usage, price_usage, tariff_rates
    from relay import delivery_costs
    # Haiku 5.5 costs 5x above 100k tokens; tare's window (131072) reaches that tier, so tiers_json carries it
    # and per-call pricing charges base rates below 100k and 5x above 100k.
    _, haiku = settings(route('claude-haiku-5-5'))
    assert json.loads(haiku.rates_json) == {'uncached_input_tokens': '0.1', 'output_tokens': '0.5',
                                            'cache_read_tokens': '0.01', 'cache_write_tokens': '0.125'}
    assert haiku.tiers_json is not None
    assert tariff_rates(haiku, None) == {'uncached_input_tokens': '0.5', 'output_tokens': '2.5',
                                         'cache_read_tokens': '0.05', 'cache_write_tokens': '0.625'}
    contract = UsageContract('anthropic-exclusive', 'fixture')
    small = normalize_usage({'input_tokens': 10000, 'cache_read_input_tokens': 0,
                             'cache_creation_input_tokens': 0, 'output_tokens': 1000}, contract)
    large = normalize_usage({'input_tokens': 110000, 'cache_read_input_tokens': 0,
                             'cache_creation_input_tokens': 0, 'output_tokens': 1000}, contract)
    assert Decimal(price_usage(small, haiku)['known_amount']) == Decimal('0.0015')
    assert Decimal(price_usage(large, haiku)['known_amount']) == Decimal('0.0575')

    # Unreachable tiers (window <= threshold) are omitted cleanly.
    _, haiku_small = settings(route('claude-haiku-5-5', window=65536))
    assert haiku_small.tiers_json is None and json.loads(haiku_small.rates_json)['uncached_input_tokens'] == '0.1'
    terra = dict(endpoint='https://api.openai.com/v1', protocol='openai-responses')
    _, terra_small = settings(route('gpt-6.1-terra', **terra))
    assert terra_small.tiers_json is None and json.loads(terra_small.rates_json)['uncached_input_tokens'] == '1'
    _, terra_wide = settings(route('gpt-6.1-terra', window=300000, **terra))
    assert json.loads(terra_wide.rates_json)['uncached_input_tokens'] == '1'
    assert tariff_rates(terra_wide, 300000) == {'uncached_input_tokens': '2', 'output_tokens': '7.5',
                                                'cache_read_tokens': '0.1', 'cache_write_tokens': '2.5'}

    # delivery_costs.apply() forwards quote['tiers'] and prices small vs large calls in their exact tiers.
    dep = route('claude-haiku-5-5')
    q = prices.quote(dep)
    assert q.get('tiers') and q['rates']['uncached_input_tokens'] == '0.1'
    applied = delivery_costs.apply({'attempts': [], 'usage': {'calls': [
        {'execution': 'possibly_executed', 'normalized': small, 'cost': {'complete': False}},
        {'execution': 'possibly_executed', 'normalized': large, 'cost': {'complete': False}},
    ]}}, dep, {'profiles': {'fixture': q}})
    assert [Decimal(c['cost']['known_amount']) for c in applied['usage']['calls']] == [Decimal('0.0015'), Decimal('0.0575')]

    # A tier of a kind tare does not know applies always; one it cannot read leaves the model out.
    data = models_dev()
    entry = data['anthropic']['models']['claude-fable-5-2']['cost']
    entry['tiers'] = [{'input': 9, 'output': 45, 'tier': {'type': 'requests', 'size': 5}}]
    data['anthropic']['models']['claude-haiku-5-5']['cost']['tiers'][0].pop('output')
    parsed = prices.parse_reading(data)
    assert parsed['anthropic/claude-fable-5-2']['tiers'] == [{'above': 0, 'rates': {
        'uncached_input_tokens': '9', 'cache_read_tokens': None, 'cache_write_tokens': None, 'output_tokens': '45'}}]
    assert 'anthropic/claude-haiku-5-5' not in parsed
    saved = {'models': {k: {**v, 'since': 'd'} for k, v in parsed.items()}}
    ref = prices.reference(route('claude-fable-5-2')['native_profile'], saved)
    assert 'tiers_json' not in ref
    merged = json.loads(ref['rates_json'])
    assert merged == {'uncached_input_tokens': '9', 'output_tokens': '45', 'cache_read_tokens': None,
                      'cache_write_tokens': None}  # a tier without a cache price leaves cache unknown, not cheaper


def test_tiered_spend_model_reserves_and_settles_at_call_context_tier(reading, tmp_path):
    from types import SimpleNamespace
    from compute_plane.native_journal import NativeJournal
    from compute_plane.native_models import ModelProfile
    from compute_plane.native_usage import UsageContract
    from relay.native_spend import SpendModel, SpendPolicy

    dep = route('claude-haiku-5-5')
    _, haiku = settings(dep)
    journal = NativeJournal(tmp_path / 'spend.jsonl')

    class DummyAdapter:
        profile_digest = 'd1'
        counter_protocol = 'server-template-tokenize'
        profile = ModelProfile('anthropic-messages', 'claude-haiku-5-5', 131072, 1000, 'fixture', 'https://api.anthropic.com/v1')
        def __init__(self):
            self.calls = 0
        def count(self, request, control):
            in_tok = 10000 if self.calls == 0 else 100000
            return {'call_id': request.call_id, 'context_sha256': request.context.sha256,
                    'request_purpose': request.purpose, 'request_sha256': request.admitted_request_sha256,
                    'profile_digest': self.profile_digest, 'output_tokens': 1000, 'context_window': 131072,
                    'status': 'observed', 'input_tokens': in_tok}
        def generate(self, request, control):
            in_tok = 10000 if self.calls == 0 else 100050
            self.calls += 1
            usage = {'input_tokens': in_tok, 'cache_read_input_tokens': 0,
                     'cache_creation_input_tokens': 0, 'output_tokens': 1000}
            return SimpleNamespace(metadata_json=json.dumps({'usage': usage}))

    model = SpendModel(DummyAdapter(), policy=SpendPolicy('1', 'USD', input_margin_tokens=100),
                       tariff=haiku, contract=UsageContract('anthropic-exclusive', 'fixture'), journal=journal)
    ctrl = SimpleNamespace(should_stop=lambda: False)
    req1 = SimpleNamespace(call_id='c1', purpose='model', admitted_request_sha256='r1', context=SimpleNamespace(sha256='x1'))
    model.count(req1, ctrl)
    model.generate(req1, ctrl)
    req2 = SimpleNamespace(call_id='c2', purpose='model', admitted_request_sha256='r2', context=SimpleNamespace(sha256='x2'))
    model.count(req2, ctrl)
    model.generate(req2, ctrl)

    events = [r.event() for r in journal.snapshot().records]
    reserved = [e for e in events if e['kind'] == 'spend_reserved']
    settled = [e for e in events if e['kind'] == 'spend_settled']
    # Call 1 (10000 + 100 <= 100k): base reservation (cache_write=0.125 max input, output=0.5), settled at base 0.0015.
    assert Decimal(reserved[0]['amount']) == Decimal('0.0017625')
    assert Decimal(settled[0]['cost']['known_amount']) == Decimal('0.0015')
    # Call 2 (100000 + 100 > 100k): steps up to 5x tier reservation, settled at 5x tier without reservation overrun.
    assert Decimal(reserved[1]['amount']) == Decimal('0.0650625')
    assert Decimal(settled[1]['cost']['known_amount']) == Decimal('0.052525')
    assert model.report()['reservation_overruns'] == []


def test_bedrock_takes_the_price_of_the_exact_regional_id(reading):
    bedrock = dict(endpoint='https://bedrock-runtime.us-east-1.amazonaws.com', protocol='bedrock-converse',
                   window=1000000)
    assert rates(route('us.anthropic.claude-fable-5-2', **bedrock))['uncached_input_tokens'] == '8.8'
    assert rates(route('global.anthropic.claude-fable-5-2', **bedrock))['output_tokens'] == '40'
    assert rates(route('zai.glm-5', **bedrock)) == {'uncached_input_tokens': '1', 'output_tokens': '3.2',
                                                    'cache_read_tokens': None, 'cache_write_tokens': None}
    assert rates(route('us.anthropic.claude-fable-5-2', serviceTier={'type': 'flex'}, **bedrock)) is None


def test_a_mode_with_its_own_price_is_unknown(reading):
    terra = dict(endpoint='https://api.openai.com/v1', protocol='openai-responses')
    assert rates(route('gpt-6.1-terra', service_tier='priority', **terra)) is None
    assert rates(route('claude-fable-5-2', speed='fast')) is None
    # models.dev gives "pro" no price of its own: the same per-token price, with more tokens.
    assert rates(route('gpt-6.1-terra', reasoning={'mode': 'pro'}, service_tier='auto', **terra))['output_tokens'] == '5'


def test_a_failed_empty_reshaped_or_partial_reading_keeps_the_last_good_one(reading):
    fetched = []
    # Two hours after the last reading: past the hourly attempt limit, so only the daily one holds this back.
    assert prices.refresh_reading(NOW + 7200, fetch=lambda: fetched.append(1) or models_dev()) == reading
    assert fetched == []  # at most once a day
    later = NOW + 2*86400

    def failing():
        raise OSError('offline')
    reshaped = models_dev(); reshaped['google'] = {'models': []}
    unpriced = models_dev()
    for entry in unpriced['openai']['models'].values():
        entry['cost'] = {'input': 'free'}
    calls = []
    for i, fetch in enumerate((failing, lambda: {}, lambda: [], lambda: reshaped, lambda: unpriced)):
        # Two hours apart: a failed attempt holds the next one back for an hour.
        assert prices.refresh_reading(later + i*7200, fetch=lambda f=fetch: calls.append(1) or f()) == reading
        assert prices.reading()['read_at'] == NOW
    assert len(calls) == 5
    # A new reading keeps the day a price was first read while it holds, and moves it when an increase takes effect.
    changed = models_dev()
    changed['anthropic']['models']['claude-fable-5-2']['cost']['input'] = 9
    fresh = prices.refresh_reading(later + 5*7200, fetch=lambda: changed)
    assert fresh['read_at'] == later + 5*7200 and fresh['models']['anthropic/claude-haiku-5-5']['since'] == '2026-11-14'
    assert fresh['models'][FABLE]['since'] == '2026-11-16'


FABLE = 'anthropic/claude-fable-5-2'


def fable_cost(data):
    return data['anthropic']['models']['claude-fable-5-2']['cost']


@pytest.mark.parametrize('value', ['1e-324', '0', '0.000999'])
def test_a_zero_or_tiny_price_leaves_the_model_out_and_refused_under_a_cap(keys, value):
    data = models_dev()
    fable_cost(data).update(input='TINY', output='TINY', cache_read='TINY', cache_write='TINY')
    data = json.loads(json.dumps(data).replace('"TINY"', value))  # 1e-324 as JSON text, which reads back as 0.0
    reading = prices.refresh_reading(NOW, fetch=lambda: data)
    assert FABLE not in reading['models'] and 'anthropic/claude-haiku-5-5' in reading['models']
    assert rates(route('claude-fable-5-2')) is None
    with pytest.raises(ValueError, match='spend_limit_requires_matching_tariff_and_usage_contract'):
        settings({**route('claude-fable-5-2'), 'native_spend_policy': POLICY})


def test_a_price_at_the_floor_is_kept_a_cache_price_under_it_is_unknown_and_a_tier_under_it_drops_the_model(keys):
    data = models_dev()
    fable_cost(data).update(input=0.001, output=0.001, cache_read=0, cache_write=0.0009)
    data['anthropic']['models']['claude-haiku-5-5']['cost']['tiers'][0]['output'] = 0
    reading = prices.refresh_reading(NOW, fetch=lambda: data)
    assert rates(route('claude-fable-5-2')) == {'uncached_input_tokens': '0.001', 'output_tokens': '0.001',
                                                 'cache_read_tokens': None, 'cache_write_tokens': None}
    assert 'anthropic/claude-haiku-5-5' not in reading['models']


@pytest.mark.parametrize('field,value', [('tiers', {}), ('tiers', False), ('tiers', 0), ('tiers', ''),
                                         ('tiers', 'context'), ('context_over_200k', []),
                                         ('context_over_200k', 'x'), ('context_over_200k', 0)])
def test_a_malformed_tier_leaves_the_model_out_never_the_base_price(keys, field, value):
    data = models_dev()
    data['anthropic']['models']['claude-haiku-5-5']['cost'][field] = value
    prices.refresh_reading(NOW, fetch=lambda: data)
    assert rates(route('claude-haiku-5-5')) is None  # the 131072-token window reaches its 100k tier


def test_an_absent_or_null_tier_is_no_tier(keys):
    data = models_dev()
    data['anthropic']['models']['claude-haiku-5-5']['cost']['tiers'] = None
    prices.refresh_reading(NOW, fetch=lambda: data)
    assert rates(route('claude-haiku-5-5'))['uncached_input_tokens'] == '0.1'


def test_a_failed_attempt_holds_the_next_for_an_hour_and_the_first_reading_never_waits(keys):
    calls = []

    def failing():
        calls.append('failed')
        raise OSError('offline')
    assert prices.refresh_reading(NOW, fetch=failing) is None and calls == ['failed']  # the first attempt: at once
    assert prices.refresh_reading(NOW + 600, fetch=failing) is None and calls == ['failed']  # a start 10 min later
    assert prices.refresh_reading(NOW + 3601, fetch=models_dev)['read_at'] == NOW + 3601


def test_setup_no_use_api_with_refresh_reads_nothing(keys, monkeypatch):
    import urllib.request
    from relay import environment
    calls = []

    def urlopen(*args, **kwargs):
        calls.append(args)
        raise OSError('no network in tests')
    monkeypatch.setattr(urllib.request, 'urlopen', urlopen)
    assert environment.main(['--no-use', 'api', '--refresh']) == 0
    assert calls == [] and prices.reading() is None


def test_the_reading_respects_the_machine_setup(monkeypatch, tmp_path):
    from relay import environment
    calls = []

    def fetch():
        calls.append(1)
        return models_dev()
    here = [False]  # whether a vendor CLI tare may use is installed (never the developer's own machine's)
    monkeypatch.setattr(prices, '_subscription_here', lambda: here[0])
    monkeypatch.setattr('relay.provider_quota.secret', lambda name: None)
    assert prices.refresh_reading(NOW, fetch=fetch) is None  # no API key and no subscription that would use it
    monkeypatch.setattr('relay.provider_quota.secret', lambda name: 'key')
    for setup in ({'use': False}, {'items': {k: False for k in prices.REFERENCE_KEYS}}):
        environment.store().parent.mkdir(parents=True, exist_ok=True)
        environment.store().write_text(json.dumps({'schema': environment.SCHEMA, 'api_providers': setup}))
        assert prices.refresh_reading(NOW, fetch=fetch) is None
    # tare setup --no-use api stands even with a subscription installed: nothing leaves the machine for a reading
    here[0] = True
    environment.store().write_text(json.dumps({'schema': environment.SCHEMA, 'api_providers': {'use': False}}))
    assert prices.refresh_reading(NOW, fetch=fetch) is None
    assert calls == [] and prices.reading() is None
    # a machine with only a subscription (no key, APIs not declined) reads the prices: they value the plan's use
    environment.store().write_text(json.dumps({'schema': environment.SCHEMA}))
    monkeypatch.setattr('relay.provider_quota.secret', lambda name: None)
    assert prices.refresh_reading(NOW, fetch=fetch) and calls == [1]


def test_without_a_reading_every_consumer_is_as_before(keys):
    from relay import native_profiles, route_facts
    from relay.challenger_variants import price
    from relay.environment import cost_line
    deployment = select('claude-api-fable-5-2')
    assert prices.reading() is None and settings(deployment) == (None, None)
    assert prices.quote(deployment)['mode'] == 'unknown'
    with pytest.raises(ValueError, match='spend_limit_requires_matching_tariff_and_usage_contract'):
        settings({**deployment, 'native_spend_policy': POLICY})
    with pytest.raises(ValueError, match='unavailable or conditional'):
        price(deepcopy(deployment))
    bedrock = prices.quote(select('bedrock-opus'))
    assert bedrock['valid_until'] == '2026-10-23' and 'basis' not in bedrock
    assert native_profiles.describe('claude-api-fable-5-2')['cost_accounting'] == 'unknown'
    assert route_facts.collect(deployment)['price'] == {'status': 'UNKNOWN'}
    assert 'unknown price' in cost_line(deployment)


def test_subscription_cli_tables_are_untouched_by_a_reading(reading):
    codex = {'id': 'x', 'native_profile': {'endpoint': 'cli://codex', 'protocol': 'vendor-cli', 'model': 'gpt-6-luna'}}
    quote = prices.quote(codex)
    assert quote['valid_until'] == '2026-10-23' and 'basis' not in quote


def test_reference_totals_label_usage_rows_and_the_declared_balance(reading):
    from relay import provider_quota, provider_spend
    from relay.console_workbench import usage_rows
    from relay.execution_usage import aggregate_sessions
    tariff = prices.reference(route('claude-fable-5-2')['native_profile'])
    call = {'call_id': 'c1', 'execution': 'possibly_executed', 'cost': {
        'currency': 'USD', 'known_amount': '0.5', 'complete': True, 'tariff': tariff}}
    totals = aggregate_sessions([{'session_id': 's', 'stage': 'direct', 'source': 'x', 'usage': {
        'schema': 'tare-native-usage/1', 'session_id': 's', 'calls': [call]}}])
    assert totals['reference_priced_calls'] == 1 and totals['reference_prices_read'] == ['2026-11-14']
    body = usage_rows({**totals, 'model_calls': 1})[0]['body']
    assert '1 call(s) valued at models.dev reference prices read 2026-11-14: not confirmed tariffs' in body
    provider_spend.declare('anthropic-api', 2.0, now=time.time() - 5)
    assert provider_spend.record({'id': 'r', 'native_credential_env': 'ANTHROPIC_API_KEY'}, [call]) == 1
    row = json.loads((provider_spend.folder()/'provider-spend.jsonl').read_text(encoding='utf-8').splitlines()[-1])
    assert row['reference'] is True and row['price_source'] == tariff['source'] and row['price_read'] == '2026-11-14'
    credit = provider_spend.remaining('anthropic-api')
    assert credit['remaining'] == 1.5 and credit['at_reference_prices'] == 0.5
    text = provider_quota.render({'observed_at': time.time(), 'accounts': [
        {'account': 'anthropic-api', 'name': 'Claude API', 'kind': 'credit', 'status': 'DECLARED', 'credit': credit}]})
    assert 'US$ 0.50 of that use is valued at models.dev reference prices, not confirmed tariffs' in text


def test_capped_api_session_reserves_against_the_reference_and_counts_the_balance_down(keys, agent_setup, tmp_path):
    """End to end with a fixture client: a Gemini API route that origin/main refuses under a cap now reserves, runs,
    records a cost marked as a reference, and a declared balance counts down by it."""
    from relay import native_agent, native_profiles, provider_spend
    from relay.console_workbench import usage_rows
    config, custody, root = agent_setup
    dep = agent_deployment('openai-chat', 'https://generativelanguage.googleapis.com/v1beta/openai')
    dep['native_profile']['model'] = 'gemini-4-carbon'
    dep.update(native_credential_env='GEMINI_API_KEY', native_spend_policy={'max_amount': '.05', 'currency': 'USD'},
               native_usage_contract={'layout': 'gemini-chat', 'source': 'fixture'})

    class GeminiClient(Client):  # the fixture reply, as Gemini reports it for this model
        endpoint = dep['native_profile']['endpoint']

        def post(self, path, body, control):
            value = super().post(path, body, control)
            if 'usage' in value:
                value.update(model='gemini-4-carbon')
                value['usage']['completion_tokens_details']['reasoning_tokens'] = 0
            return value
    with pytest.raises(ValueError, match='spend_limit_requires_matching_tariff'):  # origin/main, and no reading
        native_agent.run_session(config, deepcopy(dep), tmp_path/'refused', 'Change and verify a.py',
                                 client=GeminiClient())
    prices.refresh_reading(NOW, fetch=models_dev)
    provider_spend.declare('gemini-api', 1.0, now=time.time() - 5)
    client = GeminiClient('openai-chat', steps())
    result = native_agent.run_session(config, dep, custody, 'Change and verify a.py', client=client,
                                      local_counter=client)
    assert result['status'] == 'PROPOSED' and client.generations == 4
    # Each call: 70 uncached x $2 + 10 cached x $0.1 + 20 out x $10 per million tokens.
    assert Decimal(result['spend']['known_amount']) == Decimal('0.001364') and result['spend']['uncertain_calls'] == 0
    assert result['spend']['reference_prices_read'] == ['2026-11-14']  # the returned spend report says so too
    assert result['cost']['reference_priced_calls'] == 4
    usage = json.loads((custody/'usage.json').read_text(encoding='utf-8'))
    assert all(prices.is_reference(c['cost']['tariff']) and c['cost']['complete'] for c in usage['calls'])
    from compute_plane.native_journal import NativeJournal
    spend = [r.event() for r in NativeJournal(custody/'spend.jsonl').snapshot().records]
    assert spend[0]['tariff']['source'].startswith('models.dev reference price (not a confirmed tariff) for google/')
    assert all(Decimal(e['amount']) > 0 for e in spend if e.get('kind') == 'spend_reserved')
    credit = provider_spend.remaining('gemini-api')
    assert credit['remaining'] == pytest.approx(1 - 0.001364) and credit['at_reference_prices'] == pytest.approx(0.001364)
    assert 'valued at models.dev reference prices read 2026-11-14' in usage_rows(native_profiles.usage(custody))[0]['body']


def test_a_work_reserves_against_the_reference_and_its_outcome_says_so(keys, os_root, tmp_path):
    """The Work host: a Bedrock route with no tariff of its own, under a cap, through implement_native."""
    from compute_plane.native_models import ModelProfile
    from relay import relay_mesh, work_run
    from relay.native_work import implement_native
    prices.refresh_reading(NOW, fetch=models_dev)
    root, repo = os_root
    args = native_fixture_arguments(tmp_path, work_run.load_node(relay_mesh.WORK_GRAPH_FILE, 'work-one'))
    endpoint = 'https://bedrock-runtime.us-east-1.amazonaws.com'
    args['profile'] = ModelProfile('bedrock-converse', 'us.anthropic.claude-fable-5-2', 32768, 1024, 'fixture', endpoint)
    args['client'].endpoint = endpoint
    args['spend_configuration'] = {'native_spend_policy': {'max_amount': '1', 'currency': 'USD'},
                                   'native_usage_contract': {'layout': 'converse-exclusive', 'source': 'fixture'}}
    seen = {}

    def implement(worktree, descriptor):
        seen['worktree'] = worktree
        seen['outcome'] = implement_native(worktree=worktree, descriptor=descriptor, **args)
        return seen['outcome']
    try:
        work_run.run_work('work-one', repository_root=repo, plan_auditor=lambda *a: {'verdict': 'ACCEPT', 'findings': []},
                          implementer=implement, evidence_factory=lambda *a: pytest.fail('proposal is not admission'))
        outcome = seen['outcome']
        assert outcome['status'] == 'PROPOSED', outcome
        # Each of 5 calls: 500 uncached input x $8.80 + 20 output x $44 per million tokens (the US regional price).
        assert Decimal(outcome['spend']['known_amount']) == Decimal('0.0264') and outcome['spend']['uncertain_calls'] == 0
        assert outcome['spend']['reference_sources'] == outcome['cost']['reference_sources']
        assert Decimal(outcome['cost']['known_by_currency']['USD']) == Decimal('0.0264')
        assert outcome['cost']['reference_priced_calls'] == 5
        assert outcome['cost']['reference_prices_read'] == ['2026-11-14']
        assert outcome['cost']['reference_sources'] == ['models.dev reference price (not a confirmed tariff) for '
                                                        'amazon-bedrock/us.anthropic.claude-fable-5-2, https://models.dev/api.json']
    finally:
        if seen.get('worktree') and seen['worktree'].exists():
            _git('worktree', 'remove', '--force', str(seen['worktree']), cwd=repo)


@pytest.mark.parametrize('rates_value,tiers', [('0', []), ('0.0005', []), ('8', {}), ('8', [{'above': 'x', 'rates': {}}])])
def test_a_saved_reading_passes_the_same_check_as_a_fresh_one(keys, rates_value, tiers):
    """A schema-valid file with zero, sub-floor or malformed entries (edited, damaged) prices nothing from them."""
    saved = {'schema': prices.READING, 'source': prices.MODELS_DEV, 'read_at': NOW, 'models': {FABLE: {
        'rates': {k: rates_value for k in ('uncached_input_tokens', 'cache_read_tokens', 'cache_write_tokens',
                                           'output_tokens')}, 'tiers': tiers, 'since': '2026-11-14'}}}
    prices.reading_path().parent.mkdir(parents=True, exist_ok=True)
    prices.reading_path().write_text(json.dumps(saved), encoding='utf-8')
    assert prices.reading() is None and rates(route('claude-fable-5-2')) is None  # nothing priced left: no reading
    with pytest.raises(ValueError, match='spend_limit_requires_matching_tariff_and_usage_contract'):
        settings({**route('claude-fable-5-2'), 'native_spend_policy': POLICY})
    assert prices.reference(route('claude-fable-5-2')['native_profile'], saved) is None  # however it is handed over


@pytest.mark.parametrize('record', ['{"at": 1' + '0'*400 + '}', '{"at": "1794627000"}', '{"at": -5}',
                                    '{"at": 1794638000}', '[1]', 'not json'])
def test_an_unusable_attempt_record_is_no_record(keys, record):
    """An overflowing, textual, negative or future time (a clock moved back), or a damaged file, never blocks."""
    path = prices.reading_path().with_name('reference-prices-attempt.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record, encoding='utf-8')
    assert prices.refresh_reading(NOW, fetch=models_dev)['read_at'] == NOW


def test_a_reading_stamped_after_now_does_not_hold_the_next_back(reading):
    later_clock = NOW - 3*3600  # the clock moved back three hours: the reading looks newer than now
    assert prices.refresh_reading(later_clock, fetch=models_dev)['read_at'] == later_clock
    for damaged in (1e12, -1, 10**400):  # after the year 3000, negative, overflowing: a damaged file, read again
        saved = {**json.loads(prices.reading_path().read_text(encoding='utf-8')), 'read_at': NOW}
        prices.reading_path().write_text(json.dumps({**saved, 'read_at': damaged}), encoding='utf-8')
        assert prices.reading() is None
        prices.reading_path().write_text(json.dumps(saved), encoding='utf-8')


def test_a_reading_that_parses_replaces_the_last_whole(reading):
    smaller = models_dev()
    del smaller['amazon-bedrock']['models']['zai.glm-5']
    glm = route('zai.glm-5', 'https://bedrock-runtime.us-east-1.amazonaws.com', 'bedrock-converse')
    prices.refresh_reading(NOW + 86400, fetch=lambda: smaller)
    assert rates(glm) is None  # missing from the new reading: unknown, refused under a cap
    prices.refresh_reading(NOW + 2*86400, fetch=models_dev)
    assert rates(glm)['output_tokens'] == '3.2'  # back once a reading lists it


def test_the_spend_report_says_its_amounts_are_reference_priced(reading):
    from compute_plane.native_usage import UsageContract, UsageTariff
    from relay.native_spend import SpendModel, SpendPolicy
    from tare_tools_agent_runtime import ConversationLog
    from test_native_spend import Adapter
    tariff = UsageTariff(**prices.reference(route('claude-fable-5-2')['native_profile']))
    report = SpendModel(Adapter(), policy=SpendPolicy('1', 'USD'), tariff=tariff, journal=ConversationLog(),
                        contract=UsageContract('anthropic-exclusive', 'fixture')).report()
    assert report['reference_sources'] == [tariff.source] and report['reference_prices_read'] == ['2026-11-14']


@pytest.mark.parametrize('error', [TypeError, RuntimeError])
def test_a_remote_file_that_breaks_the_parser_keeps_the_last_good_reading(reading, monkeypatch, error):
    def broken(data):
        raise error('an answer shaped as nobody foresaw')
    monkeypatch.setattr(prices, 'parse_reading', broken)
    assert prices.refresh_reading(NOW + 2*86400, fetch=models_dev) == reading


def test_an_assertion_inside_a_fetch_stub_is_never_swallowed(keys):
    def stub():
        raise AssertionError('this test expected no read')
    with pytest.raises(AssertionError, match='expected no read'):
        prices.refresh_reading(NOW, fetch=stub)


def broken_refresh(**kwargs):
    raise RuntimeError('a bug in the refresh')


def test_serve_start_survives_a_refresh_that_raises_and_still_reads_the_quota(monkeypatch):
    from relay import native_serve, provider_quota
    quota = []
    monkeypatch.setattr('relay.cli_discovery.discover', lambda: [])
    monkeypatch.setattr(prices, 'refresh_reading', broken_refresh)
    monkeypatch.setattr(provider_quota, 'refresh', lambda: quota.append(1))
    native_serve.discover_clis()
    assert quota == [1]


def test_tui_start_survives_a_refresh_that_raises_and_still_reads_the_quota(tmp_path, monkeypatch):
    """Textual ends the whole app on an exception in this worker (exit_on_error, not overridden here)."""
    import asyncio
    from relay import provider_quota
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend
    quota = []
    monkeypatch.setattr('relay.cli_discovery.discover', lambda: [])
    monkeypatch.setattr('relay.cli_discovery.locate', lambda endpoint: None)
    monkeypatch.setattr(prices, 'refresh_reading', broken_refresh)
    monkeypatch.setattr(provider_quota, 'refresh', lambda: quota.append(1))

    async def scenario():
        monkeypatch.delenv('TARE_CLI_DISCOVERY', raising=False)  # the interactive entry's start-up worker
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant', discover_clis=True)
        async with app.run_test(size=(100, 40)) as pilot:
            await app.workers.wait_for_complete(); await pilot.pause()
            assert quota == [1] and app.is_running
    asyncio.run(scenario())


def test_setup_refresh_reports_a_failed_reading_and_still_saves_the_choices(keys, monkeypatch, capsys):
    from relay import environment
    monkeypatch.setattr(prices, 'refresh_reading', broken_refresh)
    assert environment.main(['--use', 'api', '--refresh']) == 0
    assert ('tare setup: reference prices tried, not read (RuntimeError: a bug in the refresh); there is none yet.'
            in capsys.readouterr().err)
    assert environment.read()['api_providers']['use'] is True


@pytest.mark.parametrize('damaged', ['reference-prices.json', 'reference-prices-attempt.json'])
def test_a_local_file_nested_too_deep_is_damaged_and_replaced(keys, damaged):
    path = prices.reading_path().with_name(damaged)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[' * 10000 + '0' + ']' * 10000, encoding='utf-8')  # past the JSON decoder's recursion limit
    fetched = []
    assert prices.refresh_reading(NOW, fetch=lambda: fetched.append(1) or models_dev())['read_at'] == NOW
    assert fetched == [1] and prices.reading()['read_at'] == NOW


def test_a_saved_reading_with_no_priced_model_is_no_reading(keys):
    prices.reading_path().parent.mkdir(parents=True, exist_ok=True)
    prices.reading_path().write_text(json.dumps({'schema': prices.READING, 'source': prices.MODELS_DEV,
                                                 'read_at': NOW, 'models': {}}), encoding='utf-8')
    fetched = []
    assert prices.reading() is None
    assert prices.refresh_reading(NOW + 7200, fetch=lambda: fetched.append(1) or models_dev())['read_at'] == NOW + 7200
    assert fetched == [1]  # an empty saved reading held nothing back for a day


def test_an_attempt_that_reads_nothing_says_why_to_its_caller(reading):
    reasons = []
    prices.refresh_reading(NOW + 2*86400, fetch=lambda: {}, failed=reasons.append)
    assert reasons == ['the file was not shaped as expected']
    prices.refresh_reading(NOW + 2*86400 + 7200, fetch=lambda: (_ for _ in ()).throw(OSError('offline')),
                           failed=reasons.append)
    assert reasons[1] == 'OSError: offline'


def test_setup_refresh_says_when_the_network_read_failed(keys, monkeypatch, capsys):
    from relay import environment

    def unreachable():
        raise OSError('network is unreachable')
    monkeypatch.setattr(prices, 'fetch_models_dev', unreachable)
    assert environment.main(['--refresh']) == 0
    assert ('tare setup: reference prices tried, not read (OSError: network is unreachable); there is none yet.'
            in capsys.readouterr().err)


def test_mixed_price_change_applies_increase_immediately_and_holds_drop_until_next_utc_day(reading):
    """Increases apply on the spot (never under-reserving); drops require confirmation on a later UTC day."""
    day2 = NOW + 86400        # 2026-11-15
    day3 = NOW + 2 * 86400    # 2026-11-16
    mixed = models_dev()
    fable_cost(mixed).update(input=12, output=10)  # input UP (8->12), output DOWN (40->10)

    r2 = prices.refresh_reading(day2, fetch=lambda: mixed)
    assert r2['read_at'] == day2  # reading never freezes
    assert rates(route('claude-fable-5-2'))['uncached_input_tokens'] == '12'
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '40'
    assert r2['models'][FABLE]['pending_drops']['base']['output_tokens'] == {'value': '10', 'first_seen': '2026-11-15'}

    # Re-reading on the same UTC day (e.g., clock moved back) cannot confirm the drop.
    r2_same = prices.refresh_reading(day2 - 3600, fetch=lambda: mixed)
    assert r2_same['read_at'] == day2 - 3600
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '40'

    # A second distinct UTC day observing 10 confirms the drop and clears pending_drops.
    r3 = prices.refresh_reading(day3, fetch=lambda: mixed)
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '10'
    assert 'pending_drops' not in r3['models'][FABLE]
    assert r3['models'][FABLE]['since'] == '2026-11-16'


def test_transient_drop_recovers_and_stair_stepped_drop_confirms_conservative_ceiling(reading):
    day2, day3, day4 = NOW + 86400, NOW + 2 * 86400, NOW + 3 * 86400
    # Transient drop on Day 2 recovered on Day 3 never lowers active price.
    d2 = models_dev()
    fable_cost(d2)['input'] = 1
    fable_cost(d2)['output'] = 20  # stair-step part 1 (40 -> 20)
    prices.refresh_reading(day2, fetch=lambda: d2)
    assert rates(route('claude-fable-5-2'))['uncached_input_tokens'] == '8'
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '40'

    # Day 3: input recovers to 8; output drops further to 10 -> confirms 20 (conservative ceiling), holds 10 for Day 4.
    d3 = models_dev()
    fable_cost(d3)['output'] = 10
    r3 = prices.refresh_reading(day3, fetch=lambda: d3)
    assert rates(route('claude-fable-5-2'))['uncached_input_tokens'] == '8'
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '20'
    assert r3['models'][FABLE]['pending_drops']['base']['output_tokens'] == {'value': '10', 'first_seen': '2026-11-16'}

    # Day 4: output still 10 -> confirmed at 10.
    prices.refresh_reading(day4, fetch=lambda: d3)
    assert rates(route('claude-fable-5-2'))['output_tokens'] == '10'


def test_removed_model_retains_history_so_remove_and_readd_cannot_bypass_drop_guard(reading):
    day2, day3, day4 = NOW + 86400, NOW + 2 * 86400, NOW + 3 * 86400
    glm = route('zai.glm-5', 'https://bedrock-runtime.us-east-1.amazonaws.com', 'bedrock-converse')
    without_glm = models_dev()
    del without_glm['amazon-bedrock']['models']['zai.glm-5']
    r2 = prices.refresh_reading(day2, fetch=lambda: without_glm)
    assert rates(glm) is None
    assert 'amazon-bedrock/zai.glm-5' in r2['history']

    # Re-added on Day 3 at a poisoned low price (3.2 -> 0.2): held at 3.2 on Day 3 using retained history.
    cheap_glm = models_dev()
    cheap_glm['amazon-bedrock']['models']['zai.glm-5']['cost']['output'] = 0.2
    prices.refresh_reading(day3, fetch=lambda: cheap_glm)
    assert rates(glm)['output_tokens'] == '3.2'

    # Confirmed on Day 4 -> drops to 0.2.
    prices.refresh_reading(day4, fetch=lambda: cheap_glm)
    assert rates(glm)['output_tokens'] == '0.2'


def test_removed_context_surcharge_tier_waits_for_next_utc_day(reading):
    from compute_plane.native_usage import tariff_rates
    day2, day3 = NOW + 86400, NOW + 2 * 86400
    haiku = route('claude-haiku-5-5')
    no_tier = models_dev()
    no_tier['anthropic']['models']['claude-haiku-5-5']['cost']['tiers'] = []

    # Day 2: tier disappears from models.dev -> still retained to prevent under-reserving long-context calls.
    prices.refresh_reading(day2, fetch=lambda: no_tier)
    _, t2 = settings(haiku)
    assert t2.tiers_json is not None
    assert tariff_rates(t2, None)['output_tokens'] == '2.5'

    # Day 3: tier still absent -> removal confirmed.
    prices.refresh_reading(day3, fetch=lambda: no_tier)
    _, t3 = settings(haiku)
    assert t3.tiers_json is None
    assert tariff_rates(t3, None)['output_tokens'] == '0.5'


def test_tier_removal_never_masks_base_increase_and_new_lower_tier_waits_for_confirmation(reading):
    from compute_plane.native_usage import tariff_rates
    day2, day3, day4 = NOW + 86400, NOW + 2 * 86400, NOW + 3 * 86400
    haiku_wide = route('claude-haiku-5-5', window=250000)

    # Case 1: New 150k tier priced BELOW the existing 100k tier (output 2.5 -> 1.0) must wait for Day 3!
    lower_tier = models_dev()
    haiku_cost = lower_tier['anthropic']['models']['claude-haiku-5-5']['cost']
    haiku_cost['tiers'].append({
        'input': 0.2, 'output': 1.0, 'cache_read': 0.02, 'cache_write': 0.25,
        'tier': {'type': 'context', 'size': 150000},
    })
    prices.refresh_reading(day2, fetch=lambda: lower_tier)
    _, t2 = settings(haiku_wide)
    assert tariff_rates(t2, 200000)['output_tokens'] == '2.5'  # held at prior 100k rate on Day 2

    prices.refresh_reading(day3, fetch=lambda: lower_tier)
    _, t3 = settings(haiku_wide)
    assert tariff_rates(t3, 200000)['output_tokens'] == '1.0'  # confirmed on Day 3

    # Case 2: Base rates jump ABOVE the old 100k tier (output 0.5 -> 10) while the tiers disappear:
    # the old 100k tier (output 2.5) must NOT mask the new base (10) above 100k!
    base_jump = models_dev()
    base_jump['anthropic']['models']['claude-haiku-5-5']['cost'].update(
        input=2, output=10, cache_read=0.2, cache_write=2.5, tiers=[],
    )
    prices.refresh_reading(day4, fetch=lambda: base_jump)
    _, t4 = settings(haiku_wide)
    assert tariff_rates(t4, 120000)['output_tokens'] == '10'
    assert tariff_rates(t4, 200000)['output_tokens'] == '10'


def test_parent_own_tariff_spend_report_propagates_child_reference_labels(reading, tmp_path):
    from compute_plane.native_usage import UsageContract, UsageTariff
    from relay import native_spend
    from tare_tools_agent_runtime import ConversationLog
    from test_native_spend import Adapter

    own = UsageTariff('USD', 'operator contract', '2026-11-01', json.dumps(
        {'uncached_input_tokens': '1', 'cache_read_tokens': '0.1', 'cache_write_tokens': '1', 'output_tokens': '2'}))
    ref = prices.reference(route('claude-fable-5-2')['native_profile'])
    child_receipt = {'amount_committed': '0.05'}
    native_spend.record_reference_labels(child_receipt, {
        'spend': {'reference_sources': [ref['source']], 'reference_prices_read': [ref['effective_at']]},
    })
    assert child_receipt['reference_sources'] == [ref['source']]
    assert child_receipt['reference_prices_read'] == ['2026-11-14']

    # Also verify pre-dispatch marking on a reference-priced deployment.
    pre_row = {}
    native_spend.record_deployment_reference(pre_row, route('claude-fable-5-2'))
    assert pre_row['reference_sources'] == [ref['source']]
    assert pre_row['reference_prices_read'] == ['2026-11-14']

    # Parent with its OWN confirmed tariff carries child reference labels into its spend report.
    model = native_spend.SpendModel(
        Adapter(),
        policy=native_spend.SpendPolicy('5', 'USD'),
        tariff=own,
        contract=UsageContract('anthropic-exclusive', 'fixture'),
        journal=ConversationLog(),
        external_committed=lambda: Decimal('0.05'),
        external_references=lambda: native_spend.merge_reference_labels([child_receipt]),
    )
    report = model.report()
    assert report['auxiliary_committed_amount'] == '0.05'
    assert report['auxiliary_reference_priced'] is True
    assert report['reference_sources'] == [ref['source']]
    assert report['reference_prices_read'] == ['2026-11-14']


def test_provider_spend_remaining_and_quota_keep_reference_dates_and_sources(reading):
    from relay import provider_quota, provider_spend
    dep = select('claude-api-fable-5-2')
    ref = prices.reference(dep['native_profile'])
    provider_spend.declare('anthropic-api', 10.0, now=NOW)
    provider_spend.record(dep, [{
        'call_id': 'c1',
        'cost': {'currency': 'USD', 'known_amount': '0.25', 'tariff': ref},
        'normalized': {'tokens': {'input_tokens': 1000, 'output_tokens': 500}},
    }], now=NOW + 10)
    rem = provider_spend.remaining('anthropic-api', now=NOW + 20)
    assert rem['at_reference_prices'] == 0.25
    assert rem['reference_prices_read'] == ['2026-11-14']
    assert rem['reference_sources'] == [ref['source']]

    text = provider_quota.render({
        'observed_at': NOW + 20,
        'accounts': [{
            'account': 'anthropic-api', 'name': 'Anthropic API', 'kind': 'credit', 'status': 'DECLARED', 'credit': rem, 'notes': [],
        }],
    }, now=NOW + 20)
    assert 'read 2026-11-14' in text


def test_refresh_and_startup_failures_leave_durable_attempt_record(keys, monkeypatch):
    from relay import native_serve, provider_quota
    # Failed refresh writes status=failed and reason to reference-prices-attempt.json.
    assert prices.refresh_reading(NOW, fetch=lambda: (_ for _ in ()).throw(OSError('offline'))) is None
    att = prices.last_attempt()
    assert att is not None and att['status'] == 'failed' and 'OSError: offline' in att['reason']

    # Successful refresh overwrites with status=ok.
    assert prices.refresh_reading(NOW + 4000, fetch=models_dev) is not None
    att_ok = prices.last_attempt()
    assert att_ok is not None and att_ok['status'] == 'ok' and att_ok['read_at'] == NOW + 4000

    # Startup unexpected exception in refresh_reading() leaves a failed attempt record instead of failing silently.
    monkeypatch.setattr('relay.cli_discovery.discover', lambda: [])
    monkeypatch.setattr(prices, 'refresh_reading', broken_refresh)
    monkeypatch.setattr(provider_quota, 'refresh', lambda: None)
    native_serve.discover_clis()
    att_crash = prices.last_attempt()
    assert att_crash is not None and att_crash['status'] == 'failed' and 'a bug in the refresh' in att_crash['reason']
