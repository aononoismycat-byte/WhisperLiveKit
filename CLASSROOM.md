# 听课字幕

在 Windows 电脑上把英文课堂语音实时译成简体中文。字幕页、英文识别和中文翻译都在本机运行。收音从点击「开始收听」开始，音频在内存中处理，双语字幕可以手动导出为 SRT。

## 上课时使用

1. 双击根目录的 **start-classroom.cmd**。模型载入后，浏览器会打开本地字幕页。再次双击可以打开已运行的服务。
2. 线下课选择 **教室麦克风**，首次开始时允许浏览器使用麦克风。默认使用系统麦克风，授权后点「刷新」可按名称选择其他麦克风。网课选择 **网课声音**，选 Zoom 或播放器实际使用的耳机或扬声器。在 Chrome 或 Edge 中也可以选 **仅共享课程标签页**，然后在共享对话框勾选标签页音频。
3. 选课程词表，点击 **开始收听**。看输入音量能确认设备是否收到声音。默认的「概率与随机模型」词表统一中文译名，例如将 *moment generating function* 译成「矩生成函数」。其他课程可以选「通用英语」。
4. **显示英文** 可以对照原话。**暂停** 会处理完已经收到的语音，**继续收听** 会把新字幕接在同一份记录后。**结束本节课** 会等待末句处理完。
5. 点击 **导出双语字幕** 保存带时间戳的 SRT。字幕时间按实际输入的音频时长计算，暂停期间不计时。开始新课或关闭页面前，先导出想保留的记录。**退出本机服务** 会释放模型占用的内存和显存。

## 在另一台 Windows 电脑安装

使用 64 位 Python 3.11 或 3.12。在仓库根目录打开 PowerShell。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[classroom]"
.\.venv\Scripts\python.exe -m classroom --prepare
.\start-classroom.cmd
```

首次准备模型需要联网。程序会下载 NLLB 权重并转换为约 623 MB 的本地推理模型。英文识别可复用同级目录中的 `.whisper_models`。之后上课时从本地缓存加载。需要 NVIDIA 加速时，在此环境安装与显卡驱动匹配的 CUDA 版 PyTorch，并给 CTranslate2 提供匹配的 CUDA/cuDNN 运行库。[PyTorch 安装说明](https://pytorch.org/get-started/locally/) · [faster-whisper GPU 环境](https://github.com/SYSTRAN/faster-whisper#gpu)

本地地址是 [课堂字幕页](http://127.0.0.1:8765/classroom/)。如果设备名称有变动，点击 **刷新**。网课没有输入音量时，核对 Zoom 选择的扬声器和字幕页选择的播放设备。

## 用课程录音复测

先运行本机服务，然后在另一个 PowerShell 窗口执行以下命令，将路径替换为本机的课程文件。

```powershell
.\.venv\Scripts\python.exe -m classroom.replay "D:\课程\lecture.mp4" --seconds 600 --output ".cache\lecture.srt"
```

它按正常播放速度将前十分钟送入网页使用的识别接口，输出已译段数、总耗时和延迟的中位数、95 分位数。延迟从识别引擎估计的英文段尾算到该段最终译文最后一次更新，包含分句、识别和翻译。原声和双语记录保留在本机。

检查整堂课的记录时，可以把时长改成 `--seconds 3600` 并加上 `--speed 5`。回放工具以五倍速为上限，根据当前字幕进度调整送入音频的速度，最后报告实际倍速。

## 搭建流程

| 阶段 | 实现与验证 |
| --- | --- |
| 1. 准备本地环境 | 从 WhisperLiveKit 建立开发分支，安装 Python 环境，准备英文识别权重及量化后的英译中权重。确认断网时也能启动。 |
| 2. 统一声音输入 | 浏览器读取教室麦克风或共享标签页，Windows WASAPI 读取指定播放设备。三种入口都转换为 16 kHz 单声道 PCM，网页显示实时音量。 |
| 3. 连续识别英文 | 音频通过本机 WebSocket 送入 faster-whisper。保留待确认的英文，根据连续识别结果、标点和停顿划分带时间戳的字幕段。 |
| 4. 翻译并对齐 | NLLB 将新出现或有修改的英文翻成简体中文。按同一段英文和时间戳显示双语，概率课词表统一常见译名。 |
| 5. 管理一节课 | 暂停时收齐末句，继续时接续上次的时间轴。结束后可以导出双语 SRT，并退出模型服务。 |
| 6. 验收与优化 | 用同一段课程按原速测延迟，逐项核对专有名词、数字、否定和公式，再用完整课堂时长的素材检查掉线与历史缺段。 |

## 公开录音验收

ACL 60/60 提供句级原始音频，以及经过人工后期校订的英文和中文参考。下载官方数据，解压后找到包含 `text/txt` 和 `segmented_wavs/gold` 的 `eval` 目录。[数据及评测说明](https://iwslt.org/2023/multilingual) · [论文和数据包](https://aclanthology.org/2023.iwslt-1.2/)

在已安装本应用的 CUDA 环境中安装评测依赖 `python -m pip install jiwer sacrebleu`。运行以下命令，替换评测目录和识别权重路径。

```powershell
.\.venv\Scripts\python.exe -m benchmarks.classroom_acl D:\ACL\eval --asr-model D:\models\whisper --output .cache\acl-results.json
```

### 英文识别与中文翻译

固定留出集取从 1 开始编号的第 4、12、20 段，依此每隔 8 段取一段，直到第 412 段，共 52 段。加 `--diagnostic` 可单独运行开发案例 120 和 401。报告分别记录英文 WER、音频经识别和翻译得到的中文 chrF、人工英文直接翻译得到的中文 chrF。chrF 衡量字符片段的重合程度。

留出集上，分句修复前后的 WER 均为 15.64%（140 / 895），音频到中文 chrF 均为 32.21，人工英文到中文 chrF 均为 37.98。第 120 段是单独的诊断案例。输入同一句人工校订英文时，分句修复后的译文保留了法定条款检索的主句及缺乏数据的原因。

同一留出集改用英语专用 Whisper small.en 时，WER 为 17.54%（157 / 895），音频到中文 chrF 为 31.59。它听对了诊断案例第 401 段中的交叉验证术语，但总词错误更多，因此应用继续使用原来的多语种识别模型。[英语专用模型](https://huggingface.co/Systran/faster-whisper-small.en)

### 原速实时延迟

从 ACL 首场报告 `2022.acl-long.410.wav` 的第 37 秒起取 120 秒音频，分别以原速通过本机 WebSocket。结果来自本机 RTX 4060 Laptop，计时起点为英文段的估计音频结束时间。

| 版本 | 双语段数 | 稳定延迟中位数 | 稳定延迟 95 分位 |
| --- | ---: | ---: | ---: |
| 修复前 | 20 | 1.25 秒 | 2.15 秒 |
| 分句修复 | 20 | 1.27 秒 | 2.13 秒 |
| 分句和时间修复，第 1 次 | 17 | 1.67 秒 | 10.77 秒 |
| 分句和时间修复，第 2 次 | 20 | 1.31 秒 | 2.15 秒 |

短片段中少数字幕的稳定时间会明显影响 95 分位。最终版第二次测试的最慢一句为 6.08 秒。

### 长停顿后的字幕时间

将同一段 ACL 原声重复四次，中间各插入 8 秒静音。第四次音频从 45.45 秒开始。旧字幕从 44.07 秒开始，改用原声的采样时钟重置识别位置后，从 45.63 秒开始。长时间沉默后的字幕时间仍按课堂音轨计时。

## 采用的项目

实时识别来自 WhisperLiveKit 和 faster-whisper，中文翻译使用 NLLB-200 distilled 600M，Windows 音频采集使用 PyAudioWPatch。WhisperLiveKit 代码采用 Apache-2.0，NLLB 权重采用 CC BY-NC 4.0。[上游项目](https://github.com/QuentinFuxa/WhisperLiveKit) · [模型卡](https://huggingface.co/facebook/nllb-200-distilled-600M) · [Windows 音频采集](https://github.com/s0d3s/PyAudioWPatch)
