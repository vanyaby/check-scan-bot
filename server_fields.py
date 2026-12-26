"""Small OCR-specific repairs. The same receipt parser validates both platforms."""
import re
from collections import Counter

from receipt_fields import (FIELD, LABELS, RUBLE, Receipt, parse_receipt, receipt_money,
                            sber_ocr_layout, sber_ocr_matches_amount, yoomoney_transfer_header)


ORDER = re.compile(r"плат[её]жное поручение", re.I)
ORDER_AMOUNT = re.compile(r"\bсумма\s+(\d{1,3}(?: \d{3}){1,2}|\d{1,9})[-=](\d{2})$", re.I)
ORDER_WORDS = re.compile(r"\bсумма\s+([а-яё ]+)\s+рубл(?:ь|я|ей)\s+(\d{2})\s+копе[йе](?:ка|ки|к)$", re.I)


def ruble_words(number):
    """Canonical spelling for matching the words and digits on a payment order."""
    if not 0 < number < 10**9:
        return None
    small = ("ноль один два три четыре пять шесть семь восемь девять десять одиннадцать "
             "двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать "
             "восемнадцать девятнадцать").split()
    tens = "двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто".split()
    hundreds = "сто двести триста четыреста пятьсот шестьсот семьсот восемьсот девятьсот".split()
    words = []
    for scale, forms in ((10**6, ("миллион", "миллиона", "миллионов")),
                         (1000, ("тысяча", "тысячи", "тысяч")), (1, None)):
        group, number = divmod(number, scale)
        if not group:
            continue
        if group >= 100:
            words.append(hundreds[group // 100 - 1])
        rest = group % 100
        if rest >= 20:
            words.append(tens[rest // 10 - 2])
            rest %= 10
        if rest:
            if scale == 1000 and rest in (1, 2):
                words.append("одна" if rest == 1 else "две")
            else:
                words.append(small[rest])
        if forms:
            words.append(forms[0] if rest == 1 else forms[1] if 2 <= rest <= 4 else forms[2])
    return " ".join(words)


def order_value(lines):
    if not any(ORDER.search(line) for line in lines):
        return None
    digits = [m for line in lines if (m := ORDER_AMOUNT.search(line))]
    words = [m for line in lines if (m := ORDER_WORDS.search(line))]
    if len(digits) != 1 or len(words) != 1:
        return None
    rubles = int(digits[0][1].replace(" ", ""))
    if words[0][1].lower() == ruble_words(rubles) and words[0][2] == digits[0][2]:
        return rubles * 100 + int(digits[0][2])
    return None


def yandex_table(lines):
    return any(re.search(r"Банк отправителя Яндекс Банк", s, re.I) for s in lines) or (
        any("Внутрибанковский перевод" in s for s in lines)
        and any(s.endswith("Яндекс Банк") for s in lines))


def yandex_glyph_agrees(lines, amount):
    # A fused ₽ can replace a final zero or follow both decimal digits.
    # Require the second reading to retain the entire integer and zero kopecks.
    if amount % 100 or not yandex_table(lines):
        return False
    values = [m[1] for s in lines if (m := re.fullmatch(r"Сумма операции ([\d ,]+)", s, re.I))]
    if len(values) != 1:
        return False
    rubles = amount // 100
    raw = values[0].replace(" ", "")
    return raw in {f"{rubles},02", f"{rubles}002", f"{rubles:,},008"}


def normalize(lines):
    if any(ORDER.search(s) for s in lines):
        # A table border and Latin lookalikes in the amount in words.
        lines = [re.sub(r"^Сумма Cro ", "Сумма Сто ", s.replace("Сумма | ", "Сумма ", 1))
                 for s in lines]
    wallet = (lines and re.fullmatch(r"[ (]*кошел[её]к", lines[0], re.I)
              and any(re.match("Квитанция №", s, re.I) for s in lines)
              and any(re.match("Вид операции Перевод по ", s, re.I) for s in lines))
    alfa = any(re.search(r"альфа-банк|alfabank\.ru", s, re.I) for s in lines)
    report = any(s.casefold() == "отчет об операции" for s in lines)
    sbp = any("исходящий перевод" in s.casefold() for s in lines)
    yandex = yandex_table(lines)
    raiff = any("райффайзен" in s.lower() for s in lines[:5]) and any(
        "подтверждаем, что перевод был исполнен" in s.lower() for s in lines)
    order = order_value(lines)
    out = []
    for i, line in enumerate(lines):
        if wallet and i == 0:
            line = "wb кошелёк"
        line = re.sub(r"^Сумма, He включая комиссию", "Сумма, не включая комиссию", line)
        if wallet and i == 1:
            line = re.sub(r"^(\d{1,3}) [ОO]{3}\s*[РP₽]$", r"\1 000 ₽", line)
        if order and ORDER_AMOUNT.search(line):
            line = f"Сумма {order // 100}-{order % 100:02d}"
        line = re.sub(r"^Сумма суч[её]том комиссии", "Сумма с учётом комиссии", line, flags=re.I)
        line = re.sub(r"^«Ю\s*Ман\s*и»$", "«ЮМани»", line, flags=re.I)
        if alfa:
            line = re.sub(r"(?<=\d) КУК$", " RUR", line)
        if report:
            line = re.sub(r"^['`|](?=Сумма/валюта)", "", line)
            if line.startswith("Сумма/валюта операции") and "рубл" in line:
                line = re.sub(r"(?<=\d) ВО[ВК] (?=\()", " RUB ", line)
        if yandex:
            line = re.sub(r"^Komuccua\b", "Комиссия", line, flags=re.I)
            if line == "Комиссия =" or (line == "=" and out and out[-1] == "Комиссия"):
                line = line.replace("=", "—")
        if raiff:
            line = re.sub(r"^((?:Сумма перевода|Комиссия) \d[\d ]*,\d{2})\s*[?2]$", r"\1 ₽", line)
        if sbp or yandex:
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
    order = order_value(lines)
    if order:
        values.add(order)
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


def retry_mode(lines, wallet):
    if wallet or ("Сумма" in lines and "Сумма с комиссией" in lines):
        return "--sparse"
    text = "\n".join(lines)
    if (ORDER.search(text) or "ПОРУЧЕНИЕ ДЛЯ" in text or "СПРАВКА" in text or "через СБП\nИсполнен" in text
            or re.search(r"Комиссия [\d., ]+ ВОВ\b", text)):
        return "--table"
    if (yandex_table(lines) and "Внутрибанковский перевод" not in text
            or any(s.startswith("Итого ") for s in lines) or re.search(r"\d В[ИО]В\b", text)
            or "Сумма итого" in text or re.search(r"^Комиссия (?:\d+\.\d{3}|\d+ 2)$", text, re.M)):
        return "--detail"
    if "Квитанция о переводе" in text or any(FIELD.fullmatch(s) for s in lines):
        return "--zoom"
    return None


def recover_total(lines, other):
    # In some SBP forms the normal pass reads the total and the enlarged pass
    # reads the principal. Only reuse the total when the same digits survived.
    totals = [m for s in lines if (m := re.fullmatch(r"(Сумма итого |Итого )(\d[\d ]*)\s*[РP₽]", s))]
    if len(totals) != 1:
        return other
    label, digits = totals[0].groups()
    digits = digits.replace(" ", "")
    return [totals[0][0] if s.startswith(label)
            and s.removeprefix(label).replace(" ", "") in {digits + "2", digits + "?"}
            else s for s in other]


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
    mode = retry_mode(lines, wallet)
    if not mode:
        return manual
    # Contrast enhancement may erase small currency symbols or recover them.
    # Try both scales only if the detailed pass did not read an amount.
    modes = (mode, "--zoom") if mode == "--detail" else (mode,)
    number = first.number
    required = field_counts(lines)
    readings = [visible]
    for option in modes:
        other = recover_total(lines, normalize(retry(option)))
        second = parse_receipt(other)
        if second.blocked:
            return second
        if number and second.number and number != second.number:
            return manual
        number = number or second.number
        if second.amount is not None:
            break
        required |= field_counts(other)
        readings.append(marked_values(other))
    if second.amount is None or second.amount not in marked_values(other):
        return manual
    # Do not let a second pass bypass a visible fee, total or conflicting amounts.
    if (wallet and yoomoney_transfer_header(other) != second.amount
            and any(re.search("комисси|итого|всего|к списанию", s, re.I) for s in lines)):
        return manual
    if required - field_counts(other):
        return manual
    if any(values and second.amount not in values for values in readings):
        return manual
    if sber_ocr_layout(lines) and not sber_ocr_matches_amount(lines, second.amount):
        return manual
    if (first.amount is not None and first.amount != second.amount
            and not yandex_glyph_agrees(lines, second.amount)):
        return manual
    second.number = number
    return second
