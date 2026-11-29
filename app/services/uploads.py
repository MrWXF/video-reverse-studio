"""Upload filename, content-signature, size, and text-sanitization helpers."""

import re
from pathlib import Path

# 允许上传的视频扩展名白名单
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
# 控制字符（含 \n\r）：清除后防止日志注入与终端显示错乱
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class UploadValidationError(ValueError):
    """The uploaded file failed signature or format validation."""

    pass


class UploadTooLargeError(UploadValidationError):
    """The uploaded file exceeded the configured byte limit."""

    pass


def safe_filename(name: str, fallback: str = "未命名") -> str:
    """Return a display-safe basename without control characters."""
    # 统一分隔符后只取最后一段，丢弃客户端传入的任何目录部分（防路径穿越）
    normalized = (name or "").replace("\\", "/")
    basename = Path(normalized).name.strip()
    # 去掉控制字符及首尾空格/点号（防隐藏文件与 Windows 保留名）
    basename = _CONTROL_CHARS.sub("", basename).strip(" .")
    # 截断到 200 字符；清洗后为空则使用兜底名
    return basename[:200] or fallback


def clean_text(value: str, *, default: str = "", limit: int = 200) -> str:
    """Strip control characters, trim text, and apply a fallback and length limit."""
    text = _CONTROL_CHARS.sub("", value or "").strip()
    return (text or default)[:limit]


def validate_video_header(suffix: str, header: bytes) -> None:
    """Check the container signature instead of trusting the extension."""
    # 头部不足 12 字节说明文件过小，不可能是合法视频容器
    if len(header) < 12:
        raise UploadValidationError("上传的文件不是有效的视频容器")
    suffix = suffix.lower()
    # 逐格式做魔数校验：扩展名与内容不符直接拒绝（防伪装成视频的任意文件）
    if suffix in {".mp4", ".mov", ".m4v"}:
        # MP4/MOV/M4V 家族：前 64 字节内应出现 ftyp 盒
        if b"ftyp" not in header[:64]:
            raise UploadValidationError("文件内容与 MP4/MOV 扩展名不匹配")
        return
    if suffix in {".webm", ".mkv"}:
        # WebM/MKV：EBML 魔数 0x1A45DFA3 开头
        if not header.startswith(b"\x1aE\xdf\xa3"):
            raise UploadValidationError("文件内容与 WebM/MKV 扩展名不匹配")
        return
    if suffix == ".avi":
        # AVI：RIFF 头 + 偏移 8 处的 "AVI " 标识
        if not (header.startswith(b"RIFF") and header[8:12] == b"AVI "):
            raise UploadValidationError("文件内容与 AVI 扩展名不匹配")
        return
    raise UploadValidationError(f"不支持的视频格式：{suffix or '未知'}")


def save_validated_upload(upload, target: Path, limit_bytes: int) -> int:
    """Stream an upload to disk after validating its container signature."""
    # 先读 64 字节做容器魔数校验，通过后才开始落盘
    header = upload.file.read(64)
    if not header:
        raise UploadValidationError("上传的文件为空")
    validate_video_header(target.suffix, header)
    written = len(header)
    if written > limit_bytes:
        raise UploadTooLargeError("上传文件超过大小限制")
    with target.open("wb") as handle:
        # 先写入已校验的头部字节
        handle.write(header)
        # 再按 1MB 分块流式写入并累计字节数：超限立即中断，整文件无需驻留内存
        while True:
            chunk = upload.file.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > limit_bytes:
                raise UploadTooLargeError("上传文件超过大小限制")
            handle.write(chunk)
    return written
