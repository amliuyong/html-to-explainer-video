#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
tts_build.py —— html-to-explainer-video 的配音与时间轴数据源。

【三个 TTS 引擎】`--provider` / 环境变量 TTS_PROVIDER / project.json 的 provider 字段
（优先级从左到右）。**跑之前先问用户用哪个**（SKILL.md 确认点 3）：

  ali     默认。阿里云百炼 qwen-audio-4-tts（可选 3.1 plus / flash），字级时间戳。
          密钥由 scripts/tts_ali.py 从 ~/ali_tts/api_key.csv 读取 —— 本文件从不接触密钥值。
          默认音色 anmingyuan_v4（安明远，男声，中英同）；Flash 中文萧行之、英文 Andy；Plus 龙安风悦。
  edge    edge-tts 云端合成，免费、免密钥、有词级边界。
          VOICE 默认 zh-CN-YunxiNeural（云希）。
  volcano 火山引擎（豆包）语音合成 2.0。音质更好，**需要 API Key**。
          密钥由 scripts/tts_volcano.py 从 tts.env 读取 —— 本文件从不接触密钥值。
          音色默认 zh_male_m191_uranus_bigtts（云舟 2.0）。
  设置向导：python <skill>/scripts/tts_setup.py --project .
  ★ 三个引擎产出的 manifest 结构完全一致（boundaries 都是「秒 + 原始坐标系」），
    timeline_build.py / subs.py / 渲染器零改动。

【血统与口径】工程化外壳移植自 anything2explainer 的 tts_build.py（经
html-video-workbuddy-driver 的 tts_edges.py 二次实战），核心五件事：
  ① RATE 默认 +8%（长片解说密度；短视频高密度场景可加到 +20%~+37%，
     标定法：同一句话跨 RATE 对比，dur×(1+rate) 应为常数 → 线性可外推）
  ② 每次合成 asyncio.wait_for 硬超时 45s —— edge-tts 的 websocket 会
     偶发**永久挂起**（不抛错不返回零日志），必须把挂死变成可重试失败
  ③ 指数退避重试 4 次（微软端点连续请求会限流抛 NoAudioReceived）
  ④ 句间 0.8s 间隔 + 磁盘缓存（sig 含 engine/boundary 与 trim —— 参数变了旧缓存自动失效）
  ⑤ 默认裁首尾静音（首回退 0.03s 保爆破音、尾保留 0.12s 保收音），
     裁完段间停顿才由 GAP 显式控制

两个 edge-tts 7.x 的坑（已处理，别删）：
  1) boundary 默认 'SentenceBoundary' → 整句一个事件，字幕节拍退化成
     按字数插值。必须显式传 boundary='WordBoundary'。
  2) 相邻数字熔成大数（「沪深300」「4479.55点」→「三百万四千…」），
     数字与数字之间补中文逗号。
  ※ 数字补逗号只在 edge 引擎做：它会改动送进去的文本，从而影响词边界与解说词的
    逐字对齐。火山与阿里都不熔读（阿里实测 4479.55 读作「四千四百七十九点五五」），
    原样送原文（对齐最稳）。
  ※ 三个引擎送的都是**去掉切块符 `|` 的文本**（subs.strip_chunk_marks）：`|` 只给 subs.py 切字幕块，
    原样送给阿里会被读成「竖线」（lessons #142）。manifest 的 original_text 仍是带 `|` 的原文。

时长两级口径（manifest 同时写两个，下游各取所需）：
  container_duration_sec  裁完后 MP3 容器时长 → **帧时长用这个**（音画同步）
  speech_end_sec          词边界末尾（裁后坐标系）→ **末块字幕收尾用这个**
  duration_sec            词边界末尾（原始坐标系）→ 仅排查用
  even_timestamps         "whole" / "tail" / null：字级时间戳是不是插值的（不在真的时间戳的网格上、每字一样长或
                          段尾步长相同；整段 / 从某个字起，lessons #140）；被标出来的段打 ⚠，建议改写那一段再重配

合成结果的体检（lessons #150）：读流被截断时引擎照样「成功」返回半截音频。三个引擎的结果进缓存之前都要过两条，
不过就算合成失败 —— 退避重试，重试完还不过就非零退出；坏的结果不写缓存、不覆盖 audio/<id>.mp3：
  ① 有可念的字，却一个字级时间戳都没有（boundary_count 0）；
  ② 音频短得不像这段文字：裁后容器时长 < SHORT_SEC_PER_UNIT × 可念单位数 ÷ 语速倍数。
  读缓存时同样过这两条：坏的缓存（2.2.0 及以前写进去的截断结果）不用，重新合成。

用法（项目目录内）：
  python tts_build.py --project . [--provider ali|edge|volcano] [--rate +8%]
                     [--model v4|plus|flash] [--voice anmingyuan_v4] [--no-trim]
产出：
  audio/<id>.mp3 + audio-manifest.json
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys

import edge_tts

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subs  # noqa: E402  —— 切块符 `|` 怎么切、怎么去，只在 subs.py 定义
import tts_ali  # noqa: E402
import tts_volcano  # noqa: E402

PROVIDERS = ("ali", "edge", "volcano")
DEFAULT_PROVIDER = "ali"
PROVIDER_LABEL = {"ali": "阿里云百炼", "edge": "edge-tts", "volcano": "火山引擎"}

DEFAULT_VOICE_ZH = "zh-CN-YunxiNeural"   # 云希，男声
DEFAULT_VOICE_EN = "en-US-GuyNeural"
DEFAULT_RATE = "+8%"
DEFAULT_VOLUME = "+0%"
DEFAULT_PITCH = "+0Hz"
DEFAULT_TIMEOUT = 45.0
DEFAULT_RETRIES = 4
RETRY_SLEEP = 0.8
RETRY_BACKOFF = 1.5       # 第 k 次失败后等 k × 1.5 秒再试
VOLCANO_TIMEOUT = 60.0
VOLCANO_RETRIES = 3
ALI_TIMEOUT = 60.0
ALI_RETRIES = 3

TRIM_HEAD_BACKOFF = 0.03
TRIM_TAIL_KEEP = 0.12
TRIM_THRESHOLD = 0.004

# 字级时间戳是插值的（lessons #140）：阿里对某些写法不给真的时间戳，把一段（或从某个字起到段尾）的时长按字数分给每个字。
# 真的时间戳落在网格上，插值的不在：中文的字级时间戳在 1/32 秒网格上（多数在 1/16 秒上），
# 英文的词级时间戳在 0.08 秒网格上（lessons #146）。音频没问题，只是字幕和 B() 节拍对不上吐字，下游不报错。
EVEN_MIN_CHARS = 6        # 不到 6 个字不判：插值和真的分不开
EVEN_GRIDS = (1 / 32, 0.08)   # 真的时间戳落在其中一个网格上：中文字级 1/32 秒，英文词级 0.08 秒；一段只用一个，取落点多的那个
V4_GRID = 0.08            # qwen-audio-4 中英文都是 0.08 秒 ÷ 语速倍数，见 even_grids（lessons #160）
EVEN_GRID_TOL = 0.001     # offset 取整到毫秒：离格点 ≤ 1 ms 算在网格上（0.438 是 0.4375）
EVEN_OFF_SHARE = 0.5      # 至少这么多的 offset 不在网格上
EVEN_OFF_RUN = 8          # 或者有这么多个连续不在网格上
EVEN_WHOLE_SPREAD = 0.02  # 每字时长 max − min 小于它（秒）：每字一样长（插值碰巧落在网格上时靠它）
EVEN_TAIL_STEPS = 8       # 段尾至少这么多个相等的 offset 步长
EVEN_STEP_TOL = 0.0025    # 两个步长相差小于它（秒）就算相等（取整到毫秒后，同一个步长会差 2 ms）

# 音频短得不像这段文字（lessons #150）：语速 +0% 时每个可念单位至少这么多秒，语速 +N% 时除以 1 + N/100。
# 可念单位：一个汉字算一个；字母、数字连成的一串（一个英文词、一个数）算一个 —— 按字母数，英文片每段都会撞线。
# 依据（裁后容器时长 × 语速倍数 ÷ 单位数，即折回 +0% 的每单位秒数）：一个中文系列 1164 段（xuyuyuan_v3.1，+28%）
# 中位数 0.280，最快的一段 0.211；另一部中文片 54 段（anmingyuan_v3.1，+8%）最快 0.187；两部英文片 15 段（Andy_v3.1）最快 0.338。
# 0.11 是 xuyuyuan 中位数的 39%，最快的真实段落是它的 1.7 倍以上。只抓粗的截断（半截以下）；细的靠 ① 和读流查结束帧。
SHORT_SEC_PER_UNIT = 0.11
_HAN = re.compile("[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")   # 汉字（含扩展区、兼容区）

_NUMERIC_RUN = re.compile(r"[0-9]+(?:\.[0-9]+)?")


class BadSynthesis(RuntimeError):
    """引擎「成功」返回了，结果却不能用（没有时间戳 / 音频短得不像这段文字，多半是读流被截断）。可重试。"""

    retryable = True


def speakable_units(text: str) -> int:
    """可念单位数：汉字一个算一个，字母或数字连成的一串算一个（词里的 ' ’ 不断开：don't 是一个）。
    标点、空白、符号不算。数字读出来往往不止一个音节（2026 → 二零二六），少算只会让下限更松。"""
    s = text or ""
    n, run = 0, False
    for i, ch in enumerate(s):
        if _HAN.match(ch):
            n, run = n + 1, False
        elif ch.isalnum():
            n += 0 if run else 1
            run = True
        elif not (ch in "'’" and run and i + 1 < len(s) and s[i + 1].isalnum() and not _HAN.match(s[i + 1])):
            run = False
    return n


def synthesis_problem(text: str, bounds: list[dict], audio_sec: float, rate) -> str | None:
    """合成结果能不能用：不能用时返回原因（一行），能用时是 None。text 是送出去的文本，audio_sec 是裁后容器时长。"""
    units = speakable_units(text)
    if not units:
        return None                          # 没有可念的字，两条都不判
    if not bounds:
        return f"没有字级时间戳（boundary_count 0，这段有 {units} 个可念单位），多半是读流被截断"
    floor = SHORT_SEC_PER_UNIT * units / tts_ali.rate_multiplier(rate)
    if audio_sec < floor:
        return (f"音频只有 {audio_sec:.2f}s：{units} 个可念单位、语速 {rate} 至少要 {floor:.2f}s，"
                f"多半是读流被截断")
    return None


def sanitize_for_tts(text: str) -> str:
    """相邻数字之间补中文逗号，防熔读（4479.55 这种完整数字不会被拆）。"""
    tokens, last = [], 0
    for m in _NUMERIC_RUN.finditer(text):
        tokens.append(("text", text[last:m.start()]))
        tokens.append(("num", m.group(0)))
        last = m.end()
    tokens.append(("text", text[last:]))

    out: list[str] = []
    prev_kind = None
    for kind, val in tokens:
        if kind == "num" and prev_kind == "num":
            if out and not out[-1].endswith(("，", ",", "。")):
                out.append("，")
        out.append(val)
        prev_kind = kind
    return "".join(out)


def _even_tail(chars: list[dict]) -> int:
    """段尾有几个相等的 offset 步长（相邻两字的起点差按毫秒取整后比）。"""
    offs = [float(b["offset_sec"]) for b in chars]
    steps = [round(offs[i + 1] - offs[i], 3) for i in range(len(offs) - 1)]
    run = 1 if steps else 0
    for i in range(len(steps) - 1, 0, -1):
        if abs(steps[i] - steps[i - 1]) >= EVEN_STEP_TOL:
            break
        run += 1
    return run


def _off_grid(offset: float, grid: float) -> bool:
    return abs(offset / grid - round(offset / grid)) * grid > EVEN_GRID_TOL


def even_grids(provider: str, model: str, rate) -> tuple[float, ...]:
    """这次合成的真时间戳该落在哪些网格上。qwen-audio-4 随语速缩放（2026-12-31 实测 -50% 到 +100%，
    偏差 ≤ 0.5 ms），套 3.1 的网格会把每一段都误报成插值。"""
    if provider == "ali" and model == tts_ali.MODEL_V4:
        return (V4_GRID / tts_ali.rate_multiplier(rate),)
    return EVEN_GRIDS


def _segment_grid(chars: list[dict], grids: tuple[float, ...] = EVEN_GRIDS) -> float:
    """这一段的时间戳用哪个网格：落点多的那个（一样多取 1/32 秒）。逐个字「两个网格都不在才算不在」不行：
    插值的、挪开几毫秒的 offset 会碰巧落在另一个网格上，把连续不在网格上的那一串切断（lessons #146）。"""
    hits = [sum(not _off_grid(float(b["offset_sec"]), g) for b in chars) for g in grids]
    return grids[hits.index(max(hits))]


def even_assess(bounds: list[dict], grids: tuple[float, ...] = EVEN_GRIDS) -> tuple[str, int] | None:
    """字级时间戳是不是插值的：("whole" | "tail", 插值从第几个字起)，正常（或不到 6 个字不判）时是 None。
    插值从第 1、2 个字起算整段（插值的段第一个字常在 0.000 s，在网格上），从后面起算段尾。"""
    chars = [b for b in bounds if str(b.get("text", "")).strip()]
    n = len(chars)
    if n < EVEN_MIN_CHARS:
        return None
    durs = [round(float(b["duration_sec"]), 3) for b in chars]
    if max(durs) - min(durs) < EVEN_WHOLE_SPREAD:
        return "whole", 0
    grid = _segment_grid(chars, grids)
    off = [_off_grid(float(b["offset_sec"]), grid) for b in chars]
    best = best_start = run = 0
    for i, f in enumerate(off):
        run = run + 1 if f else 0
        if run > best:
            best, best_start = run, i - run + 1
    if sum(off) >= EVEN_OFF_SHARE * n:
        start = off.index(True)
    elif best >= EVEN_OFF_RUN:
        start = best_start
    elif _even_tail(chars) >= EVEN_TAIL_STEPS:
        start = n - _even_tail(chars) - 1
    else:
        return None
    return ("whole" if start <= 1 else "tail"), start


def even_timestamps(bounds: list[dict], grids: tuple[float, ...] = EVEN_GRIDS) -> str | None:
    """manifest 里记的那个字段："whole"（整段插值）、"tail"（从某个字起到段尾）或 None。"""
    a = even_assess(bounds, grids)
    return a[0] if a else None


def even_warning(key: str, kind: str, bounds: list[dict], grids: tuple[float, ...] = EVEN_GRIDS) -> str:
    """被标出来的段打的那一行提醒。"""
    n = len([b for b in bounds if str(b.get("text", "")).strip()])
    start = (even_assess(bounds, grids) or (kind, 0))[1]
    where = f"整段 {n} 个字" if kind == "whole" else f"后 {n - start}/{n} 个字"
    return (f"  ⚠ [{key}] 字级时间戳是插值的（{where}）：服务端没给真的时间戳，字幕和 B() 节拍会对不上吐字。"
            f"建议改写这一段（换个说法、调语序、拆句）再重配")


def _boundary_kwarg() -> str:
    try:
        p = inspect.signature(edge_tts.Communicate.__init__).parameters
        return "WordBoundary" if "boundary" in p else "n/a"
    except Exception:
        return "n/a"


def ffmpeg_exe() -> str:
    from shutil import which
    p = which("ffmpeg")
    if p:
        return p
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def container_duration(path: str) -> float:
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", path],
                       capture_output=True, text=True, errors="replace")
    for line in r.stderr.splitlines():
        if "Duration:" in line:
            t = line.split("Duration:")[1].split(",")[0].strip()
            h, m, s = t.split(":")
            return round(int(h) * 3600 + int(m) * 60 + float(s), 3)
    return 0.0


def decode_pcm(path: str, sr: int = 48000):
    import numpy as np
    r = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", path, "-f", "f32le",
                        "-ac", "1", "-ar", str(sr), "-"], capture_output=True)
    return np.frombuffer(r.stdout, dtype=np.float32)


def speech_window(path: str, sr: int = 48000):
    import numpy as np
    x = decode_pcm(path, sr)
    if x.size == 0:
        return 0.0, 0.0
    idx = np.where(np.abs(x) > TRIM_THRESHOLD)[0]
    if idx.size == 0:
        return 0.0, 0.0
    return round(float(idx[0]) / sr, 3), round(float(idx[-1]) / sr, 3)


def trim_edges(path: str, sr: int = 48000) -> float:
    """原地裁首尾静音，返回裁掉的首部长度（秒）。"""
    import numpy as np
    x = decode_pcm(path, sr)
    if x.size == 0:
        return 0.0
    idx = np.where(np.abs(x) > TRIM_THRESHOLD)[0]
    if idx.size == 0:
        return 0.0
    a = max(0, int(idx[0]) - int(TRIM_HEAD_BACKOFF * sr))
    b = min(len(x), int(idx[-1]) + int(TRIM_TAIL_KEEP * sr))
    if b <= a:
        return 0.0
    y = x[a:b]
    tmp = path + ".trim.mp3"
    cmd = [ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "f32le", "-ac", "1", "-ar", str(sr), "-i", "-",
           "-c:a", "libmp3lame", "-b:a", "128k", tmp]
    r = subprocess.run(cmd, input=y.astype("<f4").tobytes(), capture_output=True)
    if r.returncode != 0 or not os.path.exists(tmp):
        print(f"  ⚠ trim 失败，保留原文件：{(r.stderr or b'')[-200:]}", file=sys.stderr)
        return 0.0
    os.replace(tmp, path)
    return round(a / sr, 3)


def _rate_to_int(rate) -> int:
    """'+8%' / '8' / 0.08 / 8 → 8。火山引擎的 speech_rate 是整数百分比（[-50,100]）。

    实现在 tts_volcano.parse_rate_percent —— 语速换算只保留一份，
    tts_setup 做格式清洗时用的是同一份逻辑。
    """
    return tts_volcano.parse_rate_percent(rate)


def _boundary_mode(provider: str) -> str:
    return {"edge": _boundary_kwarg(), "ali": tts_ali.BOUNDARY_MODE}.get(provider, "chars")


def cache_paths(text, voice, rate, volume, pitch, cache_dir, trim, provider="edge", model=""):
    sig = (f"{provider}|{voice}|{rate}|{volume}|{pitch}|"
           f"{_boundary_mode(provider)}|{int(trim)}|{text}")
    if provider == "ali":
        sig = f"{tts_ali.resolve_model_token(model)}|{sig}"
    h = hashlib.sha1(sig.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    d = os.path.join(cache_dir, "trim") if trim else cache_dir
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, h + ".mp3"), os.path.join(d, h + ".json")


async def synth(text, out_path, voice, rate, volume=DEFAULT_VOLUME, pitch=DEFAULT_PITCH,
                cache_dir="", timeout=None, retries=None, trim=True,
                provider="edge", project_dir="", lang="", model="") -> dict:
    """合成一段。provider='edge' 走 edge-tts，'volcano' 走火山引擎，'ali' 走阿里云百炼
    （后两者的密钥由各自的接口包自理）。"""
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    # 切块符 `|` 只给 subs.py 切字幕块，三个引擎都不送：阿里有时把它读成「竖线」，两个 `|` 夹着的短块
    # 还会读成「绝对值」，同一段文字重配又是逐字节相同的音频（lessons #142）。停顿归标点管，去掉不补停顿。
    # 时间戳因此落在去掉 `|` 的文本上；subs.py 对的 tts_text 是各块直接拼起来的，同样没有 `|`。
    plain = subs.strip_chunk_marks(text)
    if provider == "volcano":
        # 火山不熔读相邻数字 → 原样送（去掉 `|` 的）原文，词边界与解说词逐字对齐最稳
        spoken = plain
        timeout = VOLCANO_TIMEOUT if timeout is None else timeout
        retries = VOLCANO_RETRIES if retries is None else retries
    elif provider == "ali":
        model = tts_ali.resolve_model_token(model, voice)
        voice = tts_ali.resolve_voice_token(voice, tts_ali.default_voice(model, lang), model)
        # 阿里同样不熔读；展开读法由 tts_ali.to_original 映射回去掉切块符的文本
        spoken = plain
        timeout = ALI_TIMEOUT if timeout is None else timeout
        retries = ALI_RETRIES if retries is None else retries
    else:
        spoken = sanitize_for_tts(plain)
        timeout = DEFAULT_TIMEOUT if timeout is None else timeout
        retries = DEFAULT_RETRIES if retries is None else retries

    cache_mp3 = cache_js = ""
    if cache_dir:
        # 签名用去掉 `|` 的文本：含 `|` 的段签名变了，重配一次（2.1.1 的旧音频可能念了「竖线」）；
        # 不含 `|` 的段签名不变，照旧命中；以后只挪 `|` 的位置，送的文本一样，也不重配。
        cache_mp3, cache_js = cache_paths(plain, voice, rate, volume, pitch, cache_dir,
                                          trim, provider=provider, model=model)
        if os.path.exists(cache_mp3) and os.path.exists(cache_js):
            cached = json.load(open(cache_js, encoding="utf-8"))
            # 缓存里必须连「首裁了多少」一起存。词边界是原始坐标系，下游 subs.py 靠
            # lead_cut_sec 平移；命中缓存时若把它当 0，重跑出来的字幕会比首跑晚约一帧
            # （实测 0.037s）。见 lessons.md #51。
            if isinstance(cached, dict):
                bounds = cached.get("boundaries") or []
                head_cut = float(cached.get("lead_cut_sec") or 0.0)
            else:                                  # 旧版缓存是裸列表，没有首裁记录
                bounds = cached
                head_cut = 0.0
            cd = container_duration(cache_mp3)
            bad = synthesis_problem(spoken, bounds, cd, rate)
            if bad:
                # 2.2.0 及以前，截断的结果照样进了缓存，重跑拿回的还是它（lessons #150）：
                # 不用它，重新合成；合成好了覆盖它，合成不好就报错退出，它原样留着、下次照样不用
                short = plain if len(plain) <= 24 else plain[:24] + "…"
                print(f"  ⚠ 缓存里这一段是坏的（{bad}），重新合成：{short}", file=sys.stderr)
            else:
                with open(cache_mp3, "rb") as f:
                    open(out_path, "wb").write(f.read())
                dur = bounds[-1]["offset_sec"] + bounds[-1]["duration_sec"] if bounds else 0.0
                return _result(text, spoken, out_path, voice, rate, bounds, dur, head_cut, trim, cd=cd)

    async def _once_edge():
        kw = {}
        b = _boundary_kwarg()
        if b != "n/a":
            kw["boundary"] = b
        comm = edge_tts.Communicate(spoken, voice, rate=rate, volume=volume, pitch=pitch, **kw)
        audio = bytearray()
        bounds: list[dict] = []
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                audio.extend(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                bounds.append({
                    "text": chunk["text"],
                    "offset_sec": round(chunk["offset"] / 10_000_000, 4),
                    "duration_sec": round(chunk["duration"] / 10_000_000, 4),
                })
        if not audio:
            raise RuntimeError("empty audio stream")
        return bytes(audio), bounds

    # 接口包在「要了字幕却没拿到时间戳」时会返回 warning；必须往上抛，
    # 否则下游只能看到「没有词边界」，排查时不知道是音色不支持还是接口出问题。
    warns: list[str] = []

    async def _once_volcano():
        # 同步 HTTP 调用丢到线程里；接口包负责读 tts.env、脱敏、切片与重试
        r = await asyncio.to_thread(
            tts_volcano.synthesize, spoken, voice, _rate_to_int(rate),
            "mp3", 24000, 160000, timeout, 1, None, project_dir)
        if r.get("warning"):
            warns.append(str(r["warning"]))
        return r["audio"], r["boundaries"]

    async def _once_ali():
        # 同上：接口包负责读密钥文件、脱敏与错误分类；重试由下面的外层循环统一管
        r = await asyncio.to_thread(
            tts_ali.synthesize, spoken, voice, rate, "mp3", 24000, timeout, 1, lang,
            model=model)
        if r.get("warning"):
            warns.append(str(r["warning"]))
        return r["audio"], r["boundaries"]

    _once = {"volcano": _once_volcano, "ali": _once_ali}.get(provider, _once_edge)

    # 先写到旁边的 .part 文件，体检过了才换上去：坏的结果不覆盖上一次好的 audio/<id>.mp3（lessons #150）
    root, ext = os.path.splitext(out_path)
    part = f"{root}.part{ext or '.mp3'}"
    last: Exception | None = None
    for attempt in range(retries):
        try:
            audio, bounds = await asyncio.wait_for(_once(), timeout=timeout + 15)
            for w in warns:
                print(f"  ⚠ {w}", file=sys.stderr)
            warns.clear()
            with open(part, "wb") as f:
                f.write(audio)
            await asyncio.sleep(RETRY_SLEEP)
            head_cut = trim_edges(part) if trim else 0.0
            cd = container_duration(part)
            bad = synthesis_problem(spoken, bounds, cd, rate)
            if bad:
                raise BadSynthesis(bad)        # 截断的结果算合成失败：退避重试，不进缓存
            os.replace(part, out_path)
            if cache_dir:
                with open(cache_mp3, "wb") as f:
                    f.write(open(out_path, "rb").read())
                json.dump({"boundaries": bounds, "lead_cut_sec": round(head_cut, 4)},
                          open(cache_js, "w", encoding="utf-8"), ensure_ascii=False)
            dur = bounds[-1]["offset_sec"] + bounds[-1]["duration_sec"] if bounds else 0.0
            return _result(text, spoken, out_path, voice, rate, bounds, dur, head_cut, trim, cd=cd)
        except Exception as e:  # noqa: BLE001
            last = e
            if os.path.exists(part):
                os.remove(part)
            print(f"  [retry {attempt + 1}/{retries}] {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            if getattr(e, "retryable", True) is False:
                break          # 永久性错误（密钥/音色/参数），重试是白等
            if attempt + 1 < retries:
                await asyncio.sleep(RETRY_BACKOFF * (attempt + 1))
    label = PROVIDER_LABEL.get(provider, provider)
    if getattr(last, "retryable", True) is False:
        # 永久性错误（密钥/音色/参数）：只试了一次就别谎报「连续 N 次失败」
        detail = f"{label}：{last}"
    else:
        detail = f"{label} 连续 {attempt + 1} 次失败：{type(last).__name__}: {last}"
    if isinstance(last, BadSynthesis):
        detail += ("\n  坏的结果没写进缓存，也没覆盖上一次的音频。读流截断多半是一时的：稍后重跑；"
                   "同一段一直这样，改写这一段（换个说法）再配；每段都没有时间戳，换回带字级时间戳的音色")
    if provider == "volcano":
        # 抛普通异常（不是 SystemExit）：SystemExit 不是 Exception 子类，
        # 会被 run() 里给火山准备的友好提示漏掉，用户就只看到一串原始报错。
        raise tts_volcano.VolcanoTTSError(detail)
    if provider == "ali":
        raise tts_ali.AliTTSError(detail)
    raise SystemExit(detail + "\n已合成段落走缓存不会重复耗时，稍后重跑即可。")


def _result(text, spoken, out_path, voice, rate, bounds, dur, head_cut, trimmed, cd=None) -> dict:
    cd = container_duration(out_path) if cd is None else cd
    ds, de = speech_window(out_path) if trimmed else (0.0, cd)
    return {
        "path": os.path.abspath(out_path),
        "bytes": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
        "voice": voice, "rate": rate,
        "spoken_text": spoken, "original_text": text,
        # ★ 词边界是「原始坐标系」；裁剪后请用 lead_cut_sec 平移
        "duration_sec": round(dur, 3),
        "lead_cut_sec": round(head_cut, 3),
        # ★ 帧时长口径：裁后容器时长
        "container_duration_sec": cd,
        # ★ 末块字幕收尾口径：裁后坐标系里的语音真实结束
        #   注意 speech_window(out_path) 量的是**已经裁过**的文件，de 本身就在裁后坐标系里，
        #   绝不能再减 head_cut（那会重复扣一次，症状是「重跑（走缓存）与首跑（现合成）
        #   报出的 speech_end 差一个首裁量」，字幕末块提前消失）。见 lessons.md。
        "speech_start_sec": ds if trimmed else 0.0,
        "speech_end_sec": de if trimmed else round(dur, 3),
        "tail_pad_sec": round(max(0.0, cd - (de if trimmed else dur)), 3),
        "boundary_count": len(bounds),
        "boundaries": bounds,
    }


async def run(args) -> int:
    proj = os.path.abspath(args.project)
    pj = json.load(open(os.path.join(proj, "project.json"), encoding="utf-8"))
    narration = json.load(open(os.path.join(proj, "narration.json"), encoding="utf-8"))
    if isinstance(narration, dict):
        narration = narration.get("items") or []

    # 引擎优先级：命令行 --provider > 环境变量 TTS_PROVIDER > project.json
    provider = (args.provider or os.environ.get("TTS_PROVIDER")
                or pj.get("provider") or DEFAULT_PROVIDER).strip().lower()
    if provider not in PROVIDERS:
        print(f"✗ 未知 provider：{provider}（只支持 {' / '.join(PROVIDERS)}）", file=sys.stderr)
        return 1
    lang = pj.get("lang") or ""
    model = ""
    model_arg = getattr(args, "model", "")

    if provider == "volcano":
        # project.json 里存的是显示名（「解说小明 2.0」），但 speaker 字段只认 ID。
        # 在入口就解析成 ID，后面日志/清单里也就是可直接复制的真 ID。
        voice = tts_volcano.resolve_voice_token(
            args.voice or pj.get("voice") or "", tts_volcano.DEFAULT_VOICE)
        rate = args.rate or pj.get("rate") or 0
    elif provider == "ali":
        try:
            raw_voice = args.voice or pj.get("voice") or ""
            model = tts_ali.resolve_model_token(model_arg or pj.get("tts_model", ""), raw_voice)
            # 显式切模型但没指定音色时，使用所选模型的默认音色。
            if model_arg and not args.voice:
                try:
                    previous = tts_ali.resolve_model_token(pj.get("tts_model", ""), pj.get("voice", ""))
                except tts_ali.AliTTSConfigError:
                    previous = ""
                if model != previous:
                    raw_voice = ""
            default = tts_ali.default_voice(model, lang)
            voice = tts_ali.resolve_voice_token(raw_voice, default, model)
        except tts_ali.AliTTSConfigError as e:
            print(f"✗ {e}", file=sys.stderr)
            return 1
        if tts_ali.is_foreign_voice(raw_voice):
            # 旧项目切到阿里时 project.json 里常留着 edge/火山的音色 ID
            print(f"  ⚠ 音色 {raw_voice} 不是阿里音色 → 改用 {voice}"
                  f"（要固定下来：tts_setup.py --provider ali --model {model} --voice <音色>）",
                  file=sys.stderr)
        rate = args.rate or pj.get("rate") or DEFAULT_RATE
    else:
        voice = args.voice or pj.get("voice") or DEFAULT_VOICE_ZH
        rate = args.rate or pj.get("rate") or DEFAULT_RATE

    out_dir = os.path.join(proj, "audio")
    cache = os.path.join(out_dir, "cache")
    results = []
    model_shown = f" · 模型 {model}" if provider == "ali" else ""
    print(f"[tts] 引擎 {provider}{model_shown} · 音色 {voice} · 语速 {rate}", file=sys.stderr)

    for item in narration:
        key, text = item["id"], item["text"]
        try:
            r = await synth(text, os.path.join(out_dir, f"{key}.mp3"),
                            voice=item.get("voice", voice), rate=item.get("rate", rate),
                            cache_dir="" if args.no_cache else cache,
                            trim=not args.no_trim, provider=provider, project_dir=proj,
                            lang=lang, model=model)
        except Exception as e:  # noqa: BLE001
            if provider in ("volcano", "ali"):
                print(f"✗ [{key}] {PROVIDER_LABEL[provider]}合成失败：\n{e}\n"
                      f"  排查：python <skill>/scripts/tts_setup.py --project . --check",
                      file=sys.stderr)
                return 1
            raise
        r["id"] = key
        grids = even_grids(provider, model, rate)
        r["even_timestamps"] = even_timestamps(r["boundaries"], grids)
        results.append(r)
        print(f"  [{key}] {r['bytes']:>8}B  容器 {r['container_duration_sec']:>7.3f}s  "
              f"语音止 {r['speech_end_sec']:>6.3f}s  首裁 {r['lead_cut_sec']:.3f}s  "
              f"bounds={r['boundary_count']}", file=sys.stderr)
        if r["even_timestamps"]:
            print(even_warning(key, r["even_timestamps"], r["boundaries"], grids), file=sys.stderr)

    manifest = {
        "provider": provider, "voice": voice, "rate": rate,
        "trimmed": not args.no_trim,
        "engine": {"volcano": "volcano doubao-tts-2.0 (seed-tts-2.0)",
                   "ali": f"aliyun bailian {model}"}.get(
                       provider, f"edge-tts {edge_tts.__version__}"),
        "boundary_mode": {"edge": _boundary_kwarg(), "ali": tts_ali.BOUNDARY_MODE}.get(
            provider, "char-timestamps"),
        "items": results,
    }
    if provider == "ali":
        manifest["model"] = model
    mp = os.path.join(proj, "audio-manifest.json")
    json.dump(manifest, open(mp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"[tts] {len(results)} 段 → audio/ + {mp}")
    total = sum(r["container_duration_sec"] for r in results)
    print(f"[tts] 容器合计 {total:.2f}s（未含段间 gap；timeline_build.py 会加）")
    even = [r["id"] for r in results if r["even_timestamps"]]
    if even:
        print(f"[tts] ⚠ {len(even)} 段的字级时间戳是插值的：{'、'.join(even)}（见上；manifest 的 even_timestamps）",
              file=sys.stderr)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="html-to-explainer-video 配音合成（阿里云百炼 / edge-tts / 火山引擎）")
    p.add_argument("--project", default=".")
    p.add_argument("--provider", default="", choices=["", *PROVIDERS],
                   help="ali=阿里云百炼 qwen-audio-4-tts（默认，可选 plus / flash；密钥 ~/ali_tts/api_key.csv）；"
                        "edge=免费免密钥；volcano=火山引擎语音合成 2.0（需 tts.env）")
    p.add_argument("--voice", default="")
    p.add_argument("--model", default="", help="阿里模型：v4 / plus / flash / 完整模型 ID；覆盖 project.json 的 tts_model")
    p.add_argument("--rate", default="")
    p.add_argument("--no-trim", action="store_true", help="不裁首尾静音（不建议）")
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
