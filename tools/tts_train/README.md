# 用自己的录音训练一条带语气的声音

这是一套独立的 **Qwen3-TTS 单人 LoRA 微调工具**。给它同一个人的中文或日语录音，就能在本机得到自动转写、情绪与读法候选、可试听的复核页，以及训练用的音频和清单。最后用训练出的适配器合成一条新句子。

不需要打开 ASKA，也不需要聊天 API。初次运行需要下载公开模型。请使用本人录音或已获授权的素材，保管好原音、文字、说话人向量和训练结果。仓库不含角色录音、训练集或声线权重。

**第一次建议先拿几条短句跑通。** 如果只想整理素材或看看标注效果，做完第 3 步即可，不需要显卡。以下命令在 Windows 的 PowerShell 中从仓库根目录运行。每次开新窗口先重新设定 `$py` 和 `$tool`。

## 1　准备录音与环境

安装 64 位 Python 3.12。下载并解压 [ASKA 源码](https://github.com/estriland/ASKA/archive/refs/heads/main.zip)，在包含 `app`、`launcher` 和 `tools` 的文件夹里打开 PowerShell。

```powershell
py -3.12 -m venv .venv-tts
$py = ".\.venv-tts\Scripts\python.exe"
$tool = ".\tools\tts_train"
& $py -m pip install -r "$tool\requirements-prep.txt"
New-Item -ItemType Directory -Force .\tts-local\input | Out-Null
```

把录音放进 `tts-local\input`。优先使用干净无背景音乐的 WAV 或 FLAC，一句一个文件，保留自然的停顿、起音和尾音。每段接受 0.5–20 秒。用同名 UTF-8 文本可指定准确台词，情绪仍会从声音分析。

```text
tts-local/
  input/
    take01/
      001.wav
      001.txt
      002.wav
    take02/
      003.flac
```

同一次录音的片段放在同一个一级子目录。直接放在 input 下的文件默认各自成组。如果拆自同一条长录音，请在复核页把它们的来源组设为相同的名字。多收集同一句话在不同语气下的真实表演，也要保留普通说话的样本。

## 2　自动转写、标注和试听

中文用 `zh`，日语用 `ja`。一批先选一个主语言。

```powershell
& $py "$tool\prepare.py" scan .\tts-local\input .\tts-local\work --language zh
Start-Process .\tts-local\work\review.html
```

第一次自动下载约 228 MiB 的 SenseVoice 量化模型。模型在本机工作。遇到长录音可在 scan 命令后加 `--split-long`，沿至少约 450 毫秒的低能量间隙尝试切开超过 20 秒的文件。连续讲话没有合适间隙时不会强行切句。长录音有整段同名台词时请先对齐到各句，或移开整段文本，避免把同一句标签复制给所有切片。

在浏览器中逐条播放。优先检查相似读音、名字、问句标点、断字、明显配乐、多人说话和情绪转折。听不准时选“无法判断”，有问题的录音可以取消“纳入数据集”。

| 同一段话 | 台词 | 演绎指令 |
|---|---|---|
| 平常问一句 | 你怎么来了？ | 声音自然，最后一个字略微上扬。 |
| 有点惊喜 | 你怎么来了？ | 起句轻快，稍停一下，尾音扬起来。 |
| 日语示例 | もう帰るの？ | 少し寂しそうに、語尾を静かに上げる。 |

指令写能听出来的读法。把台词和读法分开，别把“生气地说”写进台词。页面中“自己写读法”覆盖自动指令，“不带指令”会明确留空。点 **另存复核表**，把下载的 `checked.jsonl` 放到 `tts-local` 里。下次可通过“继续上次复核”重新加载它。

## 3　归一化并导出

```powershell
& $py "$tool\prepare.py" export .\tts-local\work .\tts-local\ready --review .\tts-local\checked.jsonl
```

不加 `--review` 会直接采用工作目录里的初始候选。想选自己的参考声线，可在复核页把一条干净、音色稳定的录音指定为“训练”，然后在导出命令后加上它的编号，例如 `--ref u000004`。默认取训练集里时长最接近 5 秒的一条。所有片段共用这个参考。

- **标签归一化**　原始识别结果、声音事件和基频测量保留在 `work/raw.jsonl`。情绪映射为统一标签。结合训练集音高中位数、同语言字数每秒和最后两段有声帧的音高趋势，生成简短的中文或日语 `instruct`。语速是近似值。识别器没有提供可信度时保留空值，未知情绪不会自动填成平静。
- **响度归一化**　另存 24 kHz 单声道副本。只根据训练集的响度中位数算一份全局增益，默认以 −23 LUFS 为目标，调节范围通常为 ±9 dB。保证采样峰值留出 1 dB 余量优先。训练句共用增益，验证音频只在可能超峰时额外衰减。轻声与高声的相对差异得以保留。用 `--keep-gain` 跳过目标响度调整，仍保留峰值余量。没有自动压缩动态或修复原有削波。
- **划分与排重**　同源、同组或规范化后同文的片段放在一起，自动划分尽量留约一成验证。只有一个组时可能没有验证集。波形完全重复会提示只保留一条。相似但不完全相同的录音仍需自己复核。

检查 `ready/summary.json` 里的参考编号、训练和验证条数，再打开 `ready/train.jsonl` 抽看几行。每行都含音频相对路径、台词、参考音频、语言和读法。用不同的输出目录名即可重新导出，原音和已保存的候选不会被覆盖。

## 4　微调 Qwen3-TTS

以下入口使用支持 BF16 的 NVIDIA GPU。示例使用 PyTorch 2.8.0 和 CUDA 12.9 轮子，驱动不匹配时请从 [PyTorch 的版本说明](https://pytorch.org/get-started/previous-versions/)选择同版 CUDA 组合。先执行第 1 步建好虚拟环境。

```powershell
& $py -m pip install torch==2.8.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cu129
& $py -m pip install -r "$tool\requirements.txt"
& $py "$tool\train.py" fit .\tts-local\ready .\tts-local\run01 --epochs 3
```

首次下载完整的 **Qwen3-TTS-12Hz-1.7B-Base**，含语音分词器，两份主要权重合计约 4.23 GiB。已有模型时可在训练和试听命令末尾加 `--base .\tts-local\base`，目录内要有 `config.json`、`model.safetensors` 和完整的 `speech_tokenizer` 等文件。不要混用 0.6B 或预制的 CustomVoice 模型。

先验通路时可将训练命令里的输出改为 `tts-local\smoke`，加 `--max-steps 1`。这会真的更新一次参数，不能据此判断音色。正式训练另选空目录。默认逐句训练、每 4 句累积一次梯度、学习率 2e-6，LoRA 秩 16。显存紧张先缩短最长片段，梯度累积不会缩小单句本身的显存峰值。

每轮输出一个 `epoch-N`，内含适配器、说话人向量、配置和 `run.json`。日志里的 `valid` 为空表示没有独立验证集。不要只挑训练损失最低的一轮。请在不同轮次用相同新句、相同读法和种子试听，对比音色、尾词完整性和情绪变化。

## 5　合成未见过的新句子

```powershell
& $py "$tool\train.py" speak .\tts-local\run01\epoch-1 .\tts-local\calm.wav --language Chinese --text "我们明天再一起去吧。" --instruct "平静自然地说，句尾放低。" --seed 42
& $py "$tool\train.py" speak .\tts-local\run01\epoch-1 .\tts-local\bright.wav --language Chinese --text "我们明天再一起去吧。" --instruct "带着笑意，说得轻快一点。" --seed 42
```

日语录音用 `--language Japanese`，台词和读法相应换成日语。两条试听命令只改变了指令和输出文件名。训练器会把 `instruct` 放在独立的文本前缀中，正文单独编码。声码首路只做一次因果位移，其余 15 路按同一帧的对应码本计算损失。实际能控制哪些读法，取决于录音里有没有相应的表演以及标注是否准确。

**此版本交付到本地 WAV 试听。** 不会安装或替换桌面客户端的声线。适配器需要配合同版 Base 和本工具的说话人向量使用，单独一份 LoRA 不能直接播放。

## 常见问题

- **模型下载不方便**　按下方固定版本下载 SenseVoice 的 `model.int8.onnx` 与 `tokens.txt`，给 scan 加 `--sensevoice .\tts-local\sensevoice`。如果已有每句台词，也可用 `--manual` 跳过语音识别及情绪模型，仍会测声学特征。缺台词的片段默认不入选。
- **为什么跳过了一些文件**　看 `work/rejected.jsonl` 和复核页。切片位置用 24 kHz 样本编号表示。提取和分组不做人声分离、说话人鉴别或自动翻译。
- **输出目录已存在**　重新扫描、导出、训练和试听都请换一个新名字。只改台词和读法时直接重新导出，无需重跑语音模型。
- **需要额外训练仓库吗**　直接使用本目录即可。执行 `& $py "$tool\test_recipe.py" -v` 可以用本机合成的测试信号检查分组、响度、人工覆盖和输入保护，不下载模型。真实 GPU 训练请另走第 4 步。

## 来源与使用范围

本工具的 ASKA 自有代码按仓库 [GPL-3.0-only](../../LICENSE) 提供。模型与依赖由使用者另行获取。代码许可与录音、说话人、模型及生成物的使用权限需分别核对。

- [Qwen3-TTS 官方训练示例](https://github.com/QwenLM/Qwen3-TTS/tree/main/finetuning)、[Base 固定版本](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base/tree/fd4b254389122332181a7c3db7f27e918eec64e3)和 [qwen-tts 0.1.1](https://pypi.org/project/qwen-tts/0.1.1/)。本工具按官方推理布局实现独立的条件 LoRA，适配部分的上游许可见 [Apache-2.0](../../app/licenses/Qwen-Apache-2.0.txt)。
- [SenseVoiceSmall 原模型及条款](https://huggingface.co/FunAudioLLM/SenseVoiceSmall)、[量化文件固定版本](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/tree/2365baeacb507f821a0c8120fcee3d484dba7a07)和 [sherpa-onnx](https://k2-fsa.github.io/sherpa/onnx/sense-voice/pretrained.html)。轻量自动标注只给候选。它不能还原逐字表演或完整录音棚指示。
- 训练使用 [PEFT](https://github.com/huggingface/peft)，响度测量使用 [pyloudnorm](https://github.com/csteinmetz1/pyloudnorm)，音高估计使用 [librosa pYIN](https://librosa.org/doc/latest/generated/librosa.pyin.html)。具体版本见本目录两个 requirements 文件。
