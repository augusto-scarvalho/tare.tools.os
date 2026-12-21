"""Decode explicitly supplied media locally. Never resolve a URL, playlist or external track."""
import hashlib
import io
import math
from pathlib import Path

import av
import numpy as np

AUDIO = {'.wav': 'wav', '.mp3': 'mp3', '.flac': 'flac', '.m4a': 'mov',
         '.ogg': 'ogg', '.oga': 'ogg', '.opus': 'ogg', '.aac': 'aac'}
RATE = 16000
MAX_SECONDS = 600
MODEL_SHA256 = '422f1ae452ade6f30a004d7e5c6a43195e4433bc370bf23fac9cc591f01a8898'


def refuse_io(*args, **kwargs):
    raise ValueError('External tracks are not supported.')


def open_media(raw, suffix):
    return av.open(io.BytesIO(raw), format=AUDIO[suffix], io_open=refuse_io,
                   options={'protocol_whitelist': 'none', 'max_streams': '16',
                            'enable_drefs': '0', 'use_absolute_path': '0'})


def duration(container):
    if container.duration is not None:
        return float(container.duration / av.time_base)


def stamp(t):
    n = round(t * 100)
    return f'{n//6000:02}:{n//100%60:02}.{n%100:02}'


def samples(container, stream):
    resampler = av.AudioResampler(format='flt', layout='mono', rate=RATE)
    chunks = []
    count = 0
    stream.thread_count = 1
    for frame in container.decode(stream):
        for part in resampler.resample(frame):
            count += part.samples
            if count > RATE*MAX_SECONDS:
                raise ValueError('Attach a clip up to 10 minutes.')
            chunks.append(part.to_ndarray()[0])
    chunks.extend(part.to_ndarray()[0] for part in resampler.resample(None))
    if not chunks:
        raise ValueError('No audio samples.')
    values = np.concatenate(chunks)
    if not values.size or not np.isfinite(values).all():
        raise ValueError('No audio samples.')
    return values


def transcript(audio, model, start):
    if not model:
        return ['Speech not transcribed. No local speech model installed.']
    try:
        with Path(model).open('rb') as file:
            if hashlib.file_digest(file, 'sha256').hexdigest() != MODEL_SHA256:
                return ['Speech not transcribed. Local model checksum mismatch.']
        from pywhispercpp.model import Model
        engine = Model(model, n_threads=2, language='auto', print_progress=False, print_realtime=False,
                       print_timestamps=False, context_params={'use_gpu': False})
        segments = engine.transcribe(audio)
        end = len(audio)/RATE
        lines = [f'[{stamp(start+s.t0/100)} - {stamp(start+min(s.t1/100, end))}] {s.text.strip()}'
                 for s in segments if s.text.strip() and s.t0/100 < end]
        return ['Automatic transcript (approximate):', *lines] if lines else ['No speech recognized.']
    except Exception:
        return ['Speech not transcribed. Local recognition failed.']


def sound(container, model, origin=0):
    if not container.streams.audio:
        raise ValueError('No audio track.')
    stream = container.streams.audio[0]
    if (duration(container) or 0) > MAX_SECONDS:
        raise ValueError('Attach a clip up to 10 minutes.')
    start = max(0, float((stream.start_time or 0)*stream.time_base) - origin)
    audio = samples(container, stream)
    magnitude = np.abs(audio)
    peak = float(magnitude.max())
    rms = math.sqrt(float(np.mean(np.square(audio, dtype=np.float64))))
    report = [f'Audio track 1: {len(audio)/RATE:.2f}s, {stream.codec_context.sample_rate} Hz, '
              f'{stream.codec_context.channels} channel(s).',
              f'Mono at 16 kHz: peak {peak:.4f} at {stamp(start+magnitude.argmax()/RATE)}, RMS {rms:.4f}.']
    if peak < 0.0001:
        report.append('Near silence. Speech recognition skipped.')
    else:
        report.extend(transcript(audio, model, start))
    return '\n'.join(report)


def media(raw, suffix, model=None):
    with open_media(raw, suffix) as container:
        return sound(container, model), None
