"""Optional CPU-only CLAP inference. Only the worker loads the model."""
from functools import lru_cache
from time import monotonic

from core.services.audio_analysis import SAMPLE_RATE, decode_preview, download_preview

MODEL_SOURCE = 'clap:larger_clap_music/rhythmiq:1'
MODEL_ID = 'laion/larger_clap_music'
REVISION = 'a0b4534a14f58e20944452dff00a22a06ce629d1'
MOODS = ('chill', 'upbeat', 'party', 'romantic', 'dark', 'aggressive', 'acoustic', 'instrumental')


@lru_cache(maxsize=1)
def _load_model():
    from transformers import ClapModel, ClapProcessor

    processor = ClapProcessor.from_pretrained(MODEL_ID, revision=REVISION)
    model = ClapModel.from_pretrained(MODEL_ID, revision=REVISION, use_safetensors=False).eval()
    return processor, model


def describe_preview(url):
    import librosa
    import torch

    processor, model = _load_model()
    samples = decode_preview(download_preview(url, monotonic() + 5))
    rate = processor.feature_extractor.sampling_rate
    samples = librosa.resample(samples, orig_sr=SAMPLE_RATE, target_sr=rate)
    offset = max(0, (len(samples) - rate * 10) // 2)
    start = samples[offset:offset + rate * 10]
    inputs = processor(
        audio=start, text=[f'{tag} music' for tag in MOODS], sampling_rate=rate,
        padding=True, return_tensors='pt',
    )
    with torch.inference_mode():
        result = model(**inputs)
    return result.audio_embeds[0].tolist(), dict(zip(MOODS, result.logits_per_audio[0].sigmoid().tolist()))
