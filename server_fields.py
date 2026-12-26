"""Small OCR-specific repairs. The same receipt parser validates both platforms."""
import re
from collections import Counter

from receipt_fields import (FIELD, LABELS, RUBLE, Receipt, parse_receipt, receipt_money,
                            sber_ocr_layout, sber_ocr_matches_amount)


def normalize(lines):
    wallet = (lines and re.fullmatch(r"[ (]*кошел[её]к", lines[0], re.I)
              and any(re.match("Квитанция №", s, re.I) for s in lines)
              and any(re.match("Вид операции Перевод по ", s, re.I) for s in lines))
    alfa = any(re.search(r"альфа-банк|alfabank\.ru", s, re.I) for s in lines)
    report = any(s.casefold() == "отчет об операции" for s in lines)
    sbp = any("исходящий перевод" in s.casefold() for s in lines)
    out = []
    for i, line in enumerate(lines):
        if wallet and i == 0:
            line = "wb кошелёк"
        line = re.sub(r"^Сумма, He включая комиссию", "Сумма, не включая комиссию", line)
        if alfa:
            line = re.sub(r"(?<=\d) КУК$", " RUR", line)
        if report:
            line = re.sub(r"^['`|](?=Сумма/валюта)", "", line)
            if line.startswith("Сумма/валюта операции") and "рубл" in line:
                line = re.sub(r"(?<=\d) ВО[ВК] (?=\()", " RUB ", line)
        if sbp:
            # The ruble glyph sometimes follows the two decimal places as '?' or '2'.
            line = re.sub(r"^(Сумма операции \d[\d ]*,\d{2})\s*[?2]\.?$", r"\1 ₽", line)
            if line == "Комиссия _":
                line = "Комиссия —"
        out.append(line)
    return out


def marked_values(lines):
    # A bare integer may have swallowed a ruble glyph (e.g. 5000 ₽ -> 50002).
    # Never accept it merely because it's a valid number.
    values = set()
    skip_value = False
    for line in lines:
        field = FIELD.fullmatch(line)
        if field and (field["fee"] or field["total"]):
            skip_value = not field.groups()[-1].strip()
            continue
        if skip_value:
            skip_value = False
            if not field:
                continue
        value = field.groups()[-1].strip() if field else line
        match = re.fullmatch(r"(\d[\d .,]*)\s*" + RUBLE + r"(?:\s*\(.*)?", value, re.I)
        if match:
            try:
                values.add(receipt_money(match[1]))
            except ValueError:
                pass
    return values


def field_counts(lines):
    return Counter(key for line in lines if (match := FIELD.fullmatch(line))
                   for key in LABELS if match[key])


def server_receipt(lines, retry):
    lines = normalize(lines)
    first = parse_receipt(lines)
    visible = marked_values(lines)
    if first.blocked or first.amount in visible:
        return first
    manual = Receipt(number=first.number)
    if first.amount is None:
        manual.note = first.note
    # Sparse layout helps recover the oversized header skipped by single-block OCR.
    wallet = any("кошел" in line.casefold() for line in lines[:2])
    if not wallet and not any(FIELD.fullmatch(s) for s in lines):
        return manual
    other = normalize(retry("--sparse" if wallet else "--zoom"))
    second = parse_receipt(other)
    if second.blocked:
        return second
    if (second.amount is None or second.amount not in marked_values(other)
            or (first.number and second.number and first.number != second.number)):
        return manual
    # Do not let a second pass bypass a visible fee, total or conflicting amounts.
    if wallet and any(re.search("комисси|итого|всего|к списанию", s, re.I) for s in lines):
        return manual
    if field_counts(lines) - field_counts(other):
        return manual
    if visible and second.amount not in visible:
        return manual
    if sber_ocr_layout(lines) and not sber_ocr_matches_amount(lines, second.amount):
        return manual
    if first.amount is not None and first.amount != second.amount:
        return manual
    second.number = first.number or second.number
    return second
