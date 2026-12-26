import asyncio
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Параметры кружочка (Telegram Video Note)
# 480x480: строго квадратный, кратен 16, ниже проблемного порога 640px,
# хорошо выглядит на мобильных экранах и гарантированно укладывается в лимит 12 МБ.
CIRCLE_SIZE = 480
MAX_DURATION_SEC = 59.8  # Запас от 60.0s на округление AAC-фреймов
MAX_OUTPUT_SIZE_BYTES = 12 * 1024 * 1024  # Безопасный лимит размера кружочка (12 МБ)
FFMPEG_TIMEOUT_SEC = 180

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*Audio:")
_VIDEO_STREAM_RE = re.compile(r"Stream #\d+:\d+[^:]*:\s*Video:")

# Ограничиваем число одновременных конвертаций (по умолчанию 1 — безопасно для телефона/Termux)
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
_CONVERSION_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


@dataclass(frozen=True)
class MediaInfo:
    duration: Optional[float]
    has_video: bool
    has_audio: bool


@dataclass(frozen=True)
class ProcessedVideo:
    path: Path
    length: int
    duration: int
    trimmed: bool


def get_ffmpeg_exe() -> str:
    """Возвращает путь к бинарнику ffmpeg (системный или из imageio-ffmpeg)."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError as exc:
        raise RuntimeError(
            "FFmpeg не найден. Установите ffmpeg или пакет imageio-ffmpeg."
        ) from exc


async def _run_subprocess(cmd: list[str], timeout: float = FFMPEG_TIMEOUT_SEC) -> tuple[int, str]:
    """Запускает процесс асинхронно и возвращает (returncode, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"Превышено время обработки видео ({int(timeout)} сек).")

    stderr_text = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""
    return proc.returncode or 0, stderr_text


async def probe_media(file_path: Path, ffmpeg_exe: Optional[str] = None) -> MediaInfo:
    """Получает длительность и наличие видео/аудио дорожек через ffmpeg."""
    exe = ffmpeg_exe or get_ffmpeg_exe()
    _, stderr = await _run_subprocess([exe, "-hide_banner", "-i", str(file_path)], timeout=30)

    duration: Optional[float] = None
    match = _DURATION_RE.search(stderr)
    if match:
        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    has_video = bool(_VIDEO_STREAM_RE.search(stderr))
    has_audio = bool(_AUDIO_STREAM_RE.search(stderr))
    return MediaInfo(duration=duration, has_video=has_video, has_audio=has_audio)


def _build_ffmpeg_cmd(
    ffmpeg_exe: str,
    input_path: Path,
    output_path: Path,
    has_audio: bool,
    crf: int = 24,
    maxrate: str = "1200k",
    bufsize: str = "2400k",
) -> list[str]:
    """
    Собирает команду ffmpeg для гарантированного Telegram Video Note:
    - fps=30: нормализует VFR-видео с телефонов
    - коррекция SAR -> 1:1 перед кропом (чтобы анаморфные видео не сплющивались)
    - кроп по центру в идеальный квадрат
    - ресайз до 480x480 (строго <= 640x640, чётные стороны, кратно 16)
    - H.264 Main Profile + yuv420p (совместимость с HDR/10-bit видео iPhone/Android)
    - валидная AAC-дорожка (или тишина anullsrc, если видео без звука)
    - faststart + очистка метаданных (убирает баги с поворотом и парсером Telegram)
    """
    vf = (
        f"fps=30,"
        f"scale='max(2,trunc(iw*if(gt(sar,0),sar,1)/2)*2)':'max(2,trunc(ih/2)*2)':flags=lanczos,"
        f"setsar=1,"
        f"crop='min(iw,ih)':'min(iw,ih)',"
        f"scale={CIRCLE_SIZE}:{CIRCLE_SIZE}:flags=lanczos,"
        f"setsar=1"
    )

    cmd = [ffmpeg_exe, "-hide_banner", "-y", "-i", str(input_path)]

    if not has_audio:
        # Добавляем тихую аудиодорожку, чтобы Telegram не сбрасывал видео без звука в обычный MP4
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    cmd.extend(["-t", str(MAX_DURATION_SEC)])

    if has_audio:
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])

    cmd.extend(
        [
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "main",
            "-level",
            "3.1",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "fast",
            "-crf",
            str(crf),
            "-maxrate",
            maxrate,
            "-bufsize",
            bufsize,
            "-c:a",
            "aac",
            "-b:a",
            "96k" if has_audio else "64k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-map_metadata",
            "-1",
        ]
    )

    if not has_audio:
        cmd.append("-shortest")

    cmd.append(str(output_path))
    return cmd


async def convert_to_circle(
    input_path: str | Path,
    output_dir: str | Path = Path("./tmp"),
) -> ProcessedVideo:
    """
    Конвертирует обычное видео в формат Telegram Video Note (кружочек).
    Возвращает ProcessedVideo с путём, размером (length) и длительностью (duration).
    """
    in_path = Path(input_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"circle_{uuid.uuid4().hex}.mp4"

    ffmpeg_exe = get_ffmpeg_exe()

    async with _CONVERSION_SEMAPHORE:
        info = await probe_media(in_path, ffmpeg_exe=ffmpeg_exe)
        if not info.has_video:
            raise ValueError("В файле не найдена видеодорожка.")

        trimmed = bool(info.duration and info.duration > 60.0)

        try:
            cmd = _build_ffmpeg_cmd(
                ffmpeg_exe=ffmpeg_exe,
                input_path=in_path,
                output_path=out_path,
                has_audio=info.has_audio,
            )
            returncode, stderr = await _run_subprocess(cmd)
            if returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                logger.error("FFmpeg error (code %s):\n%s", returncode, stderr[-1500:])
                raise RuntimeError("Не удалось обработать видео через FFmpeg.")

            # Запасной проход с меньшим битрейтом, если файл вдруг превысил 12 МБ
            if out_path.stat().st_size > MAX_OUTPUT_SIZE_BYTES:
                logger.warning(
                    "Выходной файл слишком большой (%d байт), пережимаю с меньшим битрейтом",
                    out_path.stat().st_size,
                )
                cmd_small = _build_ffmpeg_cmd(
                    ffmpeg_exe=ffmpeg_exe,
                    input_path=in_path,
                    output_path=out_path,
                    has_audio=info.has_audio,
                    crf=28,
                    maxrate="700k",
                    bufsize="1400k",
                )
                returncode, stderr = await _run_subprocess(cmd_small)
                if returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                    logger.error("FFmpeg fallback error (code %s):\n%s", returncode, stderr[-1500:])
                    raise RuntimeError("Не удалось сжать видео до допустимого размера кружочка.")

            out_info = await probe_media(out_path, ffmpeg_exe=ffmpeg_exe)
            raw_duration = out_info.duration if out_info.duration is not None else (info.duration or 1.0)
            duration_int = max(1, min(60, int(round(raw_duration))))

            return ProcessedVideo(
                path=out_path,
                length=CIRCLE_SIZE,
                duration=duration_int,
                trimmed=trimmed,
            )
        except Exception:
            out_path.unlink(missing_ok=True)
            raise
