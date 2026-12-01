"""Optional CPU-only CLAP inference. Only the worker loads the model.

Model choice: ``laion/larger_clap_music`` was used first, but its published weights
have a collapsed text encoder (every prompt gives the same vector, and the stored
logit scale is about 1 instead of about 30). Its mood scores were all about 0.5 and
its embeddings rated unrelated songs as near copies. The music-and-speech variant
has the same architecture and size, is also trained on music, and behaves normally.
See wiki page ``projects/mood-worker-test-2026-11-30``.
"""
from functools import lru_cache
from time import monotonic

from core.services.audio_analysis import decode_preview, download_preview

# A new source string makes the worker re-queue every song and ignore old results.
MODEL_SOURCE = 'clap:larger_clap_music_and_speech/rhythmiq:2'
MODEL_ID = 'laion/larger_clap_music_and_speech'
REVISION = '195c3a3e68faebb3e2088b9a79e79b43ddbda76b'
MOODS = ('chill', 'upbeat', 'party', 'romantic', 'dark', 'aggressive', 'acoustic', 'instrumental')

# Each mood is a yes/no choice between two descriptions. A single prompt per mood
# can't be read as a probability: CLAP scores are only meaningful compared to others.
MOOD_PROMPTS = {
    'chill': ('calm, relaxed, chill music', 'intense, energetic music'),
    'upbeat': ('upbeat, happy, energetic music', 'slow, sad, mellow music'),
    'party': ('party music to dance to at a club', 'music that is not for dancing'),
    'romantic': ('a tender romantic love song', 'a song that is not romantic'),
    'dark': ('dark, moody, sinister music', 'bright, cheerful music'),
    'aggressive': ('aggressive heavy music with distorted guitars or hard drums', 'music that is not aggressive'),
    'acoustic': ('acoustic music with acoustic guitar or piano', 'electronic music with synthesizers'),
    'instrumental': ('instrumental music with no vocals', 'a song with singing vocals'),
}
# Halves the model's own logit scale so values spread across 0-1 instead of
# sitting at 0 or 1, which suits weighted averaging in the venue score.
TEMPERATURE = .5
CLIP_SECONDS = 10


@lru_cache(maxsize=1)
def _load_model():
    from transformers import ClapModel, ClapProcessor

    processor = ClapProcessor.from_pretrained(MODEL_ID, revision=REVISION)
    model = ClapModel.from_pretrained(MODEL_ID, revision=REVISION, use_safetensors=False).eval()
    return processor, model


def _features(output):
    # transformers 5 returns a model output object; 4.x returned the tensor.
    return getattr(output, 'pooler_output', output)


@lru_cache(maxsize=1)
def _prompt_embeddings():
    import torch

    processor, model = _load_model()
    texts = [text for tag in MOODS for text in MOOD_PROMPTS[tag]]
    inputs = processor.tokenizer(texts, padding=True, return_tensors='pt')
    with torch.inference_mode():
        return torch.nn.functional.normalize(_features(model.get_text_features(**inputs)), dim=-1)


def mood_scores(audio, prompts, scale):
    """Turn one normalized audio vector and the paired prompt vectors into 0-1 moods."""
    import torch

    logits = (prompts @ audio).view(len(MOODS), 2) * scale * TEMPERATURE
    return dict(zip(MOODS, torch.softmax(logits, dim=1)[:, 0].tolist()))


def describe_preview(url):
    import torch

    processor, model = _load_model()
    rate = processor.feature_extractor.sampling_rate
    # Decode straight to the model's rate (48 kHz) so no treble is lost on the way.
    samples = decode_preview(download_preview(url, monotonic() + 5), rate=rate)
    offset = max(0, (len(samples) - rate * CLIP_SECONDS) // 2)
    clip = samples[offset:offset + rate * CLIP_SECONDS]
    inputs = processor.feature_extractor(clip, sampling_rate=rate, return_tensors='pt')
    with torch.inference_mode():
        audio = torch.nn.functional.normalize(_features(model.get_audio_features(**inputs)), dim=-1)[0]
        moods = mood_scores(audio, _prompt_embeddings(), model.logit_scale_a.exp().item())
    return audio.tolist(), moods
