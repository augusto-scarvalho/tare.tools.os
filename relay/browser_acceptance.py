"""Standalone, consent-gated browser check. Use only the host copy with isolated Python."""
import json
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit

ORIGIN = 'https://candidate.invalid/'
MIME = {'.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.mjs': 'text/javascript',
        '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png', '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.woff2': 'font/woff2'}


def assets(root, names):
    """Fetches can only address this bounded in-memory map, never a path suggested by a page."""
    root = root.resolve()
    remaining = 8 * 1024 * 1024
    result = {}
    for name in names:
        path = root / name
        if (not name or any(p.startswith('.') or not p for p in name.split('/'))
                or ':' in name or '\\' in name or path.resolve() != path or path.is_symlink()
                or not path.is_file() or path.suffix.lower() not in MIME or path.stat().st_size > remaining):
            raise ValueError('Expected small, regular static files in the plan.')
        with path.open('rb') as stream:
            body = stream.read(remaining + 1)
        remaining -= len(body)
        if remaining < 0:
            raise ValueError('Static project exceeds the browser check budget.')
        result['/' + name] = (MIME[path.suffix.lower()], body)
    return result


def perform(page, step):
    action, text = step['action'], step['text']
    if action == 'reload':
        page.reload()
    elif action == 'press':
        page.keyboard.press(text)
    elif action == 'fill':
        page.get_by_label(text, exact=True).fill(step['value'])
    elif action == 'select':
        page.get_by_label(text, exact=True).select_option(label=step['value'])
    elif action == 'click':
        page.get_by_text(text, exact=True).click()
    elif action == 'expect':
        page.get_by_text(text, exact=True).first.wait_for(state='visible')
    else:
        raise ValueError('Unknown browser action.')


def journey(browser, files, steps, width):
    from playwright.sync_api import TimeoutError as BrowserTimeout
    context = browser.new_context(viewport={'width': width, 'height': 820}, offline=True,
                                  service_workers='block', accept_downloads=False)
    missing, errors = set(), []

    def serve(route):
        url = route.request.url
        entry = files.get(unquote(urlsplit(url).path)) if url.startswith(ORIGIN) else None
        if entry is None or route.request.method != 'GET':
            missing.add(route.request.resource_type)
            return route.abort()
        mime, data = entry
        route.fulfill(content_type=mime, body=data)

    failure = ''
    try:
        context.route('**/*', serve)
        page = context.new_page()
        page.set_default_timeout(2200)
        page.on('pageerror', lambda error: errors.append(error.name[:60]) if not errors else None)
        page.goto(ORIGIN + 'index.html')
        for i, step in enumerate(steps, 1):
            try:
                perform(page, step)
            except BrowserTimeout:
                failure = f"step {i} {step['action']} {json.dumps(step['text'])} timed out"
                break
        page.wait_for_timeout(100)
        actual = page.evaluate('(document.scrollingElement || document.documentElement).scrollWidth')
        with Path(f'tare-browser-{width}.png').open('xb') as image:
            image.write(page.screenshot())
        if missing:
            print(f'{width}px: offline inputs unavailable ({", ".join(sorted(missing))}).')
            return 2
        if errors:
            failure = f'page error: {errors[0]}'
        if actual > width:
            failure += f' page width {actual}px exceeds {width}px. Check grid minimums and local scrolling.'
        print(f'{width}px: ' + (failure or f'{len(steps)} steps passed, no page errors or horizontal overflow.'))
        return int(bool(failure))
    finally:
        context.close()


def main():
    try:
        from playwright.sync_api import sync_playwright
        spec = json.loads(sys.argv[1])
        files = assets(Path.cwd(), spec['files'])
        with sync_playwright() as pw:
            browser = pw.chromium.launch(chromium_sandbox=True)
            try:
                return max(journey(browser, files, spec['steps'], w) for w in (1280, 360))
            finally:
                browser.close()
    except Exception as exc:
        # Exit 1 is exclusively a completed, failed check. Never ask a model to fix the test environment.
        print(f'Browser check incomplete ({type(exc).__name__}). Check Playwright, Chromium and the static inputs.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
