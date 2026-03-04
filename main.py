# menu_bot_py37.py
# Python 3.7 + python-telegram-bot==13.15
import os
import logging
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image, UnidentifiedImageError
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Updater,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    Filters,
    CallbackContext,
)

# ---------- CONFIG ----------
BOT_TOKEN = "token"
SAVE_DIR = Path("C:\\inetpub\\wwwroot\\menu\\image")
TMP_DIR = Path("tmp_pages")
MAX_BYTES = 50 * 1024 * 1024  # лимит размера загружаемых файлов
MAX_DIM = 4000                # ограничение для отправки фото в Telegram
PDF_TARGET_LONG = 1920        # длинная сторона при рендере PDF

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан. Установите переменную окружения BOT_TOKEN.")

SAVE_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------- Кнопки типов меню ----------
MENU_BUTTONS = {
    "Льготное НШ": "sch-lg-1",
    "Льготное НШ 2 стр.": "sch-lg-2",
    "Льготное СШ": "sch-lg-1-2",
    "Льготное СШ 2 стр.": "sch-lg-2-2",
    "Платное НШ": "sch-pl-1",
    "Платное НШ 2 стр.": "sch-pl-1-2",
    "Платное СШ": "sch-pl-2",
    "Платное СШ 2 стр.": "sch-pl-2-2",
    "ДС": "dou-1",
    "ДС 2": "dou-2",
}

def cleanup_tmp_dir(tmp_dir: Path):
    """
    Удаляет файлы в tmp_dir. Совместимо с Python 3.7.
    """
    try:
        for f in tmp_dir.iterdir():
            if f.is_file():
                try:
                    f.unlink()
                except FileNotFoundError:
                    # файл уже удалён — игнорируем
                    pass
                except Exception:
                    logger.exception("Ошибка при удалении временного файла: %s", f)
    except Exception:
        logger.exception("Ошибка при обходе TMP_DIR: %s", tmp_dir)


def build_type_keyboard():
    kb = [[InlineKeyboardButton(text, callback_data="type:%s" % code)]
          for text, code in MENU_BUTTONS.items()]
    kb.append([
        InlineKeyboardButton("Повернуть 180°", callback_data="rotate"),
        InlineKeyboardButton("Пропустить", callback_data="skip"),
    ])
    return InlineKeyboardMarkup(kb)

def build_date_keyboard():
    kb = []
    for i in range(5):
        d = datetime.now().date() + timedelta(days=i)
        kb.append([InlineKeyboardButton(d.strftime("%d.%m.%Y"), callback_data="date:%s" % d.isoformat())])
    return InlineKeyboardMarkup(kb)

# ---------- Утилиты изображений ----------
def prepare_for_telegram(src_path):
    """
    Нормализует изображение для отправки в Telegram: RGB JPEG, max MAX_DIM, quality 85.
    Возвращает путь к временному файлу (удалите после отправки).
    """
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".jpg", dir=str(TMP_DIR))
    os.close(tmp_fd)
    try:
        with Image.open(src_path) as im:
            im = im.convert("RGB")
            im.thumbnail((MAX_DIM, MAX_DIM), Image.LANCZOS)
            im.save(tmp_name, format="JPEG", quality=85, optimize=True)
    except UnidentifiedImageError:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise
    return tmp_name

def render_pdf_page_to_jpg(page, out_path):
    """
    Рендерит страницу PDF в JPEG с длинной стороной около PDF_TARGET_LONG.
    """
    rect = page.rect
    long_side = max(rect.width, rect.height)
    scale = max(PDF_TARGET_LONG / long_side, 0.1)
    mat = fitz.Matrix(scale, scale)
    pix = page.get_pixmap(matrix=mat, alpha=False)
    pix.save(str(out_path), output="jpg")

# ---------- Состояние (context.user_data) ----------
# pending_pages: список путей к страницам/файлам
# pending_index: текущая страница (int)
# selected_date: ISO дата (str)
# stage: 'await_date' после получения файла -> 'await_type' после выбора даты

# ---------- Handlers ----------
def start(update: Update, context: CallbackContext):
    update.message.reply_text(
        "Отправьте фото/файл JPG или PDF. Потом я спрошу дату и тип меню."
    )

def cancel(update: Update, context: CallbackContext):
    context.user_data.clear()
    update.message.reply_text("Операция отменена. Отправьте файл, чтобы начать заново.")

def file_received(update: Update, context: CallbackContext):
    msg = update.message

    # Фото
    if msg.photo:
        photo = msg.photo[-1]
        if photo.file_size and photo.file_size > MAX_BYTES:
            msg.reply_text("Файл слишком большой.")
            return
        file_obj = photo.get_file()
        tmp_path = TMP_DIR / ("%s.jpg" % photo.file_unique_id)
        file_obj.download(str(tmp_path))
        context.user_data["pending_pages"] = [str(tmp_path)]
        context.user_data["pending_index"] = 0
        context.user_data["stage"] = "await_date"
        msg.reply_text("Файл получен. Выберите дату (сегодня и 4 дня вперёд):", reply_markup=build_date_keyboard())
        return

    # Документы
    if msg.document:
        doc = msg.document
        if doc.file_size and doc.file_size > MAX_BYTES:
            msg.reply_text("Файл слишком большой.")
            return
        file_obj = doc.get_file()
        is_pdf = (doc.mime_type == "application/pdf") or (doc.file_name and doc.file_name.lower().endswith(".pdf"))

        if is_pdf:
            tmp_pdf = TMP_DIR / ("%s.pdf" % doc.file_unique_id)
            file_obj.download(str(tmp_pdf))
            pages = []
            try:
                doc_pdf = fitz.open(str(tmp_pdf))
                for pno in range(len(doc_pdf)):
                    page = doc_pdf.load_page(pno)
                    img_path = TMP_DIR / ("%s_page_%d.jpg" % (doc.file_unique_id, pno+1))
                    render_pdf_page_to_jpg(page, img_path)
                    pages.append(str(img_path))
                doc_pdf.close()
            except Exception as e:
                logger.exception("Ошибка конвертации PDF: %s", e)
                msg.reply_text("Не удалось конвертировать PDF.")
                try:
                    if tmp_pdf.is_file():
                        tmp_pdf.unlink(missing_ok=True)
                except Exception:
                    pass
                return

            try:
                if tmp_pdf.is_file():
                    tmp_pdf.unlink(missing_ok=True)
            except Exception:
                pass

            if not pages:
                msg.reply_text("PDF пустой или страницы не извлечены.")
                return

            context.user_data["pending_pages"] = pages
            context.user_data["pending_index"] = 0
            context.user_data["stage"] = "await_date"
            msg.reply_text("PDF получен. Выберите дату (сегодня и 4 дня вперёд):", reply_markup=build_date_keyboard())
            return
        else:
            # Не-PDF (например, jpg/png, присланный как документ)
            tmp_path = TMP_DIR / (doc.file_name or ("%s" % doc.file_unique_id))
            file_obj.download(str(tmp_path))
            context.user_data["pending_pages"] = [str(tmp_path)]
            context.user_data["pending_index"] = 0
            context.user_data["stage"] = "await_date"
            msg.reply_text("Файл получен. Выберите дату (сегодня и 4 дня вперёд):", reply_markup=build_date_keyboard())
            return

    msg.reply_text("Отправьте фото или файл (PDF поддерживается).")

def callback_date(update: Update, context: CallbackContext):
    query = update.callback_query
    query.answer()
    data = query.data
    if not data.startswith("date:"):
        return

    pending = context.user_data.get("pending_pages")
    if not pending:
        query.message.reply_text("Сначала отправьте фото или файл.")
        return

    iso = data.split(":", 1)[1]
    context.user_data["selected_date"] = iso
    context.user_data["stage"] = "await_type"

    idx = context.user_data.get("pending_index", 0)
    current = pending[idx]

    # Показать текущую страницу с кнопками типов меню
    try:
        norm = prepare_for_telegram(current)
        with open(norm, "rb") as f:
            query.message.reply_photo(
                photo=f,
                caption="Страница %d из %d. Выберите тип меню:" % (idx+1, len(pending)),
                reply_markup=build_type_keyboard()
            )
        os.remove(norm)
    except Exception as e:
        logger.debug("normalize current page failed: %s", e)
        with open(current, "rb") as f:
            query.message.reply_photo(
                photo=f,
                caption="Страница %d из %d. Выберите тип меню:" % (idx+1, len(pending)),
                reply_markup=build_type_keyboard()
            )

    # Подтверждение даты отдельным сообщением
    try:
        human_date = datetime.fromisoformat(iso).strftime("%d.%м.%Y")
    except Exception:
        human_date = iso
    query.message.reply_text("Дата выбрана: %s" % human_date)

def callback_rotate(update: Update, context: CallbackContext):
    query = update.callback_query
    query.answer()
    pending = context.user_data.get("pending_pages")
    idx = context.user_data.get("pending_index")
    stage = context.user_data.get("stage")

    if stage != "await_type":
        query.message.reply_text("Сначала выберите дату.")
        return
    if not pending or idx is None:
        query.message.reply_text("Нет страниц для поворота.")
        return

    page_path = Path(pending[idx])
    if not page_path.exists():
        query.message.reply_text("Файл страницы не найден.")
        return

    try:
        with Image.open(page_path) as im:
            rotated = im.rotate(180, expand=True)
            rotated.save(page_path)
    except Exception as e:
        logger.exception("Ошибка при повороте: %s", e)
        query.message.reply_text("Не удалось повернуть изображение.")
        return

    # Отправляем обновлённое изображение новым сообщением
    try:
        norm = prepare_for_telegram(str(page_path))
        with open(norm, "rb") as f:
            query.message.reply_photo(
                photo=f,
                caption="После поворота. Выберите тип меню:",
                reply_markup=build_type_keyboard()
            )
        os.remove(norm)
    except Exception as e:
        logger.debug("normalize rotated page failed: %s", e)
        with open(str(page_path), "rb") as f:
            query.message.reply_photo(
                photo=f,
                caption="После поворота. Выберите тип меню:",
                reply_markup=build_type_keyboard()
            )

def callback_type(update: Update, context: CallbackContext):
    query = update.callback_query
    query.answer()
    if not query.data.startswith("type:"):
        return

    code = query.data.split(":", 1)[1]
    pending = context.user_data.get("pending_pages")
    idx = context.user_data.get("pending_index")
    iso_date = context.user_data.get("selected_date")
    stage = context.user_data.get("stage")

    if stage != "await_type":
        query.message.reply_text("Сначала выберите дату.")
        return
    if not pending or idx is None or not iso_date:
        query.message.reply_text("Нет страниц. Сначала отправьте файл и выберите дату.")
        return

    page_path = Path(pending[idx])
    if not page_path.exists():
        query.message.reply_text("Файл страницы не найден.")
        return

    # Формируем имя и перезаписываем файл
    try:
        date_obj = datetime.fromisoformat(iso_date).date()
        date_str = date_obj.strftime("%d%m%Y")
    except Exception:
        date_str = iso_date.replace("-", "")

    target = SAVE_DIR / ("%s-%s.jpg" % (code, date_str))

    try:
        with Image.open(page_path) as im:
            im = im.convert("RGB")
            im.save(target, format="JPEG", quality=90, optimize=True)
    except Exception as e:
        logger.debug("Pillow save failed, copying as-is: %s", e)
        try:
            page_path.replace(target)  # перезапишет существующий файл
        except Exception as e2:
            logger.exception("Ошибка сохранения файла: %s", e2)
            query.message.reply_text("Ошибка при сохранении файла.")
            return

    query.message.reply_text("Сохранено как %s" % target.name)

    # Переход к следующей странице
    total = len(pending)
    next_idx = idx + 1
    if next_idx < total:
        context.user_data["pending_index"] = next_idx
        next_img = pending[next_idx]
        try:
            norm = prepare_for_telegram(next_img)
            with open(norm, "rb") as f:
                context.bot.send_photo(
                    chat_id=query.message.chat_id,
                    photo=f,
                    caption="Страница %d из %d. Выберите тип меню:" % (next_idx+1, total),
                    reply_markup=build_type_keyboard()
                )
            os.remove(norm)
        except Exception as e:
            logger.debug("normalize next page failed: %s", e)
            try:
                with open(next_img, "rb") as f:
                    context.bot.send_photo(
                        chat_id=query.message.chat_id,
                        photo=f,
                        caption="Страница %d из %d. Выберите тип меню:" % (next_idx+1, total),
                        reply_markup=build_type_keyboard()
                    )
            except Exception as e2:
                logger.exception("Не удалось отправить следующую страницу: %s", e2)
                context.bot.send_message(
                    chat_id=query.message.chat_id,
                    text="Страница %d из %d. Выберите тип меню:" % (next_idx+1, total),
                    reply_markup=build_type_keyboard()
                )
    else:
        # Завершение
        context.user_data.clear()
        context.bot.send_message(
            chat_id=query.message.chat_id,
            text="Все страницы обработаны. Последний файл: %s" % target.name
        )
        # Очистка временных файлов
        try:
            cleanup_tmp_dir(TMP_DIR)
        except Exception as e:
            logger.exception("Ошибка очистки TMP_DIR: %s", e)

def callback_skip(update: Update, context: CallbackContext):
    query = update.callback_query
    query.answer()
    pending = context.user_data.get("pending_pages")
    idx = context.user_data.get("pending_index")
    stage = context.user_data.get("stage")
    if stage != "await_type":
        query.message.reply_text("Сначала выберите дату.")
        return
    if not pending or idx is None:
        query.message.reply_text("Нет страниц.")
        return

    total = len(pending)
    next_idx = idx + 1
    query.message.reply_text("Страница %d пропущена." % (idx+1))
    if next_idx < total:
        context.user_data["pending_index"] = next_idx
        next_img = pending[next_idx]
        try:
            norm = prepare_for_telegram(next_img)
            with open(norm, "rb") as f:
                context.bot.send_photo(
                    chat_id=query.message.chat_id,
                    photo=f,
                    caption="Страница %d из %d. Выберите тип меню:" % (next_idx+1, total),
                    reply_markup=build_type_keyboard()
                )
            os.remove(norm)
        except Exception:
            context.bot.send_message(
                chat_id=query.message.chat_id,
                text="Страница %d из %d. Выберите тип меню:" % (next_idx+1, total),
                reply_markup=build_type_keyboard()
            )
    else:
        context.user_data.clear()
        context.bot.send_message(chat_id=query.message.chat_id, text="Все страницы обработаны (некоторые могли быть пропущены).")

def unknown(update: Update, context: CallbackContext):
    update.message.reply_text("Отправьте фото/файл (PDF поддерживается). Затем выберите дату и тип меню.")

# ---------- Main ----------
def main():
    updater = Updater(BOT_TOKEN, use_context=True)
    dp = updater.dispatcher

    dp.add_handler(CommandHandler("start", start))
    dp.add_handler(CommandHandler("cancel", cancel))

    # Порядок: сначала файл, затем дата, затем тип/действия
    dp.add_handler(MessageHandler(Filters.photo | Filters.document, file_received))
    dp.add_handler(CallbackQueryHandler(callback_date, pattern=r"^date:"))
    dp.add_handler(CallbackQueryHandler(callback_type, pattern=r"^type:"))
    dp.add_handler(CallbackQueryHandler(callback_rotate, pattern=r"^rotate$"))
    dp.add_handler(CallbackQueryHandler(callback_skip, pattern=r"^skip$"))

    dp.add_handler(MessageHandler(Filters.all, unknown))

    logger.info("Bot started (polling).")
    updater.start_polling()
    updater.idle()

if __name__ == "__main__":
    main()
