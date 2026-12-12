"""E1: Qwen2.5-Omni-3B (audio-native, open weights, local) behind the shared VoiceSystem interface.

Component: Evaluation and Research Layer. The heavy libraries are imported at module level on purpose: if torch or a
transformers build with Qwen2.5-Omni is missing, ``load_system('E1')`` reports
"E1: module not found (...)" / "import failed (...)" and the runner records E1 as NOT_RUN with
that reason (``systems.py``). All prompt/parsing logic lives in ``e1_core.py`` and is unit-tested
without these libraries.
"""
from __future__ import annotations

from typing import Any

import numpy as np
import torch
import transformers
from transformers import Qwen2_5OmniForConditionalGeneration, Qwen2_5OmniProcessor

from experiments.voice.end_to_end.e1_core import DEFAULT_MODEL_ID, E1Core


class E1System(E1Core):
    """Qwen2.5-Omni-3B, audio in, text out, talker disabled, greedy decoding. Loads in __init__,
    so model loading is never counted in a trial's latency (the runner also does a warm-up)."""

    def __init__(self, model_id: str = DEFAULT_MODEL_ID, *, device_map: str = 'auto',
                 max_new_tokens: int = 96) -> None:
        if device_map == 'auto' and torch.backends.mps.is_available():
            device_map = 'mps'
        dtype = torch.float32 if device_map == 'cpu' else torch.bfloat16
        try:  # transformers >= 4.56 / 5.x name the argument `dtype`; older releases `torch_dtype`
            model = Qwen2_5OmniForConditionalGeneration.from_pretrained(
                model_id, dtype=dtype, device_map=device_map)
        except TypeError:
            model = Qwen2_5OmniForConditionalGeneration.from_pretrained(
                model_id, torch_dtype=dtype, device_map=device_map)
        model.disable_talker()  # text output only; saves memory
        model.eval()
        processor = Qwen2_5OmniProcessor.from_pretrained(model_id)
        thinker = getattr(model, 'thinker', model)
        limit = int(max_new_tokens)

        def backend(pcm: bytes, prompt: str) -> str:
            audio = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
            conversation = [{'role': 'user', 'content': [
                {'type': 'audio', 'audio': audio},
                {'type': 'text', 'text': prompt},
            ]}]
            text = processor.apply_chat_template(conversation, add_generation_prompt=True, tokenize=False)
            inputs = processor(text=text, audio=[audio], images=None, videos=None, return_tensors='pt',
                               padding=True, use_audio_in_video=False)
            inputs = inputs.to(thinker.device).to(thinker.dtype)
            with torch.inference_mode():
                # Text only: call the thinker (the language part) directly. In transformers 5.x the
                # wrapper's generate() tries to use the disabled talker even with return_audio=False.
                out = thinker.generate(**inputs, do_sample=False, max_new_tokens=limit)
            new_tokens = out[:, inputs['input_ids'].shape[1]:]
            return processor.batch_decode(new_tokens, skip_special_tokens=True,
                                          clean_up_tokenization_spaces=False)[0]

        info: dict[str, Any] = {'device': str(model.device), 'dtype': str(dtype).replace('torch.', ''),
                                'transformers': transformers.__version__, 'torch': torch.__version__,
                                'weights': getattr(model.config, '_commit_hash', None) or 'unknown',
                                'generate': 'thinker.generate (text only)'}
        super().__init__(backend, model_id=model_id, max_new_tokens=limit, info=info)
