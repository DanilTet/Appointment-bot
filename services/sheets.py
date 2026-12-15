import re
from typing import NamedTuple, Optional
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from datetime import date, datetime, timedelta

# Импортируем нужные константы из конфига и клиент БД
from config import SKIP_ROWS, SCHEDULE_SHEET_ID
from services.db import supabase

# --- Настройка Google Sheets ---
scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
client = gspread.authorize(creds)
schedule_sheet = client.open_by_key(SCHEDULE_SHEET_ID)


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ДЛЯ ТАБЛИЦ ---

TIME_SLOT_RE = re.compile(r"^\d{1,2}:\d{2}$")
_QUOTE_AND_SPACE_CHARS = " \t\n\r'\"`‘’“”«»"


def normalize_sheet_name(raw_name) -> str:
    """
    Нормализует название вкладки или строку даты: обрезает пробелы
    и случайные кавычки/апострофы по краям (например, " 14.12 ", "14.09'" -> "14.12", "14.09").
    """
    if raw_name is None:
        return ""
    return str(raw_name).strip(_QUOTE_AND_SPACE_CHARS)


def is_valid_time_slot(value: str) -> bool:
    """Проверяет, что строка соответствует формату времени HH:MM (или H:MM) с допустимыми часами/минутами."""
    if not value:
        return False
    clean = value.strip()
    if not TIME_SLOT_RE.match(clean):
        return False
    hour_str, minute_str = clean.split(":")
    hour, minute = int(hour_str), int(minute_str)
    return 0 <= hour <= 23 and 0 <= minute <= 59


def _parse_time_tuple(value: str) -> Optional[tuple[int, int]]:
    clean = (value or "").strip()
    if not is_valid_time_slot(clean):
        return None
    h, m = clean.split(":")
    return int(h), int(m)


def get_monday_str(dt):
    monday = dt - timedelta(days=dt.weekday())
    return monday.strftime("%d.%m")


def find_worksheet_by_date(spreadsheet, target_date_str):
    """
    Ищет вкладку Google Таблицы по дате через spreadsheet.worksheets(),
    игнорируя лишние пробелы и случайные кавычки/апострофы в названиях вкладок и запросе.
    Поддерживает как формат "DD.MM", так и полную дату "DD.MM.YYYY" (или объект datetime/date).
    """
    if isinstance(target_date_str, (datetime, date)):
        norm_target = get_monday_str(target_date_str)
    else:
        norm_target = normalize_sheet_name(target_date_str)

    if not norm_target:
        return None

    worksheets = spreadsheet.worksheets()

    for ws in worksheets:
        if normalize_sheet_name(ws.title) == norm_target:
            return ws

    # Если передана полная дата DD.MM.YYYY (например, среда " 16.12.2026 "), вычисляем понедельник недели
    if re.match(r"^\d{1,2}\.\d{1,2}\.\d{4}$", norm_target):
        try:
            dt = datetime.strptime(norm_target, "%d.%m.%Y")
            monday_norm = get_monday_str(dt)
            for ws in worksheets:
                if normalize_sheet_name(ws.title) == monday_norm:
                    return ws
        except ValueError:
            pass

    return None


def find_anchor_row(rows: list[list[str]], max_scan_rows: int = 15) -> Optional[int]:
    """
    В верхних max_scan_rows строках автоматически находит 0-based индекс якорной строки anchor_row,
    где в колонке времени стоит первый слот 8:00 или 08:00 (регулярка ^\\d{1,2}:\\d{2}$).
    """
    if not rows:
        return None

    scan_limit = min(len(rows), max_scan_rows)
    time_cols = (1, 3, 5, 7, 9, 11)

    # Приоритетно ищем первый слот 8:00 / 08:00
    for r_idx in range(scan_limit):
        row = rows[r_idx]
        for c_idx in time_cols:
            if c_idx < len(row):
                val = (row[c_idx] or "").strip()
                if TIME_SLOT_RE.match(val) and _parse_time_tuple(val) == (8, 0):
                    return r_idx

    # Fallback: любая первая строка со валидным временем HH:MM в колонке времени
    for r_idx in range(scan_limit):
        row = rows[r_idx]
        for c_idx in time_cols:
            if c_idx < len(row):
                val = (row[c_idx] or "").strip()
                if is_valid_time_slot(val):
                    return r_idx

    return None


class SlotLocation(NamedTuple):
    worksheet: object
    row: int          # 1-based номер строки в Google Sheets
    col: int          # 1-based номер колонки данных дня в Google Sheets

    @property
    def start_cell(self) -> str:
        return gspread.utils.rowcol_to_a1(self.row, self.col)

    @property
    def end_cell(self) -> str:
        return gspread.utils.rowcol_to_a1(self.row + 4, self.col)

    @property
    def a1_range(self) -> str:
        return f"{self.start_cell}:{self.end_cell}"


def find_slot_cell(
    spreadsheet,
    target_date_str,
    target_time_str: Optional[str] = None,
    row_idx: Optional[int] = None,
) -> SlotLocation:
    """
    Находит вкладку (устойчиво к пробелам/кавычкам) и вычисляет реальные 1-based координаты
    (worksheet, row, col) слота для записи или отмены приёма с учётом возможного сдвига строк сверху.
    Работает строго в режиме чтения (никаких изменений в таблице не производит).
    """
    if isinstance(target_date_str, (datetime, date)):
        dt = datetime(target_date_str.year, target_date_str.month, target_date_str.day)
    else:
        clean_date = normalize_sheet_name(target_date_str)
        if re.match(r"^\d{1,2}\.\d{1,2}\.\d{4}$", clean_date):
            dt = datetime.strptime(clean_date, "%d.%m.%Y")
        elif re.match(r"^\d{1,2}\.\d{1,2}$", clean_date):
            cur_year = (datetime.now() + timedelta(hours=2)).year
            dt = datetime.strptime(f"{clean_date}.{cur_year}", "%d.%m.%Y")
        else:
            raise ValueError(f"Невірний формат дати: {target_date_str!r}")

    ws = find_worksheet_by_date(spreadsheet, get_monday_str(dt))
    if ws is None:
        raise ValueError(f"Лист для дати {dt.strftime('%d.%m.%Y')} не знайдено")

    rows = ws.get_all_values()
    anchor = find_anchor_row(rows)
    if anchor is None:
        anchor = 4

    # Определяем колонку дня по строке дат относительно anchor_row (fallback на get_col_idx)
    col_1based = get_col_idx(dt)
    target_dd_mm = dt.strftime("%d.%m")
    date_row_idx = anchor - 2
    if 0 <= date_row_idx < len(rows):
        date_row = rows[date_row_idx]
        for c_idx in range(2, len(date_row), 2):
            cell_date = normalize_sheet_name(date_row[c_idx])
            if cell_date == target_dd_mm or cell_date == dt.strftime("%d.%m.%Y"):
                col_1based = c_idx + 1
                break

    time_col_0based = col_1based - 2
    target_hm = _parse_time_tuple(target_time_str) if target_time_str else None

    if target_hm is not None:
        curr_row = anchor
        while curr_row < len(rows):
            canonical_row = (curr_row - anchor) + 5
            if canonical_row in SKIP_ROWS:
                curr_row += 1
                continue
            if curr_row < len(rows) and 0 <= time_col_0based < len(rows[curr_row]):
                cell_hm = _parse_time_tuple(rows[curr_row][time_col_0based])
                if cell_hm == target_hm:
                    return SlotLocation(worksheet=ws, row=curr_row + 1, col=col_1based)
            curr_row += 5

    if row_idx is not None:
        physical_row = int(row_idx) + (anchor - 4)
        return SlotLocation(worksheet=ws, row=physical_row, col=col_1based)

    raise ValueError(
        f"Слот {target_time_str!r} не знайдено на листі {ws.title!r} для дати {dt.strftime('%d.%m.%Y')}"
    )


def get_col_idx(dt):
    return 3 + (dt.weekday() * 2) 

def get_next_row_idx(current_row, anchor_row: int = 4):
    next_row = current_row + 5
    canonical_next = next_row - (anchor_row - 4)
    if canonical_next in SKIP_ROWS:
        return next_row + 1
    return next_row

def clear_sheet_slot(ws, row, col):
    start_cell = gspread.utils.rowcol_to_a1(row, col)
    end_cell = gspread.utils.rowcol_to_a1(row + 4, col)
    range_label = f"{start_cell}:{end_cell}"
    ws.batch_clear([range_label])

def update_sheet_slots(ws, start_row, col, data, execution_stage="Запланировано"):
    values = [
        [data['service']],                       # row
        [f"{data['name']} ({data['phone']})"],   # row + 1
        [data['doctor']],                        # row + 2
        [data['anesthesia']],                    # row + 3
        [execution_stage]                        # row + 4
    ]
    
    start_cell = gspread.utils.rowcol_to_a1(start_row, col)
    end_cell = gspread.utils.rowcol_to_a1(start_row + 4, col)
    range_label = f"{start_cell}:{end_cell}"

    ws.update(range_label, values)

async def update_execution_stage(appt_id, stage, ws, row, col):
    try:
        ws.update_cell(row + 4, col, stage)
        # Обращаемся к Supabase, который импортировали сверху
        supabase.table("appointments").update({"execution_stage": stage}).eq("id", appt_id).execute()
        return True
    except Exception as e:
        print(f"Помилка оновлення етапу: {e}")
        return False

def get_appointment_duration(service, anesthesia):
    service = service.strip()
    anesthesia = anesthesia.strip() if anesthesia else ""

    if service == "Гастро + колоно" or service == "Колоно":
        return 60
    
    if "Наркоз " in anesthesia:
        return 30
    
    return 15

# Перевірка обмежень по часу
def is_time_allowed(service, anesthesia, time_str):
    try:
        hour = int(time_str.split(":")[0])

        if hour >= 15:
            return False
        
        if service in ["Гастро + колоно", "Колоно"]:
            return hour in [11, 12, 13, 14]
        
        #if service == "Ерхпг ":
            #return time_str in ["13:00", "14:00"]
        
        morning_services = ["Гастро", "Бронхо", "Ректо", "Консультация", "УЗД"]
        if service in morning_services:
            return hour < 11
        
        return False
    except:
        return False

# --- БИЗНЕС-ЛОГИКА ЧТЕНИЯ ТАБЛИЦ ---

async def get_schedule_report(target_date):
    date_str = target_date.strftime("%d.%m.%Y")
    sheet_name = get_monday_str(target_date)

    try:
        ws = find_worksheet_by_date(schedule_sheet, sheet_name)
        if ws is None:
            return f"Помилка доступу до таблиці({date_str}): лист {sheet_name} не знайдено"
        col_idx = get_col_idx(target_date) - 1
        data = ws.get_all_values()

    except Exception as e:
        return f"Помилка доступу до таблиці({date_str}): {e}"
    
    report_lines = [f"Розклад на {date_str}:\n"]
    has_appointments = False
    anchor = find_anchor_row(data)
    curr_row = anchor if anchor is not None else 4

    while curr_row < len(data):
        canonical_row = (curr_row - (anchor if anchor is not None else 4)) + 5
        if canonical_row in SKIP_ROWS:
            curr_row += 1
            continue
        
        if curr_row + 3 >= len(data) or col_idx >= len(data[curr_row + 1]):
            break
        time_val = data[curr_row][col_idx - 1] if col_idx - 1 < len(data[curr_row]) else ""
        patient_info = data[curr_row + 1][col_idx].strip()

        if patient_info and is_valid_time_slot(time_val):
            has_appointments = True
            service = data[curr_row][col_idx] if col_idx < len(data[curr_row]) else ""
            doctor = data[curr_row + 2][col_idx] if col_idx < len(data[curr_row + 2]) else ""
            anesthesia = data[curr_row + 3][col_idx] if col_idx < len(data[curr_row + 3]) else ""

            report_lines.append(
                f"🕒 <b>{time_val}</b>\n"
                f"👤 Пацієнт: {patient_info}\n"
                f"🩺 Послуга: {service}\n"
                f"👨‍⚕️ Лікар: {doctor}\n"
                f"💉 Наркоз: {anesthesia}\n"
                f"──────────────────"
            )  
        curr_row += 5

    if not has_appointments:
        report_lines.append(f"Вільних записів немає на {date_str}. День вільний.")
        
    return "\n".join(report_lines)

def get_raw_appointments(target_date):
    """
    Получает структурированный список приемов на указанную дату из Google Таблицы.
    Возвращает список словарей. Если приемов нет или произошла ошибка, возвращает пустой список.
    """
    date_str = target_date.strftime("%d.%m.%Y")
    sheet_name = get_monday_str(target_date)

    try:
        ws = find_worksheet_by_date(schedule_sheet, sheet_name)
        if ws is None:
            print(f"Помилка доступу до таблиці при отриманні сирих даних ({date_str}): лист {sheet_name} не знайдено")
            return []
        col_idx = get_col_idx(target_date) - 1
        data = ws.get_all_values()
    except Exception as e:
        print(f"Помилка доступу до таблиці при отриманні сирих даних ({date_str}): {e}")
        return []
    
    appointments = []
    anchor = find_anchor_row(data)
    curr_row = anchor if anchor is not None else 4

    while curr_row < len(data):
        canonical_row = (curr_row - (anchor if anchor is not None else 4)) + 5
        if canonical_row in SKIP_ROWS:
            curr_row += 1
            continue
        
        if curr_row + 3 >= len(data) or col_idx >= len(data[curr_row + 1]): 
            break
            
        time_val = data[curr_row][col_idx - 1].strip() if col_idx - 1 < len(data[curr_row]) else ""
        patient_info = data[curr_row + 1][col_idx].strip()

        if patient_info and is_valid_time_slot(time_val):
            service = data[curr_row][col_idx].strip() if col_idx < len(data[curr_row]) else ""
            doctor = data[curr_row + 2][col_idx].strip() if col_idx < len(data[curr_row + 2]) else ""
            anesthesia = data[curr_row + 3][col_idx].strip() if col_idx < len(data[curr_row + 3]) else ""

            appointments.append({
                "time": time_val,
                "patient": patient_info,
                "service": service,
                "doctor": doctor,
                "anesthesia": anesthesia
            })
            
        curr_row += 5

    return appointments

async def get_available_dates(days_to_check=10):
    available_dates = []
    now = datetime.now() + timedelta(hours=2) # Киевское время
    cached_sheets = {}

    for i in range(days_to_check):
        target_date = now + timedelta(days=i)
        if target_date.weekday() >= 5: continue 
        
        sheet_name = get_monday_str(target_date)
        date_str = target_date.strftime("%d.%m.%Y")

        if sheet_name not in cached_sheets:
            try:
                ws = find_worksheet_by_date(schedule_sheet, sheet_name)
                cached_sheets[sheet_name] = ws.get_all_values() if ws is not None else None
            except Exception:
                cached_sheets[sheet_name] = None
        
        data = cached_sheets.get(sheet_name)
        if not data:
            continue
        col = get_col_idx(target_date) - 1
        has_free = False
        anchor = find_anchor_row(data)
        curr_row = anchor if anchor is not None else 4
        while curr_row < len(data):
            canonical_row = (curr_row - (anchor if anchor is not None else 4)) + 5
            if canonical_row in SKIP_ROWS:
                curr_row += 1
                continue
            if curr_row + 1 < len(data) and col < len(data[curr_row + 1]) and (col - 1) < len(data[curr_row]):
                time_val = data[curr_row][col - 1].strip()
                if is_valid_time_slot(time_val) and not data[curr_row + 1][col].strip():
                    has_free = True
                    break
            curr_row += 5
        if has_free:
            available_dates.append(date_str)
    return available_dates[:6]