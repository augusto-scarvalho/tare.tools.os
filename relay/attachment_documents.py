"""Local document extraction. No Office automation, formula evaluation or external resources."""
import io
import posixpath
import re
import zipfile

from defusedxml.ElementTree import fromstring

OFFICE = {'.docx', '.xlsx', '.pptx'}
DOCUMENTS = OFFICE | {'.pdf'}
MAX_PART = 12 * 1024 * 1024
MAX_TEXT = 2_000_000


def tag(node):
    return node.tag.rsplit('}', 1)[-1]


def xml(archive, name):
    return fromstring(archive.read(name), forbid_dtd=True)


def text(node):
    return ''.join(e.text or '' for e in node.iter() if tag(e) == 't')


def relations(archive, path):
    directory, file = posixpath.split(path)
    rels = f'{directory}/_rels/{file}.rels'
    if rels not in archive.namelist():
        return {}
    result = {}
    for entry in xml(archive, rels):
        if entry.get('TargetMode') != 'External':
            target = posixpath.join(directory, entry.get('Target', ''))
            result[entry.get('Id')] = posixpath.normpath(target).lstrip('/')
    return result


def relation_id(element):
    return next((v for k, v in element.attrib.items() if k.endswith('}id')), None)


def paragraphs(doc):
    return [text(p) for p in doc.iter() if tag(p) == 'p']


def word(archive):
    doc = xml(archive, 'word/document.xml')
    for number, value in enumerate(paragraphs(doc), 1):
        if value.strip():
            yield f'Paragraph {number}: {value}'


def slides(archive):
    main = 'ppt/presentation.xml'
    links = relations(archive, main)
    for n, slide in enumerate((s for s in xml(archive, main).iter() if tag(s) == 'sldId'), 1):
        part = links[relation_id(slide)]
        yield f'Slide {n}: ' + '\n'.join(paragraphs(xml(archive, part)))
        for path in relations(archive, part).values():
            if re.fullmatch(r'ppt/notesSlides/notesSlide\d+\.xml', path):
                yield f'Slide {n} notes: ' + '\n'.join(paragraphs(xml(archive, path)))


def spreadsheet(archive):
    main = 'xl/workbook.xml'
    links = relations(archive, main)
    shared = []
    if 'xl/sharedStrings.xml' in archive.namelist():
        shared = [text(si) for si in xml(archive, 'xl/sharedStrings.xml') if tag(si) == 'si']
    for sheet in xml(archive, main).iter():
        if tag(sheet) != 'sheet':
            continue
        name = sheet.attrib['name']
        yield f'Sheet {name} ({sheet.get("state", "visible")})'
        part = links[relation_id(sheet)]
        for cell in xml(archive, part).iter():
            if tag(cell) != 'c':
                continue
            values = {tag(e): e for e in cell}
            if not {'f', 'v', 'is'}.intersection(values):
                continue
            value = values['v'].text or '' if 'v' in values else ''
            kind = cell.get('t')
            if kind == 's' and value:
                value = shared[int(value)]
            elif kind == 'inlineStr':
                value = text(cell)
            elif kind == 'b':
                value = 'TRUE' if value == '1' else 'FALSE'
            if 'f' in values:
                value = f'={values["f"].text or "[shared formula]"} (cached: {value or "unavailable"})'
            yield f'{name}!{cell.attrib["r"]}: {value}'


def office(data, suffix):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        parts = archive.infolist()
        if (len(parts) > 2048 or len(set(archive.namelist())) != len(parts)
                or sum(p.file_size for p in parts) > 48 * 1024 * 1024
                or any(p.file_size > MAX_PART or p.flag_bits & 1 or p.filename.lower().endswith('vbaproject.bin')
                       for p in parts)):
            raise ValueError('Office package exceeds safe limits or contains macros.')
        reader = {'.docx': word, '.xlsx': spreadsheet, '.pptx': slides}[suffix]
        yield from reader(archive)


def pdf(data):
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(data)
    try:
        if len(doc) > 500:
            raise ValueError('Use at most 500 PDF pages.')
        for i in range(len(doc)):
            page = doc[i]
            try:
                chars = page.get_textpage()
                if chars.count_chars() > MAX_TEXT:
                    raise ValueError('Split this document into smaller sections.')
                body = chars.get_text_bounded().replace('\r\n', '\n').strip()
                chars.close()
                yield f'Page {i+1}: ' + (body or '[No embedded text. Inspect this page visually.]')
            finally:
                page.close()
    finally:
        doc.close()


def pdf_image(data, number):
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(data)
    try:
        if not 1 <= number <= len(doc):
            raise ValueError('Invalid PDF page.')
        page = doc[number-1]
        scale = 1440 / max(page.get_size())
        return page.render(scale=scale).to_pil().convert('RGB')
    finally:
        doc.close()


def document(data, suffix):
    rows = pdf(data) if suffix == '.pdf' else office(data, suffix)
    result = io.StringIO()
    for row in rows:
        if result.tell() + len(row) + 1 > MAX_TEXT:
            raise ValueError('Split this document into smaller sections.')
        result.write(row.replace('\x00', '') + '\n')
    if not result.tell():
        raise ValueError('No readable document text.')
    return result.getvalue()
