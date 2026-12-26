"""Conservative field matching for Russian transfer receipts, after OCR."""
from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Optional


def money(value):
    """Integer kopecks, with comma-grouped or space-grouped thousands."""
    s = re.sub(r"\s+", " ", value.strip())
    m = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d{1,3}(?: \d{3})+|\d+)(?:[.,](\d{1,2}))?", s)
    if not m or len(s) > 18:
        raise ValueError("Неверная сумма")
    result = int(re.sub("[ ,]", "", m[1])) * 100 + int((m[2] or "").ljust(2, "0"))
    if result > 10**15:
        raise ValueError("Слишком большая сумма")
    return result


def display(amount):
    rub, kop = divmod(abs(amount), 100)
    return ("-" if amount < 0 else "") + f"{rub:,}" + (f".{kop:02}" if kop else "")


@dataclass
class Receipt:
    amount: Optional[int] = None
    number: Optional[str] = None
    note: str = "Не удалось прочитать поле суммы."
    blocked: bool = False


LABELS = {
    "sber_amount": r"сколько",
    "credited": r"сумма зачисления",
    "net": r"сумма,?\s*(?:не (?:включая|оключая|вилючая) комиссию|без комиссии)",
    "fee": r"(?:сумма комиссии|комиссия)(?: ПСБ| за (?:перевод|плат[её]ж|операцию)| в валюте сч[её]та)?",
    "total": r"(?:сумма с (?:уч[её]том комиссии|комиссией)|общая сумма|сумма итого|итого(?: к списанию)?|сумма списания(?: со сч[её]та)?)",
    "transfer": r"сумма перевода",
    "operation": r"сумма(?:\s*/\s*валюта)? операции(?: в валюте сч[её]та(?: карты)?)?",
    "plain": r"сумма",
}
FIELD = re.compile(r"^(?:" + "|".join(f"(?P<{k}>{v})" for k,v in LABELS.items()) +
                   r")(?=\W|$)(?:\s*\((?:руб\.?|рублей|₽|rub)\))?\s*(?::|\.(?=\s|$))?\s*(.*)$", re.I)
RUBLE = r"(?:₽|[рpr]\.?|руб\.?|рублей|rub|rur)"
CASH = re.compile(r"(\d[\d .,]*?)(?:,?\s*" + RUBLE + r")?", re.I)
BLOCK = re.compile(r"(?:в\s*обработке|в процессе(?: обработки| исполнения)?|на обработке|на исполнении|обрабатывается|ожидает(?:\s+(?:исполнения|подтверждения|обработки))?|"
                   r"отклон[её]н[ао]?|отмен[её]н[ао]?|отказ(?:ано)?|не (?:исполнен[ао]?|выполнен[ао]?|провед[её]н[ао]?|успешн[ао])|"
                   r"неуспешн[ао]|ошибка(?: операции)?)", re.I)
STATUS_PREFIX = r"(?:(?:статус(?: (?:операции|перевода|платежа|исполнения))?|операция|перевод|плат[её]ж|заявка)\s*[:—-]?\s*)"


def receipt_row(cells):
    # A stamp beside a payment table can produce stray OCR text left of the label.
    starts = [i for i, cell in enumerate(cells) if FIELD.fullmatch(cell.strip())]
    if len(starts) == 1:
        cells = cells[starts[0]:]
    return " ".join(cells).strip()


COLUMN_HEADING = re.compile(r"(?:номер (?:телефона|сч[её]та|операции).*|банк (?:получателя|отправителя)|"
                            r"статус(?: операции| перевода)?|получатель|отправитель|сч[её]т списания|"
                            r"дата и время перевода|код авторизации)", re.I)
BANK_STAMP_LINE = re.compile(r'^(?:ООО\s*[«"]|БИК\s+\d|[КK][СC]\s+\d)', re.I)
ALFA_TITLE = re.compile(r"квитанция о переводе (?:по СБП|клиенту Альфа-Банка|с карты на карту)", re.I)
ALFA_SIGNATURE = re.compile(r"(?:АО\s*[«\"]\s*Альфа[- ]Банк\s*[»\"]|alfabank\.ru|"
                            r"^(?:[а-яё]{2}\s+)?[«\"]Альфа[- ]Банк[»\"]$)", re.I)


def alfa_field_rows(rows):
    """Find the two amount fields immediately below a verified Alfa title."""
    titles = [(i, box) for i, row in enumerate(rows[:8]) for box in row
              if ALFA_TITLE.fullmatch(box["text"])]
    if len(titles) != 1 or not any(ALFA_SIGNATURE.search(box["text"]) for row in rows for box in row):
        return {}
    index, title = titles[0]
    left = [(j, box) for j in range(index+1, min(index+7, len(rows))) for box in rows[j]
            if abs(box["x"] - title["x"]) <= .08]
    if len(left) < 4:
        return {}
    (j1, label), (j2, amount), (j3, fee_label), (j4, fee) = left[:4]
    # Each value follows a heading in the same column. A recognized heading with
    # a different meaning invalidates the layout even if the positions match.
    if not (j1 < j2 < j3 < j4 and j4 - j1 <= 4
            and WB_HEADER_AMOUNT.fullmatch(amount["text"].strip())
            and (WB_HEADER_AMOUNT.fullmatch(fee["text"].strip())
                 or re.fullmatch(r"[ОO]\s*" + RUBLE, fee["text"].strip(), re.I))):
        return {}
    for cell, key in ((label, "transfer"), (fee_label, "fee")):
        heading = cell["text"].strip()
        field = FIELD.fullmatch(heading)
        if (field and (not field[key] or field.groups()[-1].strip())
                or not re.fullmatch(r"[\w «».,:!?|/-]{4,28}", heading)
                or re.search(r"\d|итог|списан|статус", heading, re.I)
                or BLOCK.search(heading)):
            return {}
    return {j1: (label, None), j2: (amount, f"Сумма перевода {amount['text']}"),
            j3: (fee_label, None), j4: (fee, f"Комиссия {fee['text']}")}


def receipt_lines(rows):
    """Read vertically stacked labels and values without merging adjacent form columns."""
    rows = [sorted(row, key=lambda b: b["x"]) for row in rows]
    alfa = alfa_field_rows(rows)
    lines = []
    i = 0
    while i < len(rows):
        top = rows[i]
        bottom = rows[i+1] if i+1 < len(rows) else []
        if i in alfa:
            cell, field_line = alfa[i]
            if field_line:
                lines.append(field_line)
            lines.extend(other["text"].strip() for other in top if other is not cell)
            i += 1
            continue
        if len(top) == len(bottom) == 1 and slanted_payment_row(top[0], bottom[0]):
            lines.append(f"{bottom[0]['text']} {top[0]['text']}")
            i += 2
            continue
        if len(top) == len(bottom) == 2:
            fee_line = fee_beside_stamp(top, bottom)
            if fee_line:
                lines.append(fee_line)
                i += 2
                continue
            headings = [cell["text"].strip() for cell in top]
            fields = [FIELD.fullmatch(t) for t in headings]
            # Require two headers, two aligned value cells and at least one bare monetary label.
            spacing = top[1]["x"] - top[0]["x"]
            if (spacing > 0.12 and any(fields)
                    and all((f and not f.groups()[-1].strip()) or COLUMN_HEADING.fullmatch(t)
                            for f, t in zip(fields, headings))
                    and all(abs(a["x"] - b["x"]) <= min(0.055, spacing/4) for a,b in zip(top,bottom))
                    and ("y" not in top[0] or abs(top[0]["y"] - bottom[0]["y"]) <=
                         3 * max(top[0]["h"], bottom[0]["h"]))):
                for label, cell in zip(headings, bottom):
                    lines.extend([label, cell["text"]])
                i += 2
                continue
        cells = [cell["text"] for cell in top]
        # A bank stamp can sit on the same baseline as the amount or fee.
        if len(cells) >= 2 and BANK_STAMP_LINE.match(cells[-1]):
            before_stamp = receipt_row(cells[:-1])
            field = FIELD.fullmatch(before_stamp)
            if field and CASH.fullmatch(field.groups()[-1].strip()):
                cells.pop()
        lines.append(receipt_row(cells))
        i += 1
    return lines


WB_HEADER_AMOUNT = re.compile(r"(\d[\d .,]*)\s*" + RUBLE, re.I)


def fee_beside_stamp(top, bottom):
    label, upper_stamp = top
    amount, lower_stamp = bottom
    if not all(BANK_STAMP_LINE.match(cell["text"]) for cell in (upper_stamp, lower_stamp)):
        return None
    field = FIELD.fullmatch(label["text"].strip())
    if not field or not field["fee"] or field.groups()[-1].strip():
        return None
    if not WB_HEADER_AMOUNT.fullmatch(amount["text"].strip()):
        return None
    # The stamp anchors two OCR rows even though the fee cells share a baseline.
    if ("y" in label and "y" in amount
            and abs(label["y"] - amount["y"]) <= 0.55 * min(label["h"], amount["h"])
            and label["x"] < amount["x"] < min(upper_stamp["x"], lower_stamp["x"]) - 0.12):
        return f"{label['text']} {amount['text']}"
    return None


def slanted_payment_row(value, label):
    # A skewed photo can put the right-hand value slightly above its left-hand label.
    if "y" not in value or "y" not in label or not (
        label["x"] < 0.4 and value["x"] > 0.6
        and 0 <= value["y"] - label["y"] <= 0.85 * min(value["h"], label["h"])
    ):
        return False
    heading, text = label["text"].strip(), value["text"].strip()
    if re.fullmatch(r"статус(?: операции| перевода)?\s*:?", heading, re.I):
        return bool(BLOCK.fullmatch(text) or re.fullmatch(r"успешно|выполнен[оа]?|исполнен[оа]?", text, re.I))
    field = FIELD.fullmatch(heading)
    if not field or field.groups()[-1].strip():
        return False
    return bool(WB_HEADER_AMOUNT.fullmatch(text) or
                (field["fee"] and re.fullmatch(r"[ОO]\s*(?:₽|[рp]|RUB|RUR)|[—–-]", text, re.I)))


def wb_transfer_header(lines):
    """Recognize WB Wallet transfers with an unlabeled ruble amount above the timestamp."""
    if len(lines) < 4 or not re.fullmatch(r"wb(?:\s+b)?\s*кошел[её]к", lines[0], re.I):
        return None
    header = WB_HEADER_AMOUNT.fullmatch(lines[1])
    if not header or not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}(?::\d{2})?", lines[2]):
        return None
    details = " ".join(lines[3:])
    if not re.search(r"\bвид операции\s*:?\s*перевод по (?:СБП|номеру телефона)\b", details, re.I):
        return None
    if not re.search(r"\b(?:банк получателя|телефон получателя|получатель)\b", details, re.I):
        return None
    if re.search(r"комисси|итого|всего|к списанию", details, re.I) or any(
            WB_HEADER_AMOUNT.fullmatch(line) for line in lines[3:]):
        return None
    try:
        return money(header[1])
    except ValueError:
        return None


def receipt_number(lines):
    for line in lines:
        ident = re.search(r"квитанция\s*(?:№|n[º°o]?)\s*([\d-]{8,})", line, re.I)
        if ident:
            return ident[1]
    patterns = (
        ("sbp", r"(?:идентификатор операции(?: в)?(?: сбп)?|(?:id|номер) операции в сбп|идентификатор перевода сбп)",
         r"[ABАВ][A-ZАВ0-9]{24,39}"),
        ("doc", r"номер документа", r"[0-9]{12,}[A-F0-9]{0,40}"),
        ("op", r"номер операции", r"[A-Z][0-9]{12,23}"),
    )
    for namespace, label, value in patterns:
        numbers = set()
        for i, line in enumerate(lines):
            match = re.fullmatch(label + r"\s*[:№]?\s*(.*)", line, re.I)
            if match:
                raw = match[1] or (lines[i+1] if i+1 < len(lines) else "")
                if re.fullmatch(value, raw, re.I):
                    numbers.add(raw.upper().translate(str.maketrans("АВ", "AB")))
        if numbers:
            return f"{namespace}:{numbers.pop()}" if len(numbers) == 1 else None
    return None


def yoomoney_transfer_header(lines):
    if not any(re.search(r"ю\s*мани", line, re.I) for line in lines):
        return None
    if not any(re.fullmatch(r"номер кошелька", line, re.I) for line in lines[:4]):
        return None
    if not any(re.fullmatch(r"детали платежа", line, re.I) for line in lines):
        return None
    amounts = set()
    for title, value in zip(lines[:10], lines[1:11]):
        if re.fullmatch(r"перевод (?:по номеру \+?\d{10,12}|на сч[её]т \d{12,20}|на карту \d{6}\*{6}\d{4})", title, re.I):
            match = WB_HEADER_AMOUNT.fullmatch(value)
            if match:
                try:
                    amounts.add(money(match[1]))
                except ValueError:
                    return None
    return amounts.pop() if len(amounts) == 1 else None


def rshb_transfer_header(lines):
    for i, line in enumerate(lines[:4]):
        if not re.fullmatch(r"(?:[IІ1|ПШЙ]{1,3}\s*)?[РP][СC][ХX]Б", line, re.I):
            continue
        heading = re.match(r"перевод по номеру телефона через СБП\b", " ".join(lines[i+1:i+4]), re.I)
        category = any(a.casefold() == "категория операции" and b.casefold() == "сбп"
                       for a, b in zip(lines, lines[1:]))
        if not (heading or category) or not any(re.fullmatch(r"сч[её]т списани[яин]", row, re.I) for row in lines):
            return None
        for j in range(i+2, min(i+7, len(lines)-1)):
            amount = WB_HEADER_AMOUNT.fullmatch(lines[j])
            if amount and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}(?:\s+|[,.]\s*)\d{2}:\d{2}(?:\s+м[сc]к\|?)?", lines[j+1], re.I):
                try:
                    return money(amount[1])
                except ValueError:
                    return None
    return None


SBER_LOGO = re.compile(r"(?:[а-яёa-zє&•✓©]\s*)?сбер\s*банк", re.I)
SBER_TRANSFER = re.compile(r"пере[вп]од (?:по СБП|кли[еов]н?ту с[бв]ербанка?)", re.I)
SBER_MASKED_ACCOUNT = re.compile(r"[*+.•·-]+\s*\d{4}(?:\s*\|)?")
SBER_OCR_DECIMALS = re.compile(r"\d[\d .,]*[.,]\d{2}")
SBER_CARD_HEADINGS = {"перевод в другой банк по номеру карты", "перевод по номеру карты в другой банк"}
FOREIGN_CASH = re.compile(r"[$€£¥]|\d\s*(?!(?:rub|rur)\b)[A-Z]{3}\s*$", re.I)
SOVCOM_LOGO = re.compile(r"[•«СФ]?\s*совкомбанк", re.I)
OTP_LOGO = re.compile(r'(?:(?:АО\s+)?[«"]?|[OО0]\s+)отп\s*банк[»"]?', re.I)


def sber_ocr_layout(lines):
    return any(SBER_LOGO.fullmatch(line.strip()) for line in lines[:3]) and any(
        line.strip(" .!:").casefold() in SBER_CARD_HEADINGS | {"чек по операции", "перевод по номеру телефона"}
        for line in lines[:6])


def sber_ocr_matches_amount(lines, amount, *, corroborated_fee=None):
    """Require the retry's amount to be visible in the first reading as well."""
    seen = set()
    labeled = set()
    clipped = set()
    pending = None
    for line in lines:
        line = line.strip()
        field = FIELD.fullmatch(line)
        if field:
            if field["total"] or field["credited"]:
                return False
            pending = "fee" if field["fee"] else "amount"
            line = field.groups()[-1].strip()
            if not line:
                continue
        if pending == "fee":
            if FOREIGN_CASH.search(line):
                return False
        else:
            cash = (CASH if pending == "amount" or SBER_OCR_DECIMALS.fullmatch(line)
                    else WB_HEADER_AMOUNT).fullmatch(line)
            if cash:
                try:
                    value = receipt_money(cash[1])
                    seen.add(value)
                    if pending == "amount":
                        labeled.add(value)
                    elif SBER_OCR_DECIMALS.fullmatch(line):
                        digits = "".join(re.findall(r"\d", line))
                        if 5 <= len(digits) < len(str(amount)) and str(amount).endswith(digits):
                            clipped.add(value)
                except ValueError:
                    pass
        pending = None
    corroborated = corroborated_fee is not None and seen <= ({0, corroborated_fee} | clipped)
    return (amount in seen or corroborated) and (not labeled or labeled == {amount})


def receipt_money(number):
    number = number.strip()
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d{2}", number):
        number = number.replace(".", "")
    return money(number)


def sber_body_payment(lines, *, phone=False):
    """Read the isolated Sber payment block below the masked sender account."""
    payments = set()
    for i, line in enumerate(lines):
        amount = WB_HEADER_AMOUNT.fullmatch(line)
        if not amount or i < 1:
            continue
        before = lines[max(0, i-3):i]
        account = next((j for j in range(len(before)-1, -1, -1) if SBER_MASKED_ACCOUNT.fullmatch(before[j])), None)
        if account is None and not phone:
            continue
        labels = before[account+1:] if account is not None else before[-1:]
        if any(not re.fullmatch(r"[а-яёa-z .|:!?)]{2,29}", label, re.I)
               or re.search(r"комис|итог|списан|всего|статус", label, re.I) for label in labels):
            continue
        if any(field and not (field["transfer"] or field["plain"] or field["sber_amount"])
               for field in map(FIELD.fullmatch, labels)):
            continue
        following = lines[i+1:i+3]
        if not following:
            continue
        fee = WB_HEADER_AMOUNT.fullmatch(following[0])
        if not fee and len(following) == 2 and re.fullmatch(r"[а-яёa-z .|:!?)]{3,24}", following[0], re.I):
            fee_label = FIELD.fullmatch(following[0])
            if not fee_label or fee_label["fee"]:
                fee = WB_HEADER_AMOUNT.fullmatch(following[1])
        if fee:
            try:
                value = receipt_money(amount[1])
                if value > 0:
                    payments.add((value, receipt_money(fee[1])))
            except ValueError:
                continue
    return next(iter(payments)) if len(payments) == 1 else None


def sber_certificate_amount(lines):
    if not (any(SBER_LOGO.fullmatch(line) for line in lines[:3])
            and "справка по операции" in {line.casefold() for line in lines[:8]}
            and any(re.search(r"\bоперация списания\b", line, re.I) for line in lines[:10])
            and any(re.search(r"\bперевод выполнен$", line, re.I) for line in lines)):
        return lines
    label = r"сумма в валюте сч[её]та сумма в валюте операции[\u00b2*]?"
    for i, line in enumerate(lines[:-1]):
        if not re.fullmatch(label, line, re.I):
            continue
        values = re.fullmatch(rf"(\d[\d .,]*)\s*{RUBLE}\s+(\d[\d .,]*)\s*{RUBLE}", lines[i+1], re.I)
        if values:
            # Keep both values so the regular consistency check can compare them.
            return lines[:i] + [f"Сумма операции {values[1]}", f"Сумма операции {values[2]}"] + lines[i+2:]
    return lines


def sber_receipt_amounts(lines):
    """Restore the amount and commission before the document number on a Sber transfer."""
    if not (any(SBER_LOGO.fullmatch(line) for line in lines[:3])
            and any(line.casefold() == "чек по операции" for line in lines[:4])
            and any(SBER_TRANSFER.fullmatch(line) for line in lines[:8])):
        return lines
    sender = any(re.fullmatch(r"сч[её]т отправителя", line, re.I) for line in lines)
    for i in range(5, len(lines)):
        line = lines[i]
        document_label = re.fullmatch(r"номер (?:документа|операции в СБП)\s*:?", line, re.I)
        document_number = i + 1 < len(lines) and re.fullmatch(r"1000000\d{12}", lines[i+1])
        if not document_label and not (document_number and re.fullmatch(r"номер\s+[а-яё]{7,12}\s*:?", line, re.I)):
            continue
        # A faded ruble sign can disappear from one of the two neighboring values.
        preceding = lines[i-2]
        j = i-2 if WB_HEADER_AMOUNT.fullmatch(preceding) or SBER_OCR_DECIMALS.fullmatch(preceding) else i-3
        amount = bool(WB_HEADER_AMOUNT.fullmatch(lines[j]))
        fee = bool(WB_HEADER_AMOUNT.fullmatch(lines[i-1]))
        if not ((amount and fee)
                or (amount and SBER_OCR_DECIMALS.fullmatch(lines[i-1]))
                or (fee and SBER_OCR_DECIMALS.fullmatch(lines[j]))):
            continue
        heading = lines[j-1]
        if not sender and not SBER_MASKED_ACCOUNT.fullmatch(lines[j-2]):
            continue
        labels = [(heading, "transfer")]
        if j == i-3:
            labels.append((lines[i-2], "fee"))
        for label, key in labels:
            if not re.fullmatch(r"[а-яёa-z .|:]{4,28}", label, re.I):
                break
            field = FIELD.fullmatch(label)
            if field and not ((field[key] and not field.groups()[-1].strip(" |"))
                              or (key == "transfer" and field["plain"])):
                break
            if re.search(r"комис|итог|списан|всего|статус|зачисл|включ", label, re.I) and not (
                    key == "fee" and field and field["fee"]):
                break
            if BLOCK.search(label):
                break
        else:
            document = line if document_label else "Номер документа"
            return (lines[:j-1] + [f"Сумма перевода {lines[j]}", f"Комиссия {lines[i-1]}", document]
                    + lines[i+1:])
    return lines


def parse_receipt(lines):
    lines = [" ".join(s.split()) for s in lines if s.strip()]
    original_number = receipt_number(lines)
    lines = sber_certificate_amount(sber_receipt_amounts(lines))
    result = Receipt(number=original_number or receipt_number(lines))
    found = defaultdict(list)
    labels = {}
    glyph_corrections = {}
    empty_fee_cell = False
    damaged_zero_fee = False
    empty_vtb_fee = False
    empty_wallet_fee = False
    sber_fee_unread = False
    foreign_fee = False
    sber_header = any(SBER_LOGO.fullmatch(line) for line in lines[:3])
    headings = {line.lower() for line in lines[:5]}
    phone_transfer = ("перевод по номеру телефона" in headings
                      and any(re.match(r"^телефон получателя\b", line, re.I) for line in lines))
    card_transfer = (bool(SBER_CARD_HEADINGS & headings)
                     and any(re.match(r"^куда\b", line, re.I) for line in lines)
                     and any(re.match(r"^в банк\b", line, re.I) for line in lines))
    sber_transfer = sber_header and (phone_transfer or card_transfer)
    sber_stacked = (sber_header and "чек по операции" in headings
                    and any(re.fullmatch(r"сч[её]т отправителя", line, re.I) for line in lines)
                    and (bool(result.number) or any(SBER_TRANSFER.fullmatch(line) for line in lines[:8])))
    otp_layout = any(OTP_LOGO.fullmatch(line) for line in lines[:3])
    tbank_layout = any(re.fullmatch(r"[АД]О\s*[«\"]Т\s*БАНК[»\"]", line, re.I) for line in lines)
    sovcom_transfer = (any(SOVCOM_LOGO.fullmatch(line) for line in lines[:3])
                       and any(re.fullmatch(r"перевод\s*:?\s*по номеру (?:телефона|карты|сч[её]та)", line, re.I)
                               for line in lines[:9]))
    bcs_report = ((any(re.search(r"бкс банк", line, re.I) for line in lines[:6])
                   or any(re.fullmatch(r"бкс банк", line, re.I) for line in lines))
                  and "отчет об операции" in {line.lower().replace("ё", "е") for line in lines}
                  and any(re.fullmatch(r"вид операции\s*:\s*(?:перевод в другой банк|плат[её]ж\s*/\s*перевод)",
                                       line, re.I) for line in lines))
    rshb_amount = rshb_transfer_header(lines)
    wallet_amount = yoomoney_transfer_header(lines)
    rshb_fee_unread = False
    payment_order = any(re.search("плат[её]жное поручение", s, re.I) for s in lines)
    ruble_phone_report = ("справка по операции" in headings and any(
        re.fullmatch(r"рубл[её]вый перевод по номеру телефона:?", line, re.I) for line in lines))
    for i, line in enumerate(lines):
        status = re.sub(r"^(?:" + STATUS_PREFIX + ")+", "", line, flags=re.I).strip(" .!")
        status_match = BLOCK.match(status)
        if status_match and (status_match.end() == len(status) or status[status_match.end():].startswith((" банком", " по причине", " из-за"))):
            result.blocked = True
            result.note = "Статус операции — " + status.lower() + "."
            return result
        if payment_order:
            order_sum = re.search(r"\bсумма\s+(\d+)[-=](\d{2})$", line, re.I)
            if order_sum:
                try:
                    found["order"].append(money(".".join(order_sum.groups())))
                except ValueError:
                    found["order"].append(None)
                labels["order"] = "Сумма в платёжном поручении"
                continue
        if sber_transfer and re.fullmatch(r"списано[:.]?(?:\s+.*)?", line, re.I):
            line = "Итого" + line[len("списано"):]
        if tbank_layout:
            line = re.sub(r"^сум(?:ми|иа)(?=\s+\d)", "Сумма", line, flags=re.I)
        if ruble_phone_report:
            line = re.sub(r"^сум[мн]а перевод[ахx](?=\s*:\s*\d)", "Сумма перевода", line, flags=re.I)
        match = FIELD.fullmatch(line)
        if not match:
            continue
        group = next(k for k in LABELS if match[k])
        if bcs_report and re.fullmatch(r"сумма\s*/\s*валюта сч[её]та", line, re.I):
            continue  # The account-currency conversion table is blank for these transfers.
        if group == "sber_amount" and not sber_transfer:
            continue
        raw = match.groups()[-1].strip()
        if group == "fee":
            raw = raw.lstrip("| ").strip()
            if sovcom_transfer and re.fullmatch(r"[ОO]", raw, re.I):
                raw = "0"
        if bcs_report and group == "operation":
            if "(" in raw and not raw.endswith(")") and i + 1 < len(lines) and re.fullmatch(
                    r"(?:[0-9OО]{2}\s+)?копе[йес]к[аи]?\)", lines[i+1], re.I):
                raw += " " + lines[i+1]
            raw = re.sub(r"\s+\([^()]*рубл[^()]*\)$", "", raw, flags=re.I).strip()
        if bcs_report and group == "fee":
            raw = re.sub(r"^(\d+(?:[.,]\d{1,2})?)(?:,|\s+RU)$", r"\1", raw, flags=re.I)
        if group == "fee" and not raw and i + 1 < len(lines):
            next_line = lines[i+1]
            empty_vtb_fee |= bool(re.fullmatch(r"сумма комиссии", line, re.I)
                                  and re.match(r"сумма\s+\d", next_line, re.I))
            empty_wallet_fee |= next_line.casefold() == "детали платежа"
            rshb_fee_unread |= bool(re.fullmatch(r"сч[её]т списания|идентификатор операции", next_line, re.I))
        if (group == "fee" and not raw and i + 1 < len(lines)
                and re.match(r"^номер документа\b", lines[i+1], re.I)):
            sber_fee_unread = True
        if group == "plain" and payment_order and re.match(r"[А-Яа-я]", raw):
            continue  # The amount in words is a separate field on payment orders.
        if (group == "fee" and not raw and i + 1 < len(lines)
                and re.match(r"^(?:отп?р[ао][вн]итель|получатель|телефон (?:получателя|отправителя)|банк получателя)\b", lines[i+1], re.I)):
            empty_fee_cell = True
        if not raw and i + 1 < len(lines):
            raw = lines[i+1]
        if group == "fee" and FOREIGN_CASH.search(raw):
            foreign_fee = True
        if group == "fee" and re.fullmatch(r"(?:D|0\.)\s*" + RUBLE, raw, re.I):
            damaged_zero_fee = True
        if group in {"net", "transfer", "operation", "fee", "total"}:
            raw = re.sub(r"\s+\([а-яё -]+рубл[а-яё]*\s+[0-9]{2}\s+копе[йе]к[аи]?\)$", "", raw, flags=re.I)
        value = None
        if group == "fee" and (raw.casefold() in {"-", "—", "–", "нет", "без комиссии"}
                               or re.fullmatch(r"[OО]\s*" + RUBLE, raw, re.I)):
            value = 0
        else:
            amount = CASH.fullmatch(re.sub(r"^\.{2,}\s*", "", raw))
            if amount:
                try:
                    value = receipt_money(amount[1])
                except ValueError:
                    pass
            elif group in {"net", "transfer"} and re.fullmatch(r"[Зз] \d{3}(?:[.,]\d{2})?\s*" + RUBLE, raw, re.I):
                glyph_corrections[group] = money(CASH.fullmatch("3" + raw[1:])[1])
        found[group].append(value)
        labels[group] = match[group]

    def manual(reason):
        result.note = reason
        return result

    # A missing fee cell cannot change the debit when two independent, clearly
    # labeled fields already agree exactly. Never override a visible fee.
    corroborated = ((empty_fee_cell or damaged_zero_fee) and found.get("fee") == [None] and
                    len(found.get("plain", [])) == 1 and found["plain"][0] is not None and
                    found.get("total") == found["plain"])
    vtb_corroborated = (empty_vtb_fee and any(re.fullmatch(r"=?\s*ВТБ", line, re.I) for line in lines[:3])
                        and found.get("fee") == [None]
                        and len(found.get("credited", [])) == 1 and found["credited"][0] is not None
                        and found.get("plain") == found["credited"])
    # These Sber layouts give the transfer amount before the separate fee.
    sber_separate_fee = (not foreign_fee and (
        (sber_transfer and "sber_amount" in found and (sber_fee_unread or "total" not in found))
        or (sber_stacked and "transfer" in found and "total" not in found)))
    header_fee_unread = (wallet_amount is not None and empty_wallet_fee
                         or rshb_amount is not None and rshb_fee_unread)
    if found.get("fee") == [None] and (corroborated or vtb_corroborated or sber_separate_fee or header_fee_unread):
        del found["fee"]
    corrected_net = glyph_corrections.get("net")
    if corrected_net is not None and found.get("net") == [None]:
        fee_values = found.get("fee", [])
        transfer_values = found.get("transfer", [])
        if (otp_layout and fee_values == [0] and transfer_values == [None]
                and glyph_corrections.get("transfer") == corrected_net):
            transfer_values[0] = corrected_net
        if (len(fee_values) == len(transfer_values) == 1 and fee_values[0] is not None
                and transfer_values[0] in {corrected_net, corrected_net + fee_values[0]}):
            found["net"] = [corrected_net]
    if any(None in values or len(set(values)) != 1 for values in found.values()):
        return manual("Поле обрезано, неразборчиво или содержит разные суммы.")
    values = {k: a[0] for k, a in found.items()}
    if "credited" in values:
        outgoing = any(re.search(r"сч[её]т списания", line, re.I) for line in lines)
        if not outgoing or not any(k in values for k in ("plain", "transfer", "net", "operation")):
            return manual("Для проверки суммы зачисления нужны реквизиты исходящего перевода и поле суммы.")
    if set(values) <= {"fee", "total"}:
        if wallet_amount is not None:
            values["transfer"] = wallet_amount
            labels["transfer"] = "Сумма перевода в ЮMoney"
        elif rshb_amount is not None:
            values["transfer"] = rshb_amount
            labels["transfer"] = "Сумма перевода в РСХБ"
        elif sovcom_transfer and values.get("fee") == 0 and "total" in values:
            values["transfer"] = values["total"]
            labels["transfer"] = "Итого при нулевой комиссии"
    keys = [k for k in ("credited", "net", "order", "transfer", "sber_amount", "operation", "plain") if k in values]
    if not keys and not found:
        header_amount = wb_transfer_header(lines)
        if header_amount is not None and header_amount > 0:
            result.amount = header_amount
            result.note = "По сумме перевода в шапке WB Кошелька."
            return result
    if not keys:
        return manual("Виден только итог или отсутствует подписанная сумма перевода.")
    key = keys[0]
    value = values[key]
    if value <= 0:
        return manual("Сумма перевода должна быть больше нуля.")
    if key != "net" and any(re.fullmatch(r'(?:ао\s+)?[«"]?отп банк[»"]?', s, re.I) for s in lines[:3]):
        return manual("В чеке ОТП не видно суммы без комиссии.")
    fee = values.get("fee", 0)
    # OTP and VTB layouts may also show the gross debit alongside the recipient amount.
    for other in keys[1:]:
        can_be_gross = (key, other) in {("net", "transfer"), ("credited", "plain")}
        allowed = {value, value + fee} if can_be_gross else {value}
        if values[other] not in allowed:
            return manual("Подписанные суммы не сходятся.")
    if "total" in values and value + fee != values["total"]:
        return manual("Сумма перевода и видимая комиссия не сходятся с итогом.")
    if key != "net" and any(re.search(r"(?:в том числе|в т\.?\s*ч\.?|включая)\s+комисси", s, re.I) for s in lines):
        return manual("Указано, что комиссия входит в сумму.")
    result.amount = value
    result.note = ("Поля «Сумма» и «Итого» совпадают." if corroborated
                   else "По строке «" + labels[key] + "».")
    return result
