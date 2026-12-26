"""Offline OCR worker. Input is a single Telegram image, output matches Vision boxes."""
import io
import json
from pathlib import Path
import sys

from PIL import Image, ImageOps
from tesserocr import PSM, PyTessBaseAPI

# BotHost also runs the checkout directly in a Python image without apt packages.
MODELS = Path(__file__).resolve().parent / "tessdata"
LANGUAGES = ("rus", "eng")
Image.MAX_IMAGE_PIXELS = 16_000_000


def engine():
    for lang in LANGUAGES:
        model = MODELS / f"{lang}.traineddata"
        if not model.is_file():
            raise RuntimeError(f"Нет файла {model}. Обнови проект из Git с папкой tessdata.")
    api = PyTessBaseAPI(path=str(MODELS), lang="+".join(LANGUAGES), psm=PSM.SINGLE_BLOCK)
    # Tesseract can silently start with only one language if a model is damaged.
    if not set(LANGUAGES).issubset(api.GetLoadedLanguages()):
        api.End()
        raise RuntimeError(f"Не все языковые модели загрузились из {MODELS}.")
    return api


def boxes(tsv, width, height):
    # Tesseract returns words. Keep large column gaps so a fee, date or stamp
    # next to an amount is not interpreted as part of the amount.
    cells = []
    for line in tsv.splitlines():
        fields = line.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5" or not fields[-1].strip():
            continue
        x, y, w, h = map(int, fields[6:10])
        key = fields[1:5]
        word = fields[-1].strip()
        if cells and cells[-1][0] == key and x - cells[-1][3] < max(width * .025, 1.4 * h):
            cell = cells[-1]
            cell[2] = min(cell[2], y)
            cell[3] = x + w
            cell[4] = max(cell[4], y + h)
            cell[5] += " " + word
        else:
            cells.append([key, x, y, x + w, y + h, word])
    return [dict(text=text, x=x / width, y=1 - (y + bottom) / (2 * height),
                 h=(bottom-y) / height) for _, x, y, _, bottom, text in cells]


def recognize(data, mode=""):
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as source:
        if source.width * source.height > Image.MAX_IMAGE_PIXELS:
            return []
        source.draft("L", (1500, 1500))
        page = ImageOps.exif_transpose(source.convert("L"))
    page.thumbnail((2400, 2400))
    if mode and mode != "--table":
        if mode != "--detail":
            page = ImageOps.autocontrast(page)
        limit = 3000 if mode == "--detail" else 2600
        scale = min(2, limit / max(page.size))
        page = page.resize(tuple(round(d * scale) for d in page.size), Image.Resampling.LANCZOS)
    with engine() as api:
        if mode in ("--sparse", "--table"):
            api.SetPageSegMode(PSM.SPARSE_TEXT)
        api.SetImage(page)
        return boxes(api.GetTSVText(0), *page.size)


if __name__ == "__main__":
    if "--check" in sys.argv:
        try:
            with engine():
                print(f"OCR готов (rus+eng). Модели загружены из {MODELS}.")
        except RuntimeError as error:
            raise SystemExit(f"Ошибка запуска OCR. {error}") from None
    else:
        json.dump(recognize(sys.stdin.buffer.read(), *sys.argv[1:]), sys.stdout)
