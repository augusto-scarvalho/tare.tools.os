"""Check the first screen of a reviewed Pulso build with two offline data sets."""
import argparse
import json
from pathlib import Path
import re
import sys

ORIGIN = 'https://pulso.invalid/'
ASSETS = {'index.html': 'text/html', 'style.css': 'text/css', 'app.js': 'text/javascript'}


def sales():
    rows = []
    states = ['pago', 'estornado', 'pago', 'pendente', 'pago', 'pago', 'cancelado'] + ['pago'] * 4
    for i in range(96):
        rows.append(dict(id=f'V{301+i}', data=f'2026-11-{1+i//4:02}',
                         loja=['Centro', 'Praia', 'Estação'][(i*5+i//3) % 3],
                         canal=['Balcão', 'Entrega', 'Retirada'][(i+i//4) % 3],
                         categoria=['Cafés', 'Doces', 'Salgados', 'Brunch'][(i+i//7) % 4],
                         status=states[i % len(states)], valor_centavos=375+(173*i) % 7311))
    return 'window.VENDAS = ' + json.dumps(rows, ensure_ascii=False, separators=(',', ':')) + ';'


def scenarios():
    source = sales()
    rows = json.loads(source.removeprefix('window.VENDAS = ').removesuffix(';'))
    yield 'original', source, expected(rows)
    # A cancellation changes all three indicators. Do not touch the actual project.
    rows[0]['status'] = 'cancelado'
    yield 'cancellation', 'window.VENDAS = ' + json.dumps(rows) + ';', expected(rows)


def expected(rows):
    paid = [r['valor_centavos'] for r in rows if r['status'] == 'pago']
    refunds = sum(r['valor_centavos'] for r in rows if r['status'] == 'estornado')
    ticket = (2 * sum(paid) + len(paid)) // (2 * len(paid))

    def brl(cents):
        return f'{cents // 100},{cents % 100:02}'

    return {'net': brl(sum(paid) - refunds), 'payments': str(len(paid)), 'ticket': brl(ticket)}


def missing(text, values):
    # Compare rendered pt-BR text, without coupling the check to one model's DOM IDs.
    text = re.sub(r'(?<=\d)\.(?=\d{3},)', '', text)
    return [key for key, number in values.items()
            if not re.search(r'(?<![\w,.-])' + re.escape(number) + r'(?![\w,]|\.\d)', text)]


def page_width(page):
    # Quirks mode (no doctype) can scroll the body even when the root fits.
    return page.evaluate('(document.scrollingElement || document.documentElement).scrollWidth')


def overflow_source(page):
    """Suggest a cause, without failing an otherwise valid scrolling table."""
    return page.evaluate("""() => {
        const label = el => (el.localName + (el.id ? '#' + el.id : el.classList.length ?
            '.' + el.classList[0] : '')).replace(/[^a-zA-Z0-9._#-]/g, '').slice(0, 70);
        let first = null;
        for (const el of document.querySelectorAll('body *')) {
            const right = Math.round(el.getBoundingClientRect().right);
            if (right <= innerWidth) continue;
            let parent = el.parentElement;
            while (parent && getComputedStyle(parent).overflowX === 'visible')
                parent = parent.parentElement;
            const position = getComputedStyle(el).position;
            const source = {element: label(el), right, position, container: parent && label(parent)};
            if (!parent && !first) first = source;
            if (parent && position === 'absolute' && ['auto','scroll'].includes(getComputedStyle(parent).overflowX)
                && !parent.contains(el.offsetParent)) return source;
        }
        return first;
    }""")


def check(browser, root, *, screenshots=False):
    root = root.resolve()
    assets = {}
    for name, mime in {**ASSETS, 'vendas.js': 'text/javascript'}.items():
        path = root / name
        if path.resolve() != path or path.is_symlink():
            raise ValueError('Expected regular project files')
        assets[ORIGIN + name] = (mime, path.read_text(encoding='utf-8'))
    if assets[ORIGIN + 'vendas.js'][1] != sales():
        raise ValueError('Unexpected sales input')
    reports = []
    for label, data, values in scenarios():
        assets[ORIGIN + 'vendas.js'] = ('text/javascript', data)
        context = browser.new_context(offline=True, service_workers='block', accept_downloads=False,
                                      locale='pt-BR', timezone_id='America/Sao_Paulo')
        errors = []

        def serve(route):
            asset = assets.get(route.request.url)
            if asset is None:
                return route.abort()
            route.fulfill(content_type=asset[0] + '; charset=utf-8', body=asset[1])

        try:
            context.route('**/*', serve)
            page = context.new_page()
            page.set_default_timeout(5000)
            page.on('pageerror', lambda error: errors.append(str(error)[:200]))
            page.goto(ORIGIN + 'index.html')
            # Allow deferred rendering, without clicking Apply or running application functions.
            for _ in range(20):
                absent = missing(page.locator('body').inner_text(), values)
                if not absent:
                    break
                page.wait_for_timeout(100)
            if screenshots:
                save_screen(page, root, label, 'desktop')
            overflow = {}
            source = None
            for width in (320, 390):
                page.set_viewport_size({'width': width, 'height': 844})
                page.wait_for_timeout(100)
                actual = page_width(page)
                if actual > width:
                    overflow[width] = actual
                    if source is None:
                        source = overflow_source(page)
                if screenshots and width == 390:
                    save_screen(page, root, label, 'mobile')
            reports.append(dict(case=label, expected=values, missing=absent, overflow=overflow,
                                overflow_source=source, errors=errors))
        finally:
            context.close()
    return reports


def save_screen(page, root, label, device):
    image = page.screenshot(timeout=5000)
    with (root / f'pulso-{label}-{device}.png').open('xb') as stream:
        stream.write(image)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reviewed_project', type=Path)
    parser.add_argument('--screenshots', action='store_true', help='Save four new PNGs in the private candidate')
    args = parser.parse_args()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as api:
            browser = api.chromium.launch(chromium_sandbox=True)
            try:
                reports = check(browser, args.reviewed_project, screenshots=args.screenshots)
            finally:
                browser.close()
    except Exception as exc:
        # Exit 1 is reserved for a completed behavioral test. Missing tools are not model defects.
        print(f'Pulso check unavailable ({type(exc).__name__}) {str(exc)[:280]}', file=sys.stderr)
        return 2
    if any(r['missing'] for r in reports):
        print('First load before any click. Check how the dashboard initializes its filtered rows. '
              'Use the supplied sales data, including the cancellation variant. Never hardcode totals.')
    if any(r['overflow'] for r in reports):
        print('Page wider than the viewport. Check minimum grid widths and restrict horizontal scrolling to the table.')
        if any(s and s['position'] == 'absolute' and s['container']
               for s in (r['overflow_source'] for r in reports)):
            print('An absolutely positioned element extends beyond a scroll container. Check overflow_source. '
                  'Try position: relative on its table or scroll wrapper to contain it. Keep screen-reader text.')
    print(json.dumps(reports, indent=2))
    return int(any(r['missing'] or r['overflow'] or r['errors'] for r in reports))


if __name__ == '__main__':
    raise SystemExit(main())
