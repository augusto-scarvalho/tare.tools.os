import io
from types import SimpleNamespace
import wave

import numpy as np
import pytest

from relay import attachment_sources as sources, attachment_media as media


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
