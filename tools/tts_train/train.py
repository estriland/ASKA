# Qwen3-TTS generation and training layout, adapted for single-utterance PEFT.
# Copyright 2026 The Qwen team, Alibaba Group and the HuggingFace Inc. team.
# Upstream portions licensed under Apache-2.0. See ../../app/licenses/Qwen-Apache-2.0.txt
# ASKA changes: explicit delivery prefix, aligned residual loss and compact checkpoints.
"""Single-speaker Qwen3-TTS 12 Hz 1.7B LoRA with per-utterance instructions.

Targets the public qwen-tts 0.1.1 API and its non-streaming text prefill layout.
See README.md for the model, upstream references and data requirements.
"""
import argparse
import hashlib
import json
import math
import random
from importlib.metadata import version
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from torch.nn import functional as F
from safetensors.torch import load_file, save_file

BASE = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
REVISION = "fd4b254389122332181a7c3db7f27e918eec64e3"
SPEAKER = "myvoice"
SPEAKER_ID = 3000


def check_text(value, allow_empty=False):
    if not isinstance(value, str) or "<|" in value or (not allow_empty and not value.strip()):
        raise ValueError("台词或演绎指令为空、类型错误或含控制标记")


def rows(root, name):
    file = root / (name + ".jsonl")
    data = [json.loads(s) for s in file.read_text("utf-8-sig").splitlines() if s.strip()]
    for row in data:
        check_text(row["text"])
        check_text(row["instruct"], allow_empty=True)
        if row["language"] not in ("Japanese", "Chinese"):
            raise ValueError("只支持 Japanese 或 Chinese")
        wav = (root / row["audio"]).resolve()
        if not wav.is_relative_to(root) or not wav.is_file():
            raise ValueError("音频必须位于数据目录内")
        with wav.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != row["sha256"]:
                raise ValueError(f"导出后音频被修改：{row['id']}")
        info = sf.info(wav)
        if info.samplerate != 24000 or info.channels != 1 or not 0.5 <= info.duration <= 20:
            raise ValueError(f"请重新导出 24 kHz 单声道短句：{row['id']}")
    return data


def dataset(root):
    train, valid = rows(root, "train"), rows(root, "valid")
    if not train:
        raise ValueError("训练集为空")
    all_rows = train + valid
    for field in ("id", "sha256"):
        if len({r[field] for r in all_rows}) != len(all_rows):
            raise ValueError(f"数据重复：{field}")
    refs = {r["ref_audio"] for r in all_rows}
    if len(refs) != 1 or not refs.issubset({r["audio"] for r in train}):
        raise ValueError("请指定同一条训练集录音作为参考")
    return train, valid, root / refs.pop()


def load_base(local):
    if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
        raise RuntimeError("此训练和试听入口需要支持 BF16 的 NVIDIA CUDA 环境")
    if version("qwen-tts") != "0.1.1":
        raise RuntimeError("请使用工具目录指定的 qwen-tts==0.1.1")
    if not local:
        from huggingface_hub import snapshot_download
        local = Path(snapshot_download(BASE, revision=REVISION, allow_patterns=[
            "*.json", "*.txt", "*.safetensors", "speech_tokenizer/*",
        ]))
    config = json.loads((local / "config.json").read_bytes())
    if (config.get("tts_model_type"), config.get("tts_model_size"),
            config["talker_config"].get("num_code_groups")) != ("base", "1b7", 16):
        raise ValueError(f"请使用 {BASE}，并保留其 speech_tokenizer 子目录")
    from qwen_tts import Qwen3TTSModel
    q = Qwen3TTSModel.from_pretrained(str(local.resolve()), device_map="cuda:0",
                                     dtype=torch.bfloat16, attn_implementation="sdpa",
                                     local_files_only=True)
    q.model.eval()
    return q, config


def encode_audio(q, row, root):
    wav, rate = sf.read(root / row["audio"], dtype="float32")
    with torch.inference_mode():
        item = q.model.speech_tokenizer.encode(wav, sr=rate).audio_codes[0]
    if item.ndim != 2 or item.shape[1] != 16 or not len(item):
        raise ValueError(f"预期非空 16 路 12 Hz 声码：{row['id']}")
    return item.detach().cpu().clone().long()


def prefill(q, row, speaker):
    """Follow the 1.7B custom-voice generation prefix, including the explicit language."""
    t, c = q.model.talker, q.model.config
    h = c.talker_config
    dev = t.get_input_embeddings().weight.device

    def ids(seq):
        return torch.tensor(seq, dtype=torch.long, device=dev)

    def tokenize(value):
        return q.processor(text=value, return_tensors="pt")["input_ids"].reshape(-1).to(dev)

    def text(tokens):
        return t.text_projection(t.get_text_embeddings()(tokens))

    codec = t.get_input_embeddings()
    pad, bos, eos = text(ids([c.tts_pad_token_id, c.tts_bos_token_id, c.tts_eos_token_id]))
    utterance = tokenize(q._build_assistant_text(row["text"]))
    prefix = []
    if row["instruct"]:
        prefix.append(text(tokenize(q._build_instruct_text(row["instruct"]))))
    prefix.append(text(utterance[:3]))
    lang = h.codec_language_id[row["language"].lower()]
    header = [h.codec_think_id, h.codec_think_bos_id, lang, h.codec_think_eos_id]
    prefix.append(codec(ids(header)) + pad)
    prefix.append(speaker.reshape(1, -1).to(pad) + pad)
    codec_pad, codec_bos = codec(ids([h.codec_pad_id, h.codec_bos_id]))
    prefix.append((bos + codec_pad)[None])
    prefix.append(text(utterance[3:-5]) + codec_pad)
    prefix.append((eos + codec_pad)[None])
    prefix.append((pad + codec_bos)[None])
    return torch.cat(prefix, dim=0), pad


def aligned_loss(q, row, speaker):
    """One teacher-forced utterance, no padding between examples."""
    t = q.model.talker
    prefix, pad = prefill(q, row, speaker)
    codes = row["codes"].to(prefix.device)
    frames = t.get_input_embeddings()(codes[:, 0])
    for col, layer in enumerate(t.code_predictor.get_input_embeddings(), start=1):
        frames = frames + layer(codes[:, col])
    sequence = torch.cat((prefix, frames + pad), dim=0).unsqueeze(0)
    out = t(inputs_embeds=sequence, attention_mask=sequence.new_ones(sequence.shape[:2], dtype=torch.long),
            output_hidden_states=True, use_cache=False, labels=None)
    # BOS predicts frame 0. The final real frame predicts EOS. No label on text/instruct.
    start = len(prefix) - 1
    main = out.logits[0, start:].float()
    truth = torch.cat((codes[:, 0], codes.new_tensor([t.config.codec_eos_token_id])))
    hidden = out.hidden_states[0][-1][0, start:-1]
    logits, _ = t.forward_sub_talker_finetune(codes, hidden)
    if logits.shape[:2] != codes[:, 1:].shape:
        raise RuntimeError("残差码形状异常，请核对依赖版本")
    # Each sub-head already predicts its matching codebook. Do not shift it again.
    residual = F.cross_entropy(logits.float().flatten(0, 1), codes[:, 1:].reshape(-1))
    return F.cross_entropy(main, truth) + residual


def save_adapter(model, config, speaker, dest, record):
    if dest.exists():
        raise FileExistsError(dest)
    dest.mkdir()
    model.peft_config["default"].base_model_name_or_path = BASE
    model.save_pretrained(str(dest), safe_serialization=True, save_embedding_layers=False)
    config["tts_model_type"] = "custom_voice"
    config["talker_config"]["spk_id"] = {SPEAKER: SPEAKER_ID}
    config["talker_config"]["spk_is_dialect"] = {SPEAKER: False}
    config.pop("_name_or_path", None)
    (dest / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    save_file({"target_speaker_embedding": speaker.detach().cpu().contiguous()},
              str(dest / "speaker_embedding.safetensors"))
    (dest / "run.json").write_text(json.dumps(record, indent=2), encoding="utf-8")


def fit(args):
    from peft import LoraConfig, get_peft_model
    root = args.data.resolve()
    if args.out.exists() or args.out.resolve().is_relative_to(root):
        raise ValueError("请为本次训练选择数据目录以外的新目录")
    train, valid, ref = dataset(root)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)
    q, config = load_base(args.base)
    audio, rate = sf.read(ref, dtype="float32")
    speaker = q.model.extract_speaker_embedding(audio=audio, sr=rate).detach().clone()
    if not torch.isfinite(speaker).all():
        raise ValueError("参考录音无法生成有效的说话人向量")
    for i, row in enumerate(train + valid, 1):
        row["codes"] = encode_audio(q, row, root)
        if i % 25 == 0:
            print(f"已编码 {i} 段", flush=True)
    print(f"已编码 {len(train)} 条训练、{len(valid)} 条验证音频", flush=True)
    lora = LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, bias="none",
                      target_modules=r"talker\.(?:model|code_predictor\.model)\.layers\.\d+\."
                                     r"(?:self_attn\.[qkvo]_proj|mlp\.(?:gate|up|down)_proj)")
    adapter = get_peft_model(q.model, lora)
    q.model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    variables = [p for p in adapter.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(variables, lr=args.lr, weight_decay=0.01)
    args.out.mkdir(parents=True)
    steps, history = 0, []
    for epoch in range(1, args.epochs+1):
        adapter.train()
        rng.shuffle(train)
        total, seen = 0.0, 0
        for offset in range(0, len(train), args.accumulate):
            group = train[offset:offset+args.accumulate]
            optimizer.zero_grad(set_to_none=True)
            for row in group:
                loss = aligned_loss(q, row, speaker)
                if not torch.isfinite(loss):
                    raise RuntimeError(f"损失非有限值，请检查 {row['id']}")
                (loss / len(group)).backward()
                total += loss.item()
                seen += 1
            grad = torch.nn.utils.clip_grad_norm_(variables, 1., error_if_nonfinite=True)
            if steps == 0 and grad.item() == 0:
                raise RuntimeError("梯度为零，请检查 LoRA 路径")
            optimizer.step()
            steps += 1
            if steps % 10 == 0:
                print(f"step={steps} mean_loss={total/seen:.4f}", flush=True)
            if args.max_steps and steps >= args.max_steps:
                break
        adapter.eval()
        with torch.no_grad():
            score = [aligned_loss(q, r, speaker).item() for r in valid]
        if not all(map(math.isfinite, score)):
            raise RuntimeError("验证损失异常")
        metrics = dict(epoch=epoch, steps=steps, train=total/seen,
                       valid=sum(score)/len(score) if score else None, examples=seen)
        history.append(metrics)
        record = dict(base=BASE, revision=REVISION if not args.base else "local",
                      speaker=SPEAKER, seed=args.seed, lr=args.lr, accumulate=args.accumulate,
                      train_sha256=hashlib.sha256((root/"train.jsonl").read_bytes()).hexdigest(),
                      trainable=sum(p.numel() for p in variables), history=history,
                      versions={k:version(k) for k in ("qwen-tts", "torch", "peft", "transformers")})
        save_adapter(adapter, config, speaker, args.out/f"epoch-{epoch}", record)
        print(metrics, flush=True)
        if args.max_steps and steps >= args.max_steps:
            break


def load_voice(q, folder):
    from peft import PeftModel
    vector = load_file(str(folder / "speaker_embedding.safetensors"))["target_speaker_embedding"]
    core = PeftModel.from_pretrained(q.model, str(folder), local_files_only=True).merge_and_unload()
    weight = core.talker.get_input_embeddings().weight
    if vector.shape != weight[SPEAKER_ID].shape or not torch.isfinite(vector).all():
        raise ValueError("说话人向量不匹配")
    with torch.no_grad():
        weight[SPEAKER_ID].copy_(vector.to(weight))
    core.config.talker_config.spk_id = {SPEAKER: SPEAKER_ID}
    core.config.talker_config.spk_is_dialect = {SPEAKER: False}
    core.tts_model_type = core.config.tts_model_type = "custom_voice"
    core.supported_speakers = core.config.talker_config.spk_id.keys()
    q.model = core.eval()


def speak(args):
    check_text(args.text)
    check_text(args.instruct, allow_empty=True)
    if args.out.suffix.lower() != ".wav" or args.out.exists():
        raise ValueError("请用一个新的 .wav 文件名")
    q, _ = load_base(args.base)
    load_voice(q, args.adapter)
    torch.manual_seed(args.seed)
    waves, rate = q.generate_custom_voice(text=args.text, language=args.language,
        speaker=SPEAKER, instruct=args.instruct, non_streaming_mode=True)
    wave = np.asarray(waves[0], dtype=np.float32).reshape(-1)
    if not wave.size or not np.isfinite(wave).all() or not np.any(wave):
        raise RuntimeError("生成音频无效")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("xb") as f:
        sf.write(f, wave, rate, format="WAV", subtype="PCM_16")
    print(f"已输出 {args.out}（{len(wave)/rate:.2f} 秒）")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fit")
    p.add_argument("data", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--epochs", type=int, default=3)
    p.add_argument("--accumulate", type=int, default=4)
    p.add_argument("--lr", type=float, default=2e-6)
    p.add_argument("--max-steps", type=int, default=0, help="0 表示按轮数训练")
    s = sub.add_parser("speak")
    s.add_argument("adapter", type=Path)
    s.add_argument("out", type=Path)
    s.add_argument("--language", choices=("Chinese", "Japanese"), required=True)
    s.add_argument("--text", required=True)
    s.add_argument("--instruct", default="")
    for parser in (p, s):
        parser.add_argument("--base", type=Path, help="本地 Qwen3-TTS-12Hz-1.7B-Base 完整目录")
        parser.add_argument("--seed", type=int, default=42)
    args = cli.parse_args()
    if args.cmd == "fit" and (min(args.epochs, args.accumulate) < 1 or args.max_steps < 0
                              or not math.isfinite(args.lr) or args.lr <= 0):
        cli.error("请检查训练轮数、步数、学习率和梯度累积")
    (fit if args.cmd == "fit" else speak)(args)


if __name__ == "__main__":
    main()
