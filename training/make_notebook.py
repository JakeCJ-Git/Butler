"""Packs the program and the questions into one Colab notebook. Run: python make_notebook.py <data folder> <notebook>"""

from __future__ import annotations

import base64
import io
import json
import sys
import zipfile
from pathlib import Path

INSTALL = '''# 1. Google Drive keeps every step, so a cut-off session goes on where it stopped. Then Unsloth's own install steps.
from google.colab import drive
drive.mount("/content/drive")
import torch
assert torch.cuda.is_available(), "Runtime > Change runtime type > T4 GPU"
import os, numpy, PIL
_numpy, _pil = f"numpy=={numpy.__version__}", f"pillow=={PIL.__version__}"
!pip install --upgrade -qqq uv
!uv pip install -qqq "torch==2.8.0" "triton>=3.3.0" {_numpy} {_pil} torchvision "torchaudio==2.8.0" bitsandbytes xformers==0.0.32.post2 "unsloth_zoo[base] @ git+https://github.com/unslothai/unsloth-zoo" "unsloth[base] @ git+https://github.com/unslothai/unsloth"
!uv pip install -qqq --no-deps "torchcodec==0.7.0"
!uv pip install -qqq --upgrade --no-deps "tokenizers>=0.22.0,<=0.23.0" trl==0.22.2 unsloth unsloth_zoo
!uv pip install -qqq transformers==5.2.0
!unsloth install-kernels
!uv pip install -qqq --no-deps --upgrade "torchao>=0.16.0"
print("ready")'''
TRAIN = '''# 3. In a process of its own, so that the freshly installed versions are used.
!cd /content/butler && python run_colab.py'''
RUN = '''import os
os.environ["UNSLOTH_RETURN_LOGITS"] = "1"  # train_lora works out the loss itself
from unsloth import FastVisionModel
from pathlib import Path
import shutil
from train_lora import train

model, processor = FastVisionModel.from_pretrained("unsloth/Qwen3.5-4B", load_in_4bit=False, use_gradient_checkpointing="unsloth")
model = FastVisionModel.get_peft_model(model, finetune_vision_layers=False, finetune_language_layers=True, finetune_attention_modules=True,
                                       finetune_mlp_modules=True, r=16, lora_alpha=16, lora_dropout=0, bias="none", random_state=3407)
FastVisionModel.for_training(model)
out = Path("/content/drive/MyDrive/butler-lora")
out.mkdir(exist_ok=True)
train(model, getattr(processor, "tokenizer", processor), Path("."), out, hours=3.3)
shutil.make_archive(str(out / "butler-adapter"), "zip", out / "adapter")
print("DONE: butler-lora/butler-adapter.zip in Google Drive")
'''


def main(data: Path, target: Path) -> None:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_LZMA) as z:
        for name in ("train.jsonl", "dev.jsonl"):
            z.write(data / name, name)
        z.write(Path(__file__).with_name("train_lora.py"), "train_lora.py")
        z.writestr("run_colab.py", RUN)
    text = base64.b64encode(packed.getvalue()).decode()
    unpack = f'# 2. The questions (public data and invented homes only) and the program.\nimport base64, io, zipfile\nzipfile.ZipFile(io.BytesIO(base64.b64decode("{text}"))).extractall("/content/butler")\nprint(sum(1 for _ in open("/content/butler/train.jsonl")), "questions")'
    cell = lambda source: {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source.splitlines(keepends=True)}  # noqa: E731
    notebook = {"nbformat": 4, "nbformat_minor": 0, "metadata": {"accelerator": "GPU", "colab": {"gpuType": "T4", "provenance": []}, "kernelspec": {"name": "python3", "display_name": "Python 3"}}, "cells": [cell(INSTALL), cell(unpack), cell(TRAIN)]}
    target.write_text(json.dumps(notebook), encoding="utf-8")
    print(target, f"{target.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
