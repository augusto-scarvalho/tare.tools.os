import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from PIL import Image

from relay import native_agent, native_attachments, attachment_sources as sources
from relay.attachment_tools import AttachmentTools
from test_native_agent import setup, Client, deployment


def package(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return stream.getvalue()


def pdf():
    # Plain text followed by a page with shapes only.
    objects = [
        '<< /Type /Catalog /Pages 2 0 R >>',
        '<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] /MediaBox [0 0 300 240] >>',
        '<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>',
        '<< /Type /Page /Parent 2 0 R /Resources << >> /Contents 7 0 R >>',
        '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    for content in ('BT /F1 16 Tf 30 150 Td (Invoice 872) Tj ET', '1 0 0 rg 0 0 300 240 re f'):
        objects.append(f'<< /Length {len(content)} >>\nstream\n{content}\nendstream')
    text = '%PDF-1.4\n'
    xref = 'xref\n0 8\n0000000000 65535 f \n'
    for number, obj in enumerate(objects, 1):
        xref += f'{len(text):010} 00000 n \n'
        text += f'{number} 0 obj\n{obj}\nendobj\n'
    return (text + xref + f'trailer\n<< /Size 8 /Root 1 0 R >>\nstartxref\n{len(text)}\n%%EOF\n').encode()


def test_pdf_scan_has_a_preview_and_focused_inspection_replays(tmp_path, monkeypatch):
    store = sources.InputStore(tmp_path/'in')
    ref = store.put_bytes('invoice.pdf', pdf())
    data = store.load(ref)
    assert sources.with_previews((ref,), store.root)[1].media_type == 'image/jpeg'
    assert b'Page 1: Invoice 872' in data and b'Page 2: [No embedded text' in data
    key = data.splitlines()[0].decode().split()[-1]
    seen = []

    def observe(raw, mime, question, *, cancelled):
        with Image.open(io.BytesIO(raw)) as page:
            assert page.getpixel((20, 20))[0] > 245 and page.getpixel((20, 20))[1] < 10
        seen.append(question)
        return True, 'fixture', 'Red rectangle'

    monkeypatch.setattr('relay.attachment_tools.VisionTools._run_vision', observe)
    tools = AttachmentTools(SimpleNamespace(names=(), tool_specs_json='{}'), tmp_path, store.root)
    control = SimpleNamespace(should_stop=lambda: False)
    args = {'source': key, 'page': 2, 'question': 'Which color?'}
    assert tools.inspect({}, 'list', control)['sources'][0]['source'] == key
    for _ in range(2):
        assert tools.inspect(args, 'effect', control)['observation'] == 'Red rectangle'
    assert seen == ['Which color?']
    with pytest.raises(ValueError):
        tools.inspect(dict(args, page=3), 'invalid', control)
    with pytest.raises(ValueError):
        tools.inspect({'source': '../invoice.pdf'}, 'escape', control)
    other = AttachmentTools(tools.tools, tmp_path/'other', tmp_path/'other'/'attachments')
    with pytest.raises(FileNotFoundError):
        other.inspect({'source': key}, 'other', control)


def test_search_beyond_preview_after_resume_and_cache_reuse(tmp_path, setup, monkeypatch):
    config, directory, _ = setup
    content = package({'word/document.xml': '<body><p><t>' + 'item '*2100 +
                       '</t></p><p><t>Ticket </t><t>Z991</t></p></body>'})
    store = sources.InputStore(tmp_path/'drafts')
    path = tmp_path/'minutes.docx'
    path.write_bytes(content)
    ref = store.import_file(path)
    path.unlink()
    monkeypatch.setattr(sources, 'read_local', lambda *_: pytest.fail('cache missed'))
    assert store.put_bytes('minutes.docx', content) == ref
    key = store.load(ref).splitlines()[0].decode().split()[-1]
    client = Client('openai-chat', [('tare_deliver', {'summary': 'Received.'}),
                                   ('inspect_attachment', {'source': key, 'query': 'ticket'}),
                                   ('tare_deliver', {'summary': 'Found the ticket.'})])
    native_agent.run_session(config, deployment('openai-chat'), directory, 'Read the minutes.',
                             attachments=(ref,), attachment_root=store.root, client=client, local_counter=client)
    assert 'Z991' not in json.dumps(client.calls[-1][1])
    (store.root/'extracts'/key).unlink()
    result = native_agent.run_session(None, None, directory, resume=True, message_id='more',
                                      follow_up='Which ticket?', client=client, local_counter=client)
    assert result['status'] == 'PROPOSED'
    assert 'Paragraph 2: Ticket Z991' in json.dumps(client.calls[-1][1])


def test_excel_reports_formula_without_recalculation(tmp_path):
    xlsx = package({
        'xl/workbook.xml': '<book xmlns:r="r"><sheet name="Sales" r:id="s"/></book>',
        'xl/_rels/workbook.xml.rels': '<rels><rel Id="s" Target="/xl/worksheets/sheet1.xml"/></rels>',
        'xl/sharedStrings.xml': '<sst><si><t>Amount</t></si></sst>',
        'xl/worksheets/sheet1.xml': '<row><c r="A1" t="s"><v>0</v></c><c r="A2"><v>7</v></c>'
                                     '<c r="A3"><f>A2*2</f><v>11</v></c></row>',
    })
    store = sources.InputStore(tmp_path/'draft')
    ref = store.put_bytes('sales.XLSX', xlsx)
    data = store.load(ref)
    assert b'Sales!A1: Amount' in data and b'Sales!A3: =A2*2 (cached: 11)' in data
    (store.root/'sources'/sources.digest(xlsx)).write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed'):
        native_attachments.prepare(tmp_path/'session', (ref,), source_root=store.root)


def test_previous_attachment_session_keeps_its_catalog_on_resume(setup, tmp_path, monkeypatch):
    config, directory, _ = setup
    client = Client('openai-chat', [('tare_deliver', {'summary': 'Ready.'}),
                                   ('tare_deliver', {'summary': 'Read the invoice.'})])
    # Reproduce a pre-reader session with the original tool catalog and no feature flag.
    with monkeypatch.context() as old:
        old.setattr('relay.attachment_tools.AttachmentTools', lambda tools, *_: tools)
        native_agent.run_session(config, deployment('openai-chat'), directory, 'Review the files.',
                                 accept_attachments=True, client=client, local_counter=client)
    state = directory/'native-agent.json'
    saved = json.loads(state.read_text('utf-8'))
    del saved['attachment_reader']
    state.write_text(json.dumps(saved), encoding='utf-8')
    file = tmp_path/'invoice.pdf'
    file.write_bytes(pdf())
    result = native_agent.run_session(None, None, directory, resume=True, message_id='invoice',
                                      follow_up='What number?', attachment_files=(file,),
                                      client=client, local_counter=client)
    assert result['status'] == 'PROPOSED'
    assert 'Invoice 872' in json.dumps(client.calls[-1][1])
    assert 'inspect_attachment' not in json.dumps(client.calls[-1][1]['tools'])


def test_slide_order_and_speaker_notes():
    pptx = package({
        'ppt/presentation.xml': '<slides xmlns:r="r"><sldId r:id="s"/></slides>',
        'ppt/_rels/presentation.xml.rels': '<rels><rel Id="s" Target="slides/slide5.xml"/></rels>',
        'ppt/slides/slide5.xml': '<p><t>Launch</t></p>',
        'ppt/slides/_rels/slide5.xml.rels':
            '<rels><rel Id="n" Target="../notesSlides/notesSlide2.xml"/></rels>',
        'ppt/notesSlides/notesSlide2.xml': '<p><t>Delay until April</t></p>',
    })
    text, _ = sources.read_local(pptx, '.pptx')
    assert 'Slide 1: Launch' in text and 'Slide 1 notes: Delay until April' in text


@pytest.mark.parametrize('parts', [{'word/document.xml': '<!DOCTYPE foo><body/>'},
                                   {'word/document.xml': '<p><t>Hi</t></p>', 'word/vbaProject.bin': 'x'}])
def test_reject_unsafe_packages_before_storing(tmp_path, parts):
    with pytest.raises(ValueError, match='letter.docx'):
        sources.InputStore(tmp_path).put_bytes('letter.docx', package(parts))
    assert not list(tmp_path.iterdir())
