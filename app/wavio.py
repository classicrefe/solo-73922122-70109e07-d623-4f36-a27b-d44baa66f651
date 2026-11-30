"""WAV 读写与校验。

约定：现场录音为 16 kHz、单声道、PCM16 的 WAV，单条不超过 60 秒。
仅用标准库解析 RIFF/WAVE 结构，严格拒绝压缩格式（WAVE_FORMAT_EXTENSIBLE
的 PCM 子格式除外）。
"""
from __future__ import annotations

import io
import struct
import wave

REQUIRED_SAMPLE_RATE = 16000
REQUIRED_CHANNELS = 1
REQUIRED_SAMPLE_WIDTH = 2  # PCM16
MAX_DURATION_SECONDS = 60
MAX_SAMPLES = REQUIRED_SAMPLE_RATE * MAX_DURATION_SECONDS  # 960000

WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
# KSDATAFORMAT_SUBTYPE_PCM 的 GUID 尾段（前 10 字节固定为 00 00 00 00 10 00 80 00 00 AA 00 38 9B 71）
_PCM_SUBTYPE_SUFFIX = b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"


class WavFormatError(ValueError):
    """上传文件不是符合要求的 PCM16 WAV。"""


def _read_fmt_tag(raw: bytes) -> int:
    """从原始字节中定位 fmt 块并返回格式标签，顺带校验 PCM 子格式。"""
    if len(raw) < 12 or raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise WavFormatError("不是 RIFF/WAVE 文件")
    pos = 12
    fmt_tag: int | None = None
    while pos + 8 <= len(raw):
        chunk_id = raw[pos:pos + 4]
        (chunk_size,) = struct.unpack_from("<I", raw, pos + 4)
        body_start = pos + 8
        body_end = body_start + chunk_size
        if body_end > len(raw):
            raise WavFormatError(f"{chunk_id!r} 块长度超出文件范围")
        if chunk_id == b"fmt ":
            if chunk_size < 16:
                raise WavFormatError("fmt 块过短")
            (tag, channels, sample_rate, _, _, bits) = struct.unpack_from(
                "<HHIIHH", raw, body_start
            )
            if tag == WAVE_FORMAT_EXTENSIBLE:
                if chunk_size < 40:
                    raise WavFormatError("WAVE_FORMAT_EXTENSIBLE 的 fmt 块过短")
                # SubFormat GUID 共 16 字节，位于 fmt 数据偏移 24 处
                guid = raw[body_start + 24: body_start + 40]
                if guid[2:] != _PCM_SUBTYPE_SUFFIX:
                    raise WavFormatError("仅支持 PCM 子格式，不支持压缩音频")
                fmt_tag = WAVE_FORMAT_PCM
            else:
                fmt_tag = tag
            if channels != REQUIRED_CHANNELS:
                raise WavFormatError(f"声道数必须为 {REQUIRED_CHANNELS}，实际为 {channels}")
            if sample_rate != REQUIRED_SAMPLE_RATE:
                raise WavFormatError(
                    f"采样率必须为 {REQUIRED_SAMPLE_RATE} Hz，实际为 {sample_rate} Hz"
                )
            if bits != REQUIRED_SAMPLE_WIDTH * 8:
                raise WavFormatError(f"位深必须为 {REQUIRED_SAMPLE_WIDTH * 8}，实际为 {bits}")
        # RIFF 块按字对齐，奇数块长补一个零字节
        pos = body_end + (chunk_size & 1)
    if fmt_tag is None:
        raise WavFormatError("缺少 fmt 块")
    if fmt_tag != WAVE_FORMAT_PCM:
        raise WavFormatError(f"仅支持 PCM（格式标签 0x{fmt_tag:04X} 不受支持）")
    return fmt_tag


def parse_wav(raw: bytes) -> list[int]:
    """校验并解析 WAV，返回有符号 16-bit 采样列表。"""
    _read_fmt_tag(raw)
    try:
        with wave.open(io.BytesIO(raw), "rb") as wf:
            if wf.getnchannels() != REQUIRED_CHANNELS:
                raise WavFormatError("声道数必须为 1")
            if wf.getframerate() != REQUIRED_SAMPLE_RATE:
                raise WavFormatError("采样率必须为 16000 Hz")
            if wf.getsampwidth() != REQUIRED_SAMPLE_WIDTH:
                raise WavFormatError("采样位宽必须为 16 bit")
            n_frames = wf.getnframes()
            frames = wf.readframes(n_frames)
    except wave.Error as exc:  # wave 模块自身的解析错误
        raise WavFormatError(f"WAV 解析失败：{exc}") from exc

    if n_frames > MAX_SAMPLES:
        raise WavFormatError(f"时长不得超过 {MAX_DURATION_SECONDS} 秒（{MAX_SAMPLES} 个采样）")
    usable = (len(frames) // 2) * 2
    if usable // 2 != n_frames:
        # data 块字节数与帧声明不一致，按严谨原则拒绝
        raise WavFormatError("data 块字节数与帧计数不一致")
    samples = list(struct.unpack(f"<{n_frames}h", frames[:usable]))
    return samples


def render_wav(samples: list[int]) -> bytes:
    """把有符号 16-bit 采样渲染为 16 kHz 单声道 PCM16 WAV。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(REQUIRED_CHANNELS)
        wf.setsampwidth(REQUIRED_SAMPLE_WIDTH)
        wf.setframerate(REQUIRED_SAMPLE_RATE)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()
