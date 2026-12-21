"""Decode explicitly supplied media locally. Never resolve a URL, playlist or external track."""
import hashlib
import io
import math
from pathlib import Path

import av
import numpy as np
from PIL import Image, ImageDraw

AUDIO = {'.wav': 'wav', '.mp3': 'mp3', '.flac': 'flac', '.m4a': 'mov',
         '.ogg': 'ogg', '.oga': 'ogg', '.opus': 'ogg', '.aac': 'aac'}
VIDEO = {'.mp4': 'mov', '.m4v': 'mov', '.mov': 'mov', '.mkv': 'matroska', '.webm': 'matroska'}
RATE = 16000
MAX_SECONDS = 600
MODEL_SHA256 = '422f1ae452ade6f30a004d7e5c6a43195e4433bc370bf23fac9cc591f01a8898'


def refuse_io(*args, **kwargs):
    raise ValueError('External tracks are not supported.')


def open_media(raw, suffix):
    return av.open(io.BytesIO(raw), format=(AUDIO | VIDEO)[suffix], io_open=refuse_io,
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


def positions(length, seconds):
    if not 0 < length <= MAX_SECONDS:
        raise ValueError('Attach a clip up to 10 minutes.')
    if seconds is not None:
        if not 0 <= seconds < length:
            raise ValueError('Timestamp outside clip.')
        return [seconds]
    return [0, length/3, length*2/3, max(length*2/3, length-0.05)]


def preview(frames, seconds, summary):
    if not frames:
        raise ValueError('No video frames.')
    if seconds is not None:
        time, image = frames[0]
        return f'Frame at {stamp(time)}', image
    sheet = Image.new('RGB', (1120, 688), '#12161c')
    draw = ImageDraw.Draw(sheet)
    for i, (time, image) in enumerate(frames):
        x, y = i%2*560, i//2*344
        image.thumbnail((560, 320))
        sheet.paste(image, (x+(560-image.width)//2, y+(320-image.height)//2))
        draw.text((x+8, y+322), stamp(time), fill='white')
    times = ', '.join(stamp(time) for time, _ in frames)
    return (f'{summary}\nSampled frames (reading order): {times}. '
            'Inspect a specific frame with seconds and question. Samples may miss motion.'), sheet


def animation(raw, seconds):
    with Image.open(io.BytesIO(raw), formats=['GIF']) as image:
        size = image.width*image.height
        times = []
        length = 0.
        while True:
            if (len(times)+1)*size > 150_000_000 or len(times) >= 600 or size > 16_000_000:
                raise ValueError('Use a shorter or smaller animation.')
            times.append(length)
            length += (image.info.get('duration') or 100)/1000
            try:
                image.seek(len(times))
            except EOFError:
                break
        frames = []
        for position in positions(length, seconds):
            n = max(i for i, t in enumerate(times) if t <= position)
            image.seek(n)
            frames.append((times[n], image.convert('RGB')))
        return preview(frames, seconds, f'GIF: {len(times)} frames over {length:.2f}s per loop.')


def picture(frame):
    if frame.width*frame.height > 16_000_000:
        raise ValueError('Use a smaller video.')
    image = frame.to_image()
    rotation = getattr(frame, 'rotation', 0)
    if rotation in (-90, 90, 180, -180):
        image = image.rotate(rotation, expand=True)
    image.thumbnail((1440, 1440))
    return image


def frame_at(container, stream, position, origin):
    if position:
        container.seek(int((position+origin)*av.time_base), backward=True)
    last = None
    for frame in container.decode(stream):
        if frame.time is None:
            continue
        time = max(0., frame.time-origin)
        if time > position and last:
            break
        last = time, frame
        if time >= position:
            break
    if not last:
        raise ValueError('No video frames.')
    return last[0], picture(last[1])


def video(raw, suffix, container, model, seconds):
    stream = container.streams.video[0]
    stream.thread_count = 1
    codec = stream.codec_context
    if not 0 < codec.width*codec.height <= 16_000_000:
        raise ValueError('Use a smaller video.')
    stream.codec_context.options = {'max_pixels': '16000000'}
    origin = (container.start_time or 0)/av.time_base
    length = duration(container)
    if not length:
        # Browser recordings may omit the duration. Read packet times without decoding.
        with open_media(raw, suffix) as probe:
            length = max((float((p.pts+(p.duration or 0))*p.time_base)-origin
                          for p in probe.demux(video=0) if p.pts is not None), default=0.)
    frames = [frame_at(container, stream, t, origin) for t in positions(length, seconds)]
    summary = f'Video track 1: {codec.width}x{codec.height}, {length:.2f}s.'
    text, sheet = preview(frames, seconds, summary)
    if seconds is None:
        if container.streams.audio:
            with open_media(raw, suffix) as audio:
                text += '\n' + sound(audio, model, origin)
        else:
            text += '\nNo audio track.'
    return text, sheet


def media(raw, suffix, model=None, seconds=None):
    if suffix == '.gif':
        return animation(raw, seconds)
    with open_media(raw, suffix) as container:
        if suffix in VIDEO and container.streams.video:
            return video(raw, suffix, container, model, seconds)
        if seconds is not None:
            raise ValueError('No video frames.')
        return sound(container, model), None
