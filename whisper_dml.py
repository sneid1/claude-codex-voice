"""Whisper large-v3-turbo on any DirectX 12 GPU through onnxruntime's DirectML provider.

Public interface:
    download(models_dir) -> folder        fetch the ONNX files from Hugging Face
    DmlWhisper(model_dir)                 .transcribe(...) mirrors faster-whisper's call
"""
import os
from types import SimpleNamespace

import numpy as np
import onnxruntime as ort
from faster_whisper.feature_extractor import FeatureExtractor
from faster_whisper.tokenizer import Tokenizer
from tokenizers import Tokenizer as HfTokenizer

REPO = "onnx-community/whisper-large-v3-turbo"
SUBFOLDER = "whisper-large-v3-turbo-onnx"
FILES = [
    "onnx/encoder_model_fp16.onnx",
    "onnx/decoder_model_fp16.onnx",
    "onnx/decoder_with_past_model_fp16.onnx",
    "tokenizer.json",
    "config.json",
]
PROVIDERS = ["DmlExecutionProvider", "CPUExecutionProvider"]
MAX_TOKENS = 224
N_FRAMES = 3000


def download(models_dir):
    from huggingface_hub import hf_hub_download
    folder = os.path.join(models_dir, SUBFOLDER)
    for f in FILES:
        hf_hub_download(REPO, f, local_dir=folder)
    return folder


def _session(path):
    opts = ort.SessionOptions()
    opts.enable_mem_pattern = False
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    s = ort.InferenceSession(path, sess_options=opts, providers=PROVIDERS)
    return s


class DmlWhisper:
    def __init__(self, model_dir):
        import json
        with open(os.path.join(model_dir, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.encoder = _session(os.path.join(model_dir, "onnx", "encoder_model_fp16.onnx"))
        self.decoder = _session(os.path.join(model_dir, "onnx", "decoder_model_fp16.onnx"))
        self.decoder_past = _session(os.path.join(model_dir, "onnx", "decoder_with_past_model_fp16.onnx"))
        self.encoder_provider = self.encoder.get_providers()[0]
        self.decoder_provider = self.decoder.get_providers()[0]
        self.decoder_past_provider = self.decoder_past.get_providers()[0]
        print(f"DmlWhisper providers: encoder={self.encoder.get_providers()} "
              f"decoder={self.decoder.get_providers()} decoder_with_past={self.decoder_past.get_providers()}",
              flush=True)
        self.features = FeatureExtractor(feature_size=cfg["num_mel_bins"])
        hf = HfTokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self.tokenizer = Tokenizer(hf, multilingual=True, task="transcribe", language="en")
        self.dec_outputs = [o.name for o in self.decoder.get_outputs()]
        self.past_outputs = [o.name for o in self.decoder_past.get_outputs()]
        tk = self.tokenizer
        self._suppress = np.array(sorted(set(tk.non_speech_tokens) | set(range(tk.eot + 1, cfg["vocab_size"]))),
                                  dtype=np.int64)

    def _encode(self, audio):
        mel = self.features(np.asarray(audio, dtype=np.float32))  # (n_mels, frames)
        if mel.shape[-1] < N_FRAMES:
            mel = np.pad(mel, ((0, 0), (0, N_FRAMES - mel.shape[-1])))
        mel = mel[:, :N_FRAMES][None].astype(np.float32)
        return self.encoder.run(None, {"input_features": mel})[0]

    def _step(self, ids, enc, past):
        """First step (past is None) runs the full prompt; later steps run one token with the cache."""
        if past is None:
            outs = self.decoder.run(None, {"input_ids": ids, "encoder_hidden_states": enc})
            return dict(zip(self.dec_outputs, outs))
        feeds = {"input_ids": ids, **past}
        return dict(zip(self.past_outputs, self.decoder_past.run(None, feeds)))

    def transcribe(self, audio, language="en", beam_size=5, vad_filter=False,
                   condition_on_previous_text=False, initial_prompt=None,
                   without_timestamps=True):
        tk = self.tokenizer
        enc = self._encode(audio)
        prompt = []
        if initial_prompt:
            prompt = [tk.sot_prev] + tk.encode(" " + initial_prompt.strip())[-(MAX_TOKENS // 2 - 1):]
        ids = prompt + list(tk.sot_sequence) + [tk.no_timestamps]
        eot = tk.eot
        nospeech = tk.no_speech
        past = None
        out, no_speech_prob = [], 0.0
        inp = np.array([ids], dtype=np.int64)
        for step in range(MAX_TOKENS):
            o = self._step(inp, enc, past)
            logits = o["logits"][0, -1].astype(np.float32)
            if step == 0:
                # like faster-whisper: softmax of the logits at the <|startoftranscript|> position
                sot_logits = o["logits"][0, len(prompt)].astype(np.float32)
                e = np.exp(sot_logits - sot_logits.max())
                no_speech_prob = float(e[nospeech] / e.sum())
            # suppression as faster-whisper does: no blank/eot first, no special or non-speech tokens
            if step == 0:
                logits[[220, eot]] = -np.inf
            logits[self._suppress] = -np.inf
            tok = int(np.argmax(logits))
            if tok == eot:
                break
            out.append(tok)
            if past is None:
                past = {"past_key_values." + n[len("present."):]: v for n, v in o.items()
                        if n.startswith("present.")}
            else:  # with_past returns only the self-attention cache; cross-attention cache is unchanged
                for n, v in o.items():
                    if n.startswith("present."):
                        past["past_key_values." + n[len("present."):]] = v
            inp = np.array([[tok]], dtype=np.int64)
        text = tk.decode(out).strip()
        seg = SimpleNamespace(text=text, no_speech_prob=no_speech_prob, start=0.0, end=0.0, tokens=out)
        info = SimpleNamespace(language=language, language_probability=1.0,
                               encoder_provider=self.encoder_provider,
                               decoder_provider=self.decoder_provider,
                               decoder_past_provider=self.decoder_past_provider)
        return [seg], info
