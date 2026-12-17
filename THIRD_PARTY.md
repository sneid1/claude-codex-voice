# Third-party software and models

This program's own code is under the MIT license (see `LICENSE`). It doesn't include any of the software or models below: the installer downloads them from their publishers, and each keeps its own license.

## Models

| Model | Used for | License | Source |
| --- | --- | --- | --- |
| Whisper large-v3-turbo, by OpenAI | Speech recognition | MIT | [openai/whisper](https://github.com/openai/whisper), CTranslate2 conversion [mobiuslabsgmbh/faster-whisper-large-v3-turbo](https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo) |
| Whisper large-v3-turbo ONNX export, on non-NVIDIA PCs | Speech recognition through DirectML | MIT | [onnx-community/whisper-large-v3-turbo](https://huggingface.co/onnx-community/whisper-large-v3-turbo) |
| Kokoro-82M v1.0, by hexgrad | The voice | Apache-2.0 | [hexgrad/Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M), ONNX files from [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx/releases) |
| Silero VAD, by Silero Team | Telling speech from silence (bundled in faster-whisper) | MIT | [snakers4/silero-vad](https://github.com/snakers4/silero-vad) |

The voice samples in the README were made with Kokoro-82M.

## Libraries

| Library | License |
| --- | --- |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [CTranslate2](https://github.com/OpenNMT/CTranslate2) | MIT |
| [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) | MIT |
| [ONNX Runtime](https://github.com/microsoft/onnxruntime) (CUDA build on NVIDIA PCs, DirectML build elsewhere) | MIT |
| [phonemizer](https://github.com/bootphon/phonemizer) and [eSpeak NG](https://github.com/espeak-ng/espeak-ng) (through espeakng-loader), which turn text into sounds for the voice | GPL-3.0 |
| [Qt for Python (PySide6)](https://www.qt.io/qt-for-python) | LGPL-3.0 |
| [NumPy](https://numpy.org) | BSD-3-Clause |
| [python-sounddevice](https://github.com/spatialaudio/python-sounddevice) | MIT |
| [uiautomation](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows) | Apache-2.0 |
| [comtypes](https://github.com/enthought/comtypes) | MIT |
| [Hugging Face Hub](https://github.com/huggingface/huggingface_hub), [tokenizers](https://github.com/huggingface/tokenizers) | Apache-2.0 |
| [PyAV](https://github.com/PyAV-Org/PyAV) | BSD-3-Clause |
| NVIDIA CUDA libraries (cuBLAS, cuDNN, NVRTC), on NVIDIA PCs only | [NVIDIA software license](https://docs.nvidia.com/cuda/eula/index.html) |
