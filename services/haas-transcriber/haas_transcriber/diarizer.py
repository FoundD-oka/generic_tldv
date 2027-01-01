"""NVIDIA Nemotron-3-Diarization (Sortformer, up to 8 speakers) behind a plain callable."""
from __future__ import annotations

import threading
from typing import Optional

import numpy as np

from .pipeline import SAMPLE_RATE, Turn

DEFAULT_MODEL = "nvidia/Nemotron-3-Diarization"


class NemotronDiarizer:
    """Loads the model on first use and keeps it; calls are serialised."""

    def __init__(self, model_name: str = DEFAULT_MODEL, device: str = "cpu"):
        self.model_name, self.device = model_name, device
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            from nemo.collections.asr.models import SortformerEncLabelModel

            model = SortformerEncLabelModel.from_pretrained(self.model_name, map_location=self.device)
            model.streaming_mode = True  # long recordings in chunks, with a speaker cache
            self._model = model.eval()
        return self._model

    def warm_up(self) -> None:
        with self._lock:
            self._load()

    def __call__(self, audio: np.ndarray, rate: int = SAMPLE_RATE) -> list[Turn]:
        import torch

        with self._lock:
            model = self._load()
            with torch.no_grad():
                (segments,) = model.diarize(audio=[audio], sample_rate=rate, batch_size=1, verbose=False)
        return parse_segments(segments)


def parse_segments(segments: list[str]) -> list[Turn]:
    """NeMo's ``"start end speaker_N"`` strings -> Turns."""
    turns = []
    for item in segments:
        start, end, speaker = str(item).split()
        turns.append(Turn(float(start), float(end), int(speaker.rsplit("_", 1)[1])))
    return turns


_shared: Optional[NemotronDiarizer] = None


def shared(model_name: str = DEFAULT_MODEL, device: str = "cpu") -> NemotronDiarizer:
    global _shared
    if _shared is None:
        _shared = NemotronDiarizer(model_name, device)
    return _shared
