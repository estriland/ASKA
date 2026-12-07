"""Local single-speaker data preparation. Inputs and review records stay untouched."""
import argparse
import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from statistics import median

import numpy as np
import pyloudnorm as pyln
import soundfile as sf
import soxr

SR = 24000
ASR_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
ASR_REV = "2365baeacb507f821a0c8120fcee3d484dba7a07"
ASR_FILES = {
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
}
LANG = {"zh": "Chinese", "ja": "Japanese"}
EMOTIONS = {
    "neutral": ("自然平静地说", "落ち着いた自然な口調で"),
    "happy": ("带着愉快的语气", "明るく嬉しそうに"),
    "sad": ("带着难过的语气", "悲しそうな調子で"),
    "angry": ("带着怒气", "怒りを込めて"),
    "fearful": ("语气有些害怕", "おびえた調子で"),
    "surprised": ("带着惊讶的语气", "驚いた調子で"),
    "disgusted": ("带着嫌恶的语气", "嫌悪感をにじませて"),
}
ALIASES = {
    "anger": "angry", "fear": "fearful", "surprise": "surprised", "disgust": "disgusted",
    "joy": "happy", "sadness": "sad", "平静": "neutral", "开心": "happy", "难过": "sad",
    "生气": "angry", "害怕": "fearful", "惊讶": "surprised", "嫌恶": "disgusted",
}


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def lines(path):
    return [json.loads(line) for line in path.read_text("utf-8-sig").splitlines() if line.strip()]


def write_lines(path, rows):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def review_page(work, review):
    template = Path(__file__).with_name("review.html.in").read_text("utf-8")
    payload = json.dumps(review, ensure_ascii=False).replace("<", r"\u003c")
    (work / "review.html").write_text(template.replace("__ROWS__", payload), encoding="utf-8")


def tag(s):
    return s.strip().removeprefix("<|").removesuffix("|>").lower()


def emotion(s):
    k = tag(s)
    k = ALIASES.get(k, k)
    return k if k in EMOTIONS else "unknown"


def make_recognizer(model_dir, lang):
    import sherpa_onnx
    files = {}
    for name, checksum in ASR_FILES.items():
        if model_dir:
            p = model_dir / name
        else:
            from huggingface_hub import hf_hub_download
            p = Path(hf_hub_download(ASR_REPO, name, revision=ASR_REV))
        if sha(p) != checksum:
            raise ValueError(f"SenseVoice 文件校验不符，请检查版本：{name}")
        files[name] = str(p)
    rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=files["model.int8.onnx"], tokens=files["tokens.txt"],
        num_threads=4, language=lang, use_itn=False, provider="cpu",
    )

    def recognize(samples):
        stream = rec.create_stream()
        stream.accept_waveform(16000, soxr.resample(samples, SR, 16000))
        rec.decode_stream(stream)
        out = stream.result
        return {"text": out.text.strip(), "emotion": out.emotion, "event": out.event,
                "lang": out.lang, "confidence": None}
    return recognize


def measurements(x):
    import librosa
    peak = float(np.abs(x).max())
    if peak < 1e-5:
        raise ValueError("无有效声音")
    loud = float(pyln.Meter(SR).integrated_loudness(x))
    if not math.isfinite(loud):
        raise ValueError("无法计算响度")
    # Unvoiced frames are never interpreted as low pitch.
    f0, voiced, prob = librosa.pyin(x, sr=SR, fmin=70, fmax=800, frame_length=1024,
                                    hop_length=240, n_thresholds=32, resolution=0.2)
    hz = f0[voiced & np.isfinite(f0) & (prob >= 0.1)]
    trusted = len(hz) >= 12 and len(hz) >= 0.12 * len(f0)
    end = None
    if trusted:
        n = min(15, len(hz) // 3)
        end = round(12 * math.log2(median(hz[-n:]) / median(hz[-2*n:-n])), 2)
    return dict(seconds=round(len(x) / SR, 4), peak_dbfs=20 * math.log10(peak),
                lufs=round(loud, 3), voiced_ratio=round(len(hz) / len(f0), 3),
                pitch_hz=round(float(median(hz)), 2) if trusted else None, end_st=end)


def split_pauses(x):
    """Cut only at long low-energy gaps, never force a cut inside continuous speech."""
    import librosa
    active = librosa.effects.split(x, top_db=36, frame_length=1200, hop_length=240)
    start = 0
    for prev, nxt in zip(active, active[1:]):
        if nxt[0] - prev[1] >= int(0.45 * SR):
            cut = int((nxt[0] + prev[1]) // 2)
            yield start, cut
            start = cut
    yield start, len(x)


def scan(source, work, lang, model_dir=None, manual=False, split=False):
    source, work = source.resolve(), work.resolve()
    if work.is_relative_to(source) or source.is_relative_to(work):
        raise ValueError("原音与工作目录必须分开")
    files = sorted(p for p in source.rglob("*") if p.is_file() and p.suffix.lower() in {".wav", ".flac"})
    if not files:
        raise ValueError("请先放入 WAV 或 FLAC")
    if work.exists():
        raise FileExistsError(f"工作目录已存在，避免覆盖人工修改。请选择新目录：{work}")
    recognize = None if manual else make_recognizer(model_dir, lang)
    work.mkdir(parents=True)
    (work / "clips").mkdir()
    raw, review, rejected = [], [], []
    for f in files:
        if not f.resolve().is_relative_to(source):
            raise ValueError("不读取指向素材目录外的链接")
        rel = f.relative_to(source).as_posix()
        sidecar = f.with_suffix(".txt")
        if sidecar.is_file() and not sidecar.resolve().is_relative_to(source):
            raise ValueError("文本链接指向素材目录外")
        note = sidecar.read_text("utf-8-sig").strip() if sidecar.is_file() else ""
        samples, rate = sf.read(f, dtype="float32", always_2d=True)
        if not samples.size or not np.isfinite(samples).all():
            rejected.append(dict(source=rel, reason="空文件或无效采样"))
            continue
        x = soxr.resample(samples.mean(axis=1), rate, SR)
        cut = split and len(x) > 20 * SR
        if cut and note:
            raise ValueError(f"{rel} 含整段台词，请先按句对齐，或暂时移开同名 txt 后重新转写")
        regions = split_pauses(x) if cut else [(0, len(x))]
        for begin, end in regions:
            y = x[begin:end]
            origin = {"source": rel, "start": begin, "end": end, "sample_rate": SR}
            if not 0.5 * SR <= len(y) <= 20 * SR:
                rejected.append(dict(**origin, reason="长度超出 0.5–20 秒，请人工检查切点"))
                continue
            try:
                feat = measurements(y)
            except ValueError as e:
                rejected.append(dict(**origin, reason=str(e)))
                continue
            result = recognize(y) if recognize else {}
            text = note or result.get("text", "")
            key = f"u{len(raw)+1:06d}"
            audio = work / "clips" / (key + ".wav")
            sf.write(audio, y, SR, subtype="FLOAT")
            flags = []
            if not text:
                flags.append("无台词")
            if result and tag(result["event"]) not in ("speech", ""):
                flags.append("复核声音事件")
            if feat["peak_dbfs"] >= -0.05:
                flags.append("检查源音削波")
            if feat["pitch_hz"] is None:
                flags.append("基频不可靠")
            raw.append(dict(id=key, **origin, audio_sha256=sha(audio),
                            pcm_sha256=hashlib.sha256(y.tobytes()).hexdigest(),
                            measurements=feat, sensevoice=result, asr_revision=ASR_REV if result else None,
                            sidecar_text=note, text_source="txt" if note else ("asr" if result else "missing")))
            group = rel.split("/")[0] if "/" in rel else rel
            # FLOAT WAV headers may contain a timestamp. Bind saved reviews to the PCM.
            review.append(dict(id=key, source=rel, pcm_sha256=raw[-1]["pcm_sha256"],
                               group=group, split="auto",
                               include=bool(text) and "复核声音事件" not in flags,
                               text=text, language=LANG[lang], emotion=emotion(result.get("emotion", "")),
                               instruct=None, flags=flags))
            print(f"{key}  {rel}  {', '.join(flags)}", flush=True)
    write_lines(work / "raw.jsonl", raw)
    write_lines(work / "review.jsonl", review)
    write_lines(work / "rejected.jsonl", rejected)
    review_page(work, review)
    print(f"保留 {len(raw)} 段，另有 {len(rejected)} 段需重新处理。请先检查 review.jsonl。")
    if not raw:
        raise ValueError("没有可用短句")


def text_key(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def partition(rows):
    """Connect clips by original recording, user group and normalized transcript."""
    parent = list(range(len(rows)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    known = {}
    for i, r in enumerate(rows):
        for k in ("source", "group", "text"):
            v = text_key(r[k]) if k == "text" else r[k].casefold()
            j = known.setdefault((k, v), i)
            parent[find(i)] = find(j)
    groups = {}
    for i, row in enumerate(rows):
        groups.setdefault(find(i), []).append(row)
    auto = []
    for group in groups.values():
        explicit = {r["split"] for r in group} - {"auto"}
        if len(explicit) > 1:
            raise ValueError("同来源、同组或同文跨训练与验证集：" + group[0]["id"])
        if explicit:
            for r in group:
                r["split"] = next(iter(explicit))
        else:
            auto.append(group)
    # Stable and group-disjoint. With one group there is no independent validation.
    val = sum(r["split"] == "valid" for r in rows)
    for group in sorted(auto, key=lambda g: (len(g), g[0]["id"])):
        take = val < max(1, round(len(rows)*.1)) and val + len(group) < len(rows)
        for row in group:
            row["split"] = "valid" if take else "train"
        val += len(group) if take else 0
    if not any(r["split"] == "train" for r in rows):
        raise ValueError("需要至少一条训练录音")


def derive(row, baseline):
    if row["instruct"] is not None:
        return row["instruct"].strip()
    ja = row["language"] == "Japanese"
    i = int(ja)
    phrases = []
    if row["emotion"] in EMOTIONS:
        phrases.append(EMOTIONS[row["emotion"]][i])
    f = row["measures"]
    if f["pitch_hz"] and baseline["pitch_hz"]:
        delta = 12 * math.log2(f["pitch_hz"] / baseline["pitch_hz"])
        if abs(delta) >= 2:
            phrases.append((("音调稍高", "やや高めの声で") if delta > 0 else ("音调稍低", "やや低めの声で"))[i])
    typical = baseline["rates"].get(row["language"])
    if typical and abs(row["rate"] / typical - 1) >= .23:
        phrases.append((("语速稍快", "やや早口で") if row["rate"] > typical else ("语速稍慢", "少しゆっくり"))[i])
    if f["end_st"] is not None and abs(f["end_st"]) >= 2:
        phrases.append((("句尾上扬", "語尾を上げる") if f["end_st"] > 0 else ("句尾放低", "語尾を下げる"))[i])
    return ("、" if ja else "，").join(phrases)


def export(work, output, ref=None, target=-23.0, keep_gain=False, reviewed=None):
    work, output = work.resolve(), output.resolve()
    if work.is_relative_to(output) or output.is_relative_to(work):
        raise ValueError("工作目录与导出目录必须分开")
    raw = {r["id"]: r for r in lines(work/"raw.jsonl")}
    review_path = reviewed or work / "review.jsonl"
    edits = lines(review_path)
    if set(raw) != {r["id"] for r in edits} or len(raw) != len(edits):
        raise ValueError("review.jsonl 需要保留所有 id，各出现一次。跳过请设 include 为 false")
    rows, seen = [], {}
    for r in edits:
        key = r["id"]
        src = raw[key]
        if r.get("pcm_sha256") != src["pcm_sha256"] or r.get("source") != src["source"]:
            raise ValueError(f"复核表与当前音频不匹配：{key}")
        if not re.fullmatch(r"u\d+", key) or type(r["include"]) is not bool:
            raise ValueError(f"无效 id 或 include：{key}")
        if not r["include"]:
            continue
        if not text_key(r["text"]) or not r["group"].strip() or r["language"] not in LANG.values():
            raise ValueError(f"请检查 {key} 的台词、分组和语言")
        if r["split"] not in ("auto", "train", "valid"):
            raise ValueError(f"请检查 {key} 的 split")
        if r["emotion"] != "unknown" and emotion(r["emotion"]) == "unknown":
            raise ValueError(f"{key} 未知情绪，请使用 unknown 并在 instruct 里描述读法")
        if r["instruct"] is not None and not isinstance(r["instruct"], str):
            raise ValueError(f"{key} 的 instruct 应为字符串或 null")
        if any("<|" in v for v in [r["text"], r["instruct"] or ""]):
            raise ValueError(f"{key} 含模型控制标记")
        if sha(work/"clips"/(key+".wav")) != src["audio_sha256"]:
            raise ValueError(f"{key} 的工作副本已变化，请重新扫描")
        dup = seen.setdefault(src["pcm_sha256"], key)
        if dup != key:
            raise ValueError(f"{dup} 和 {key} 波形重复，请只保留一个")
        f = src["measurements"]
        rows.append(dict(r, source=src["source"], emotion=emotion(r["emotion"]), measures=f,
                         rate=len(text_key(r["text"])) / f["seconds"]))
    partition(rows)
    train = [r for r in rows if r["split"] == "train"]
    choices = [r for r in train if not ref or r["id"] == ref]
    if not choices:
        raise ValueError("参考 id 必须在训练集，必要时将其 split 设为 train")
    reference = min(choices, key=lambda r: abs(5-r["measures"]["seconds"]))["id"]
    def center(field):
        values = [r["measures"][field] for r in train if r["measures"][field] is not None]
        return median(values) if values else None
    rates = {}
    for lang in LANG.values():
        values = [r["rate"] for r in train if r["language"] == lang]
        if len(values) >= 3:
            rates[lang] = median(values)
    base = dict(lufs=center("lufs"), pitch_hz=center("pitch_hz"), rates=rates)
    if not math.isfinite(target) or not -40 <= target <= -10:
        raise ValueError("target-lufs 允许 -40 到 -10")
    gain = 0.0 if keep_gain else min(9.0, max(-9.0, target-base["lufs"]))
    gain = min(gain, -1.0 - max(r["measures"]["peak_dbfs"] for r in train))
    output.mkdir(parents=True, exist_ok=False)
    (output/"audio").mkdir()
    splits = {"train": [], "valid": []}
    for r in rows:
        key = r["id"]
        x, sr = sf.read(work/"clips"/(key+".wav"), dtype="float32")
        if sr != SR or x.ndim != 1:
            raise ValueError(f"{key} 音频格式异常")
        applied = min(gain, -1.0-r["measures"]["peak_dbfs"])
        path = output/"audio"/(key+".wav")
        sf.write(path, x * 10**(applied/20), SR, subtype="PCM_16")
        splits[r["split"]].append(dict(id=key, audio=path.relative_to(output).as_posix(),
            sha256=sha(path), text=r["text"].strip(), language=r["language"], emotion=r["emotion"],
            instruct=derive(r, base), ref_audio=f"audio/{reference}.wav", gain_db=round(applied, 4)))
    for split, part in splits.items():
        write_lines(output/(split+".jsonl"), part)
    info = dict(training_baseline=base, gain_db=gain, reference=reference, review_sha256=sha(review_path),
                sample_rate=SR, counts={k:len(v) for k,v in splits.items()})
    (output/"summary.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"训练 {len(train)}，验证 {len(splits['valid'])}，参考 {reference}，统一增益 {gain:+.2f} dB。")
    if not splits["valid"]:
        print("没有独立验证组。请增加不同来源的录音后再评价泛化。")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="mode", required=True)
    s = sub.add_parser("scan")
    s.add_argument("source", type=Path)
    s.add_argument("work", type=Path)
    s.add_argument("--language", choices=LANG, required=True)
    s.add_argument("--sensevoice", type=Path, help="本地 SenseVoice 模型目录")
    s.add_argument("--manual", action="store_true", help="禁用 ASR 与情绪模型")
    s.add_argument("--split-long", action="store_true", help="尝试沿低能量间隙拆分超过 20 秒的录音")
    e = sub.add_parser("export")
    e.add_argument("work", type=Path)
    e.add_argument("output", type=Path)
    e.add_argument("--ref", help="指定训练集中的参考 id")
    e.add_argument("--review", type=Path, help="使用复核页另存的 JSONL")
    e.add_argument("--target-lufs", type=float, default=-23.)
    e.add_argument("--keep-gain", action="store_true", help="不追目标响度，仍保留峰值余量")
    args = cli.parse_args()
    if args.mode == "scan":
        scan(args.source, args.work, args.language, args.sensevoice, args.manual, args.split_long)
    else:
        export(args.work, args.output, args.ref, args.target_lufs, args.keep_gain, args.review)


if __name__ == "__main__":
    main()
