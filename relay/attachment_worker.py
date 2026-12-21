"""One offline reader per process. All inputs and outputs are inside a private temporary directory."""
import json
from pathlib import Path
import sys

def main():
    from attachment_documents import DOCUMENTS, document, pdf_image
    options = json.loads(Path('request.json').read_text('utf-8'))
    suffix = options['suffix']
    raw = Path('input').read_bytes()
    image = None
    if suffix in DOCUMENTS:
        if 'page' in options:
            image = pdf_image(raw, options['page'])
            text = f"Page {options['page']}"
        else:
            text = document(raw, suffix)
    else:
        from attachment_media import media
        text, image = media(raw, suffix, options.get('model'))
    if image is not None:
        image.thumbnail((1440, 1440))
        image.convert('RGB').save('preview.jpg', quality=87)
    Path('text').write_bytes(text.encode('utf-8'))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # No parser output, file contents or host paths in user-visible errors.
        if type(error) is ValueError and str(error) in {
            'Split this document into smaller sections.', 'No readable document text.',
            'Office package exceeds safe limits or contains macros.', 'Use at most 500 PDF pages.',
            'Invalid PDF page.',
            'No audio samples.', 'No audio track.', 'Attach a clip up to 10 minutes.',
        }:
            Path('error').write_text(str(error), encoding='utf-8')
        sys.exit(1)
