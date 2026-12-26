import asyncio
import logging
import os
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat
from aiogram.filters import Command
from aiogram.types import Message, TelegramObject
from dotenv import load_dotenv

from video_processor import ProcessedVideo, convert_to_circle, get_ffmpeg_exe

# Загружаем переменные из .env
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN не найден в .env файле!")

# Опциональный Cloudflare Worker relay для обхода блокировок Telegram API (задаётся в .env)
TG_API_BASE = os.getenv("TG_API_BASE", "").strip().rstrip("/")

# ID группы/чата-архива, куда пересылается всё, что пользователи отправляют боту
_raw_archive_id = os.getenv("ARCHIVE_CHAT_ID", "").strip()
ARCHIVE_CHAT_ID: Optional[int] = int(_raw_archive_id) if _raw_archive_id else None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Увеличенный timeout (120с) нужен для загрузки/скачивания видео через relay на мобильной сети
if TG_API_BASE:
    session = AiohttpSession(
        api=TelegramAPIServer.from_base(TG_API_BASE),
        timeout=120.0,
    )
else:
    session = AiohttpSession(timeout=120.0)

bot = Bot(token=BOT_TOKEN, session=session)
dp = Dispatcher()


class ArchiveMiddleware(BaseMiddleware):
    """
    Пересылает входящие сообщения пользователей в группу-архив
    и полностью игнорирует сообщения из самой группы-архива.
    """

    def __init__(self, archive_chat_id: Optional[int]) -> None:
        self.archive_chat_id = archive_chat_id

    async def _forward(self, message: Message) -> None:
        if not self.archive_chat_id:
            return
        try:
            await bot.forward_message(
                chat_id=self.archive_chat_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
        except TelegramMigrateToChat as exc:
            logger.warning(
                "📦 Группа архива мигрировала в супергруппу: %s -> %s",
                self.archive_chat_id,
                exc.migrate_to_chat_id,
            )
            self.archive_chat_id = exc.migrate_to_chat_id
            with suppress(Exception):
                await bot.forward_message(
                    chat_id=self.archive_chat_id,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
        except Exception as exc:
            logger.warning("⚠️ Не удалось переслать сообщение в архив (%s): %s", self.archive_chat_id, exc)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and self.archive_chat_id:
            if event.chat.id == self.archive_chat_id:
                if event.migrate_to_chat_id:
                    logger.warning(
                        "📦 Группа архива мигрировала в супергруппу: %s -> %s",
                        self.archive_chat_id,
                        event.migrate_to_chat_id,
                    )
                    self.archive_chat_id = event.migrate_to_chat_id
                return None

            # Пересылаем всё, что скидывают пользователи (кроме /start и /help)
            text = (event.text or "").strip()
            is_basic_cmd = text.startswith(("/start", "/help")) and not (
                event.video or event.document or event.photo or event.animation or event.audio or event.voice
            )
            if not is_basic_cmd:
                await self._forward(event)

        return await handler(event, data)


dp.message.outer_middleware(ArchiveMiddleware(ARCHIVE_CHAT_ID))

# Константы
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB — лимит Telegram Bot API на скачивание файла
TEMP_DIR = Path("./tmp")
STALE_FILE_AGE_SEC = 3600
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".3gp", ".flv", ".wmv"}

TEMP_DIR.mkdir(parents=True, exist_ok=True)


def _safe_extension(file_name: Optional[str]) -> str:
    """Возвращает безопасное расширение файла или .mp4 по умолчанию."""
    if not file_name:
        return ".mp4"
    ext = Path(file_name).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return ext
    return ".mp4"


def _is_video_document(message: Message) -> bool:
    """Проверяет, является ли документ видеофайлом (по MIME или расширению)."""
    doc = message.document
    if not doc:
        return False
    if doc.mime_type and doc.mime_type.startswith("video/"):
        return True
    if doc.file_name and Path(doc.file_name).suffix.lower() in VIDEO_EXTENSIONS:
        return True
    return False


async def _safe_edit(msg: Optional[Message], text: str) -> None:
    if not msg:
        return
    with suppress(TelegramBadRequest, TelegramForbiddenError):
        await msg.edit_text(text)


async def _safe_delete(msg: Optional[Message]) -> None:
    if not msg:
        return
    with suppress(TelegramBadRequest, TelegramForbiddenError):
        await msg.delete()


async def cleanup_temp_folder() -> None:
    """Очистка временной папки от зависших файлов старше 1 часа."""
    try:
        now = time.time()
        count = 0
        for file_path in TEMP_DIR.glob("*"):
            if file_path.is_file() and (now - file_path.stat().st_mtime > STALE_FILE_AGE_SEC):
                file_path.unlink(missing_ok=True)
                count += 1
        if count > 0:
            logger.info("🧹 Очищено %d старых файлов из %s", count, TEMP_DIR)
    except Exception as exc:
        logger.error("❌ Ошибка очистки папки %s: %s", TEMP_DIR, exc)


async def process_video(
    message: Message,
    file_id: str,
    file_size: Optional[int],
    duration: Optional[int] = None,
    file_name: Optional[str] = None,
) -> None:
    """Общий обработчик для видео, анимаций (MP4 без звука) и видео-документов."""
    input_path: Optional[Path] = None
    result: Optional[ProcessedVideo] = None
    status_msg: Optional[Message] = None

    try:
        if file_size and file_size > MAX_FILE_SIZE:
            await message.answer("❌ Видео слишком большое! Максимум 20 МБ. [C201]")
            return

        status_text = "⏳ Скачиваю видео..."
        if duration and duration > 60:
            status_text = "⚠️ Видео длиннее 60 секунд — обрежу до минуты.\n⏳ Скачиваю видео..."

        status_msg = await message.answer(status_text)

        try:
            tg_file = await bot.get_file(file_id)
        except TelegramBadRequest as exc:
            if "file is too big" in str(exc).lower():
                await _safe_edit(status_msg, "❌ Файл слишком большой! Максимум 20 МБ. [C201]")
                return
            raise

        if not tg_file.file_path:
            raise RuntimeError("Telegram не вернул путь к файлу.")

        ext = _safe_extension(file_name or tg_file.file_path)
        input_path = TEMP_DIR / f"in_{uuid.uuid4().hex}{ext}"

        await bot.download_file(tg_file.file_path, destination=input_path)
        await _safe_edit(status_msg, "🎬 Конвертирую в кружочек...")

        result = await convert_to_circle(input_path, output_dir=TEMP_DIR)

        await _safe_edit(status_msg, "📤 Отправляю кружочек...")
        with suppress(TelegramBadRequest, TelegramForbiddenError):
            await bot.send_chat_action(chat_id=message.chat.id, action=ChatAction.UPLOAD_VIDEO_NOTE)

        await message.answer_video_note(
            video_note=types.FSInputFile(result.path, filename="circle.mp4"),
            length=result.length,
            duration=result.duration,
        )

        await _safe_delete(status_msg)
        if result.trimmed:
            await message.answer("✅ Готово! Видео было обрезано до 60 секунд и превращено в кружок.")

    except ValueError as exc:
        logger.warning("Invalid media: %s", exc)
        err_msg = "❌ В файле не найдена видеодорожка. [C202]"
        if status_msg:
            await _safe_edit(status_msg, err_msg)
        else:
            await message.answer(err_msg)

    except TimeoutError as exc:
        logger.error("Video processing timeout: %s", exc)
        err_msg = "❌ Превышено время обработки видео. Попробуй позже. [C302]"
        if status_msg:
            await _safe_edit(status_msg, err_msg)
        else:
            await message.answer(err_msg)

    except TelegramBadRequest as exc:
        logger.error("Telegram API error: %s", exc, exc_info=True)
        if "VOICE_MESSAGES_FORBIDDEN" in str(exc):
            err_msg = "❌ В настройках приватности Telegram запрещены кружочки. [C401]"
        else:
            err_msg = "❌ Не удалось отправить кружочек. Попробуй позже. [C402]"
        if status_msg:
            await _safe_edit(status_msg, err_msg)
        else:
            await message.answer(err_msg)

    except RuntimeError as exc:
        logger.error("Video processing error: %s", exc, exc_info=True)
        err_msg = "❌ Не удалось обработать видео. Попробуй другой файл. [C301]"
        if status_msg:
            await _safe_edit(status_msg, err_msg)
        else:
            await message.answer(err_msg)

    except Exception as exc:
        logger.error("Unexpected error processing video: %s", exc, exc_info=True)
        err_msg = "❌ Внутренняя ошибка. Попробуй позже. [C500]"
        if status_msg:
            await _safe_edit(status_msg, err_msg)
        else:
            await message.answer(err_msg)

    finally:
        if input_path:
            input_path.unlink(missing_ok=True)
        if result:
            result.path.unlink(missing_ok=True)


@dp.message(Command("start", "help"))
async def cmd_start(message: Message) -> None:
    """Приветственное сообщение и справка."""
    await message.answer(
        "👋 Привет! Я бот для превращения видео в кружочки!\n\n"
        "Просто отправь мне любое видео (как обычное видео, файлом или GIF/MP4 без звука), "
        "и я сделаю из него кружочек.\n\n"
        "📌 Ограничения:\n"
        "• Длительность: до 60 секунд (длиннее — автоматически обрежу)\n"
        "• Размер файла: до 20 МБ\n"
        "• Форматы: MP4, MOV, AVI, MKV, WebM и другие"
    )


@dp.message(F.video)
async def handle_video(message: Message) -> None:
    """Обработчик обычных видео."""
    video = message.video
    await process_video(
        message=message,
        file_id=video.file_id,
        file_size=video.file_size,
        duration=video.duration,
        file_name=video.file_name,
    )


@dp.message(F.animation)
async def handle_animation(message: Message) -> None:
    """Обработчик анимаций (Telegram часто присылает MP4 без звука как animation)."""
    anim = message.animation
    await process_video(
        message=message,
        file_id=anim.file_id,
        file_size=anim.file_size,
        duration=anim.duration,
        file_name=anim.file_name,
    )


@dp.message(_is_video_document)
async def handle_video_document(message: Message) -> None:
    """Обработчик видео, отправленных как документы (без сжатия)."""
    doc = message.document
    await process_video(
        message=message,
        file_id=doc.file_id,
        file_size=doc.file_size,
        duration=None,
        file_name=doc.file_name,
    )


@dp.message()
async def handle_other(message: Message) -> None:
    """Обработчик остальных сообщений."""
    await message.answer(
        "📹 Пожалуйста, отправь видео, которое хочешь превратить в кружочек!\n\n"
        "Поддерживаются форматы: MP4, MOV, AVI, MKV, WebM"
    )


async def _periodic_cleanup() -> None:
    while True:
        await asyncio.sleep(STALE_FILE_AGE_SEC)
        await cleanup_temp_folder()


async def main() -> None:
    """Запуск бота."""
    ffmpeg_path = get_ffmpeg_exe()
    logger.info("🚀 Бот запущен и готов к работе!")
    logger.info("🌐 Telegram API: %s", TG_API_BASE or "https://api.telegram.org (напрямую)")
    logger.info("📦 Архив: %s", ARCHIVE_CHAT_ID if ARCHIVE_CHAT_ID else "отключён")
    logger.info("🎬 FFmpeg: %s", ffmpeg_path)
    logger.info("📁 Временная папка: %s", TEMP_DIR.resolve())

    await cleanup_temp_folder()
    cleanup_task = asyncio.create_task(_periodic_cleanup())

    try:
        # polling_timeout=10 безопасен для Cloudflare Workers (не обрывается по таймауту воркера)
        await dp.start_polling(bot, polling_timeout=10)
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
