"""LoRA training of the butler's model. The same program runs the small trial at home and the real run on Google Colab.

Settings follow Unsloth's own Qwen3.5-4B notebook (https://unsloth.ai/docs/models/qwen3.5/fine-tune): 16-bit LoRA, r 16,
learning rate 2e-4, batches of 2 x 4. Only the answers are learned, not the questions.
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

import torch
from transformers import Trainer, TrainerCallback, TrainingArguments


def encode(rows: list[dict[str, Any]], tokenizer: Any) -> list[dict[str, list[int]]]:
    out = []
    for row in rows:
        ask = {"tools": row.get("tools"), "tokenize": False, "enable_thinking": False}
        full = tokenizer.apply_chat_template(row["messages"], **ask)
        question = tokenizer.apply_chat_template(row["messages"][:-1], add_generation_prompt=True, **ask)
        assert full.startswith(question)
        # In two parts, because the live model also starts right after the question.
        q = tokenizer(question, add_special_tokens=False)["input_ids"]
        a = tokenizer(full[len(question):].rstrip("\n"), add_special_tokens=False)["input_ids"]
        out.append({"input_ids": q + a, "labels": [-100] * len(q) + a})
    return out


def batches(rows: list[dict[str, list[int]]], pad: int, size: int, seed: int) -> list[dict[str, Any]]:
    """Questions of about the same length together: less empty filling, so less graphics card time."""
    r = random.Random(seed)
    order = sorted(range(len(rows)), key=lambda i: len(rows[i]["input_ids"]) + r.random() * 60)
    groups = [order[i:i + size] for i in range(0, len(order), size)]
    r.shuffle(groups)
    made = []
    for group in groups:
        longest = max(len(rows[i]["input_ids"]) for i in group)
        fill = lambda key, value: torch.tensor([rows[i][key] + [value] * (longest - len(rows[i][key])) for i in group])  # noqa: E731
        ids = fill("input_ids", pad)
        mask = torch.tensor([[1] * len(rows[i]["input_ids"]) + [0] * (longest - len(rows[i]["input_ids"])) for i in group])
        made.append({"input_ids": ids, "attention_mask": mask, "labels": fill("labels", -100)})
    return made


class AnswerTrainer(Trainer):
    """Works out the 248,000 word scores only where the answer stands: for a whole question they fill the card."""

    def compute_loss(self, model: Any, inputs: dict[str, Any], return_outputs: bool = False, num_items_in_batch: Any = None) -> Any:
        labels = inputs["labels"]
        first = int((labels != -100).any(0).nonzero()[0])
        out = model(input_ids=inputs["input_ids"], attention_mask=inputs["attention_mask"], logits_to_keep=labels.shape[1] - first + 1)
        scores, wanted = out.logits[:, :-1], labels[:, first:]
        assert scores.shape[1] == wanted.shape[1]
        total = torch.nn.functional.cross_entropy(scores.reshape(-1, scores.shape[-1]).float(), wanted.reshape(-1), ignore_index=-100, reduction="sum")
        loss = total / (num_items_in_batch if num_items_in_batch is not None else (wanted != -100).sum())
        return (loss, out) if return_outputs else loss


class Watch(TrainerCallback):
    """Says early how long it will take, and stops in time to save when the free session would run out."""

    def __init__(self, hours: float) -> None:
        self.limit, self.start = hours * 3600, 0.0

    def on_train_begin(self, args: Any, state: Any, control: Any, **_: Any) -> None:
        self.start = time.time()

    def on_step_end(self, args: Any, state: Any, control: Any, **_: Any) -> None:
        spent = time.time() - self.start
        if state.global_step in (5, 20) or state.global_step % 100 == 0:
            used = f", card memory {torch.cuda.max_memory_reserved() / 2**30:.1f} GB" if torch.cuda.is_available() else ""
            print(f"step {state.global_step}/{state.max_steps}, {spent / state.global_step:.1f} s each, about {spent / state.global_step * (state.max_steps - state.global_step) / 60:.0f} minutes left{used}", flush=True)
        if spent > self.limit:
            print("time is up: saving what was learned so far", flush=True)
            control.should_training_stop = control.should_save = True


def train(model: Any, tokenizer: Any, data: Path, out: Path, *, rows: int = 0, epochs: float = 1, batch: int = 2, hours: float = 3.3, rate: float = 2e-4, save_steps: int = 100) -> dict[str, float]:
    read = lambda name: [json.loads(line) for line in open(data / f"{name}.jsonl", encoding="utf-8")]  # noqa: E731
    pad = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id
    learn = batches(encode(read("train")[:rows or None], tokenizer), pad, batch, 1)
    check = batches(encode(read("dev")[:rows or None], tokenizer), pad, batch, 2)
    half = torch.cuda.is_available()
    bf16 = half and torch.cuda.is_bf16_supported(including_emulation=False)
    trainer = AnswerTrainer(
        model=model,
        args=TrainingArguments(
            output_dir=str(out / "steps"), per_device_train_batch_size=1, per_device_eval_batch_size=1, gradient_accumulation_steps=4,
            num_train_epochs=epochs, learning_rate=rate, warmup_steps=10, lr_scheduler_type="linear", weight_decay=0.001, optim="adamw_torch",
            logging_steps=10, save_steps=save_steps, save_total_limit=2, eval_strategy="no", prediction_loss_only=True, report_to="none", seed=3407,
            bf16=bf16, fp16=half and not bf16, remove_unused_columns=False, use_cpu=not half,
        ),
        train_dataset=learn, eval_dataset=check, data_collator=lambda items: items[0], callbacks=[Watch(hours)],
    )
    for weight in model.parameters():  # half-precision training needs the learned part itself in full precision
        if weight.requires_grad:
            weight.data = weight.data.float()
    # The longest questions first: if they do not fit the card, that shows in the first minute.
    longest = max(learn, key=lambda b: b["input_ids"].numel())
    model.train()
    with trainer.compute_loss_context_manager():
        loss = trainer.compute_loss(model, {k: v.to(model.device) for k, v in longest.items()})
    loss.backward()
    model.zero_grad()
    print(f"longest questions fit: {tuple(longest['input_ids'].shape)}", f"{torch.cuda.max_memory_reserved() / 2**30:.1f} GB" if half else "", flush=True)
    before = trainer.evaluate()["eval_loss"]
    # A session that was cut off goes on from its last saved step.
    trainer.train(resume_from_checkpoint=any((out / "steps").glob("checkpoint-*")))
    after = trainer.evaluate()["eval_loss"]
    model.save_pretrained(str(out / "adapter"))
    tokenizer.save_pretrained(str(out / "adapter"))
    print(f"loss on unseen questions: {before:.3f} -> {after:.3f}", flush=True)
    return {"before": before, "after": after}
