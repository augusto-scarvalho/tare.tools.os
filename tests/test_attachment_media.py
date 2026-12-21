import io
import base64
import json
from types import SimpleNamespace
import wave

import av
from PIL import Image
import numpy as np
import pytest

from relay import attachment_sources as sources, attachment_media as media, native_agent
from relay.attachment_tools import AttachmentTools
from test_native_agent import setup, Client, deployment


def wav(samples):
    target = io.BytesIO()
    with wave.open(target, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(samples.astype('<i2').tobytes())
    return target.getvalue()


def test_pcm_without_model_then_changed_model_refreshes_cache(tmp_path, monkeypatch):
    path = tmp_path/'missing.bin'
    monkeypatch.setenv('TARE_SPEECH_MODEL', str(path))
    store = sources.InputStore(tmp_path/'audio')
    data = np.zeros(16000)
    data[8000] = 16384
    raw = wav(data)
    before = store.put_bytes('voice.wav', raw)
    text = store.load(before)
    assert b'1.00s' in text and b'peak 0.5000 at 00:00.50' in text
    assert b'No local speech model installed' in text
    path.write_bytes(b'invalid')
    after = store.put_bytes('voice.wav', raw)
    assert b'checksum mismatch' in store.load(after) and after != before
    assert store.load(before) == text


def test_silence_and_limits(monkeypatch):
    raw = wav(np.zeros(16000))
    assert 'Near silence' in sources.read_local(raw, '.wav')[0]
    monkeypatch.setattr(media, 'MAX_SECONDS', 0.25)
    with pytest.raises(ValueError, match='10 minutes'):
        media.media(raw, '.wav')
    with pytest.raises(ValueError):
        sources.read_local(b'#EXTM3U\nhttps://example.invalid/a\n', '.mp3')


def test_local_recognition_timing(monkeypatch, tmp_path):
    from pywhispercpp import model
    path = tmp_path/'fixture.bin'
    path.write_bytes(b'fixture')
    monkeypatch.setattr(media, 'MODEL_SHA256', sources.digest(b'fixture'))

    class Local:
        def __init__(self, filename, **kwargs):
            assert filename == str(path)

        def transcribe(self, data):
            assert data.dtype == np.float32 and data.shape == (16000,)
            return [SimpleNamespace(t0=25, t1=140, text='check the total')]

    monkeypatch.setattr(model, 'Model', Local)
    result = media.transcript(np.ones(16000, dtype=np.float32), str(path), 60)
    assert result[-1] == '[01:00.25 - 01:01.00] check the total'


def clip():
    buffer = io.BytesIO()
    with av.open(buffer, 'w', format='mp4') as video:
        stream = video.add_stream('mpeg4', rate=4)
        stream.codec_context.width, stream.codec_context.height = 64, 48
        for color in ['red', 'lime', 'blue']:
            for _ in range(4):
                frame = av.VideoFrame.from_image(Image.new('RGB', (64, 48), color))
                video.mux(stream.encode(frame))
        video.mux(stream.encode())
    return buffer.getvalue()


@pytest.mark.parametrize('protocol', ['bedrock-converse', 'openai-chat'])
def test_video_via_cli_file_path_sends_sample_sheet_only_to_supported_model(tmp_path, setup, protocol):
    config, directory, _ = setup
    file = tmp_path/'demo.mp4'
    file.write_bytes(clip())
    client = Client(protocol, [('tare_deliver', {'summary': 'Three colors.'})])
    model = deployment(protocol) | {'native_image_media_types': ['image/jpeg']}
    result = native_agent.run_session(config, model, directory, 'What changes?',
                                      attachment_files=(file,), client=client, local_counter=client)
    assert result['status'] == 'PROPOSED'
    sent = json.dumps(client.calls[-1][1])
    assert 'No audio track.' in sent and 'Sampled frames' in sent
    assert base64.b64encode(file.read_bytes()).decode() not in sent
    root = directory/'attachments'
    index = json.loads(next((root/'extracts').iterdir()).read_text(encoding='utf-8'))
    jpeg = (root/'sources'/index['poster']).read_bytes()
    assert (base64.b64encode(jpeg).decode() in sent) == (protocol == 'bedrock-converse')
    with Image.open(io.BytesIO(jpeg)) as sheet:
        assert sheet.getpixel((280, 160))[0] > 240
        assert sheet.getpixel((840, 160))[1] > 240
        assert sheet.getpixel((280, 504))[2] > 240
    location, raw = sources.read_local(file.read_bytes(), '.mp4', seconds=1.25)
    assert location == 'Frame at 00:01.25'
    assert Image.open(io.BytesIO(raw)).getpixel((20, 20))[1] > 240


def test_gif_inspection_respects_frame_duration_and_scoping(tmp_path, monkeypatch):
    store = sources.InputStore(tmp_path/'sources')
    gif = io.BytesIO()
    red = Image.new('RGB', (32, 32), 'red')
    red.save(gif, 'GIF')
    assert store.put_bytes('still.gif', gif.getvalue()).media_type == 'image/gif'
    gif = io.BytesIO()
    red.save(gif, 'GIF', save_all=True, append_images=[Image.new('RGB', (32, 32), 'blue')],
             duration=[800, 200], loop=0)
    ref = store.put_bytes('motion.gif', gif.getvalue())
    assert ref.media_type == sources.EXTRACT and b'1.00s per loop' in store.load(ref)
    tools = AttachmentTools(SimpleNamespace(names=(), tool_specs_json='{}'), tmp_path, store.root)
    control = SimpleNamespace(should_stop=lambda: False)
    key = store.load(ref).splitlines()[0].decode().split()[-1]

    def observe(raw, mime, question, *, cancelled):
        pixel = Image.open(io.BytesIO(raw)).getpixel((4, 4))
        return True, 'fixture', 'blue' if pixel[2] > 200 else 'red'

    monkeypatch.setattr('relay.attachment_tools.VisionTools._run_vision', observe)
    args = dict(source=key, question='What color?')
    assert tools.inspect(dict(args, seconds=0.65), 'first', control)['observation'] == 'red'
    assert tools.inspect(dict(args, seconds=0.9), 'second', control)['observation'] == 'blue'
    for bad in [-1, True, 1, 50]:
        with pytest.raises(ValueError):
            tools.inspect(dict(args, seconds=bad), 'bad', control)


def test_optional_previews_fit_byte_estimate_on_followup(tmp_path):
    store = sources.InputStore(tmp_path/'sources')
    raw = clip()
    refs = tuple(store.put_bytes(name, raw) for name in ('first.mp4', 'second.mp4'))
    window = 131072
    expanded = sources.with_previews(refs, store.root, estimated_window=window)
    assert len(expanded) == 4
    assert sum(len(base64.b64encode(store.load(r))) for r in expanded[2:]) < window//12
    assert sources.with_previews(refs, store.root, estimated_window=2048) == refs
    assert all(b'Inspect a specific frame' in store.load(r) for r in refs)
