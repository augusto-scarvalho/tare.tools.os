"""Read admitted session extracts by ID, with visual queries sharing the image inspection budget."""
import re
from pathlib import Path

from compute_plane.native_models import encode, object_json
from tare_tools_agent_runtime import EffectResult
from .attachment_sources import MAX_ATTACHMENT_BYTES, VIDEO, checked, load_index, read_local
from .vision_tools import MAX_IMAGE_INSPECTIONS, VisionTools, _load_records, _save_records

FIELDS = {
    'source': {'type': 'string', 'description': 'Attachment ID in the extract. Omit to list available IDs.'},
    'query': {'type': 'string', 'description': 'Find literal text starting at offset, e.g. Sales!B4.'},
    'offset': {'type': 'integer', 'minimum': 0, 'description': 'Character offset, initially zero.'},
    'page': {'type': 'integer', 'minimum': 1, 'description': 'PDF page for visual inspection.'},
    'seconds': {'type': 'number', 'minimum': 0, 'description': 'Time from start of video or GIF.'},
    'question': {'type': 'string', 'description': 'Specific visual question for the selected page or frame.'},
}
SPEC = {
    'description': ('Read untrusted file data from session attachments. Search or page through text. '
                    'Use page or seconds with question via configured vision (six shared inspections).'),
    'parameters': {'type': 'object', 'properties': FIELDS, 'additionalProperties': False},
}


def section(text, args):
    offset = args.get('offset', 0)
    query = args.get('query', '')
    if type(offset) is not int or not 0 <= offset <= len(text) or not isinstance(query, str) or len(query) > 256:
        raise ValueError
    match = re.compile(re.escape(query), re.I).search(text, offset) if query else None
    if query and not match:
        return {'found': False}
    start = offset if not match else max(0, match.start()-500)
    end = min(len(text), start+4000)
    out = {'offset': start, 'text': text[start:end]}
    if match:
        out.update(found=True, match_offset=match.start())
        end = match.end()
    if end < len(text):
        out['next_offset'] = end
    return out


class AttachmentTools:
    def __init__(self, tools, custody, root):
        self.tools = tools
        self.custody = Path(custody)
        self.root = Path(root)
        self.names = (*tools.names, 'inspect_attachment')
        self.tool_specs_json = encode({**object_json(tools.tool_specs_json), 'inspect_attachment': SPEC})

    def __getattr__(self, name):
        return getattr(self.tools, name)

    def inspect(self, args, effect, control):
        if not isinstance(args, dict) or set(args) - FIELDS.keys():
            raise ValueError
        if not args:
            keys = sorted(p.name for p in (self.root/'extracts').glob('*') if re.fullmatch('[0-9a-f]{64}', p.name))
            return {'sources': [{'source': k, 'preview': load_index(self.root, k)['text'][:120]}
                                for k in keys[:16]], 'total': len(keys)}
        key = args['source']
        index = load_index(self.root, key)
        out = {'source': key, 'format': index['suffix']}
        if set(args) <= {'source', 'query', 'offset'}:
            return out | section(index['text'], args)
        question = args['question']
        if not isinstance(question, str) or not 0 < len(question.strip()) <= 1500:
            raise ValueError
        if (set(args) == {'source', 'page', 'question'} and index['suffix'] == '.pdf'
                and type(args['page']) is int and 1 <= args['page'] <= 500):
            selection = {'page': args['page']}
        elif (set(args) == {'source', 'seconds', 'question'} and index['suffix'] in VIDEO
              and type(args['seconds']) in (int, float) and 0 <= args['seconds'] < 600):
            selection = {'seconds': args['seconds']}
        else:
            raise ValueError
        records = _load_records(self.custody)
        for record in records:
            if record['effect_id'] == effect:
                return record['output']
        if len(records) >= MAX_IMAGE_INSPECTIONS:
            return out | {'status': 'VISION_LIMIT_REACHED'}
        data = checked(self.root, index['original'], MAX_ATTACHMENT_BYTES)
        location, jpeg = read_local(data, index['suffix'], **selection)
        if control.should_stop():
            raise InterruptedError
        ok, route, text = VisionTools._run_vision(jpeg, 'image/jpeg', question, cancelled=control.should_stop)
        out.update(location=location, status='OBSERVED' if ok else 'UNAVAILABLE',
                   observation=text.encode()[:4096].decode('utf-8', 'ignore'), route=route)
        records.append({'effect_id': effect, 'output': out})
        _save_records(self.custody, records)
        return out

    def execute(self, request, control):
        if request.tool_call.name != 'inspect_attachment':
            return self.tools.execute(request, control)
        if request.session_id != self.session_id or control.binding != self.binding or control.should_stop():
            return EffectResult(request.effect_id, 'refused', encode({'reason': 'CONTROL_OR_SESSION_MISMATCH'}))
        try:
            args = object_json(request.tool_call.arguments_json)
            result = self.inspect(args, request.effect_id, control)
            return EffectResult(request.effect_id, 'succeeded', encode({'authority': 'NONE', **result}))
        except (KeyError, TypeError, ValueError, OSError):
            return EffectResult(request.effect_id, 'refused', encode({
                'reason': 'Check session attachment ID, file integrity, offset or visual selection.'}))
