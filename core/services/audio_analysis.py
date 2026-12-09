"""Extract audio features in memory with a bounded request wait."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass
from io import BytesIO
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

import requests

import importlib.util

def audio_available():
    return all(importlib.util.find_spec(m) for m in ("librosa", "av"))

SAMPLE_RATE = 22050
MAX_BYTES = 2 * 1024 * 1024
TIME_LIMIT = 5
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='vibe-audio')
_SLOTS = BoundedSemaphore(2)


class AnalysisError(Exception):
    pass


class AnalysisBusy(AnalysisError):
    pass


@dataclass(frozen=True)
class AudioFeatures:
    tempo: float | None
    tempo_confidence: float
    candidates: tuple
    energy: float
    loudness_db: float
    beat_strength: float


def download_preview(url, deadline):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        valid = (parsed.scheme == 'https' and parsed.port in (None, 443)
                 and not parsed.username and not parsed.password
                 and (host == 'itunes.apple.com' or host.endswith('.itunes.apple.com')))
    except ValueError:
        valid = False
    if not valid:
        raise AnalysisError('Invalid Apple preview address.')
    try:
        with requests.get(url, timeout=(2, 2), stream=True, allow_redirects=False) as response:
            if response.status_code != 200 or not response.headers.get('Content-Type', '').lower().startswith('audio/'):
                raise AnalysisError('Apple did not return a preview audio file.')
            if int(response.headers.get('Content-Length', 0)) > MAX_BYTES:
                raise AnalysisError('Preview exceeds the size limit.')
            content = bytearray()
            for chunk in response.iter_content(64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_BYTES or monotonic() >= deadline:
                    raise AnalysisError('Preview exceeded the download size or time limit.')
    except (requests.RequestException, ValueError) as exc:
        raise AnalysisError('Preview download failed.') from exc
    return bytes(content)


def decode_preview(content, rate=SAMPLE_RATE):
    import av
    import numpy as np

    samples = []
    remaining = 30 * rate
    with av.open(BytesIO(content), format='mov') as container:
        resampler = av.AudioResampler(format='flt', layout='mono', rate=rate)
        for frame in container.decode(audio=0):
            for part in resampler.resample(frame):
                data = part.to_ndarray().ravel()[:remaining]
                samples.append(data)
                remaining -= len(data)
            if remaining <= 0:
                break
    if not samples:
        raise AnalysisError('Preview has no audio.')
    return np.concatenate(samples)


def analyze_samples(samples):
    import librosa
    import numpy as np
    from scipy.signal import find_peaks

    rms = float(np.sqrt(np.mean(np.square(samples))))
    loudness = float(max(-80, 20 * np.log10(max(rms, 1e-4))))
    if loudness <= -75:
        return AudioFeatures(None, 0, (), 0, loudness, 0)

    hop = 256
    onset = librosa.onset.onset_strength(y=samples, sr=SAMPLE_RATE, hop_length=hop)
    tempo = float(librosa.feature.tempo(onset_envelope=onset, sr=SAMPLE_RATE, hop_length=hop)[0])
    beat_strength = float(np.clip(np.percentile(onset, 95) / 12, 0, 1))
    peaks, _ = find_peaks(onset, distance=round(.09 * SAMPLE_RATE / hop),
                          prominence=max(.1, float(np.percentile(onset, 95)) * .15))
    confidence = 0
    if 30 <= tempo <= 250 and len(peaks) >= 3:
        # Assess periodicity directly. Beat tracking's dynamic-programming gufuncs
        # can fail during Numba warm-up on Python 3.14.
        lag = round(60 * SAMPLE_RATE / (tempo * hop))
        correlation = librosa.autocorrelate(onset - np.mean(onset), max_size=lag + 3)
        if correlation[0] > 0 and len(correlation) > lag:
            periodicity = max(0, np.max(correlation[max(1, lag - 2):lag + 3]) / correlation[0])
            confidence = float(min(.9, periodicity * min(1, len(peaks) / 8) * (.7 + .25 * beat_strength)))
    if confidence < .2:
        tempo, confidence = None, 0
    options = (tempo / 2, tempo * 2) if tempo else ()
    brightness = float(np.mean(librosa.feature.spectral_centroid(y=samples, sr=SAMPLE_RATE)) / (SAMPLE_RATE / 2))
    onset_rate = len(peaks)
    onset_rate /= max(len(samples) / SAMPLE_RATE, 1)
    energy = .65 * np.clip((loudness + 60) / 60, 0, 1) + .20 * min(onset_rate / 5, 1) + .15 * brightness
    return AudioFeatures(tempo, confidence, options, float(energy), loudness, beat_strength)


def _submit(operation, *args):
    if not _SLOTS.acquire(blocking=False):
        raise AnalysisBusy('Preview analysis is busy.')
    try:
        task = _POOL.submit(operation, *args)
    except Exception:
        _SLOTS.release()
        raise
    task.add_done_callback(lambda _: _SLOTS.release())
    return task


def _analyze_preview(url, deadline):
    return analyze_samples(decode_preview(download_preview(url, deadline)))


def analyze_preview(url, limit=TIME_LIMIT):
    task = _submit(_analyze_preview, url, monotonic() + limit)
    try:
        return task.result(timeout=limit)
    except TimeoutError as exc:
        task.cancel()
        raise AnalysisError('Preview analysis timed out.') from exc
    except AnalysisError:
        raise
    except Exception as exc:
        raise AnalysisError('Preview could not be decoded or analyzed.') from exc


def warm_up():
    import numpy as np

    samples = np.zeros(5 * SAMPLE_RATE, dtype=np.float32)
    for offset in range(0, len(samples), SAMPLE_RATE // 2):
        samples[offset:offset + 256] = np.hanning(256)
    analyze_samples(samples)
