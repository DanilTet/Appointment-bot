import copy
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import gspread

from config import SKIP_ROWS
from services.db import supabase
from services.sheets import (
    find_anchor_row,
    find_slot_cell,
    find_worksheet_by_date,
    get_col_idx,
    normalize_sheet_name,
    schedule_sheet,
)
from workers.tasks import parse_patient_data, parse_sheet_rows


def _forbidden_write(target_name: str):
    def _blocker(*args, **kwargs):
        raise AssertionError(
            f"ЗАПРЕЩЕНО: вызов метода записи {target_name} заблокирован в read-only тестах!"
        )
    return _blocker


def legacy_reference_parse(rows: list[list[str]], monday_of_week: datetime) -> list[dict]:
    """
    Эталонная копия старой логики парсинга из workers/tasks.py (до рефакторинга):
    жёсткий старт с curr_row = 4, жёсткие SKIP_ROWS и фиксированный расчёт колонок по дню недели.
    """
    results = []
    for day_offset in range(7):
        target_date = monday_of_week + timedelta(days=day_offset)
        if target_date.weekday() == 6:
            continue

        date_str = target_date.strftime("%d.%m.%Y")
        col_idx = get_col_idx(target_date) - 1
        curr_row = 4

        while curr_row < len(rows):
            if (curr_row + 1) in SKIP_ROWS:
                curr_row += 1
                continue
            if curr_row + 4 >= len(rows):
                break

            raw_patient_info = rows[curr_row + 1][col_idx].strip()
            patient_info, parsed_phone = parse_patient_data(raw_patient_info)
            time_val = rows[curr_row][col_idx - 1].strip()
            sheet_stage = rows[curr_row + 4][col_idx].strip()
            row_idx = curr_row + 1
            doctor_name = rows[curr_row + 2][col_idx].strip() or "Не вказано"

            if patient_info:
                is_danilo = "данило" in doctor_name.lower()
                is_kalashnikov = "калашников" in doctor_name.lower()
                initial_stage = (
                    "Запланировано"
                    if (is_danilo or is_kalashnikov)
                    else (sheet_stage if sheet_stage else "Запланировано")
                )

                results.append({
                    "date": date_str,
                    "time": time_val,
                    "name": patient_info,
                    "phone": parsed_phone if parsed_phone else "Ручний запис",
                    "service": rows[curr_row][col_idx].strip(),
                    "doctor": doctor_name,
                    "anesthesia": rows[curr_row + 3][col_idx].strip(),
                    "sheet_stage": sheet_stage,
                    "execution_stage": initial_stage,
                    "row_idx": row_idx,
                })

            curr_row += 5

    return results


class TestSheetsRealReadOnly(unittest.TestCase):
    """
    Интеграционные тесты на реальной Google Таблице строго в режиме ТОЛЬКО ЧТЕНИЯ.
    Любые методы модификации Google Sheets и Supabase жёстко заблокированы моками.
    """

    @classmethod
    def setUpClass(cls):
        cls._patchers = []
        cls.write_mocks = {}

        # 1. Блокируем любые операции записи в Google Sheets на уровне классов gspread
        gs_write_methods = [
            (gspread.Worksheet, "update"),
            (gspread.Worksheet, "update_cell"),
            (gspread.Worksheet, "update_cells"),
            (gspread.Worksheet, "update_acell"),
            (gspread.Worksheet, "append_row"),
            (gspread.Worksheet, "append_rows"),
            (gspread.Worksheet, "insert_row"),
            (gspread.Worksheet, "insert_rows"),
            (gspread.Worksheet, "delete_rows"),
            (gspread.Worksheet, "delete_columns"),
            (gspread.Worksheet, "batch_clear"),
            (gspread.Worksheet, "batch_update"),
            (gspread.Worksheet, "clear"),
            (gspread.Spreadsheet, "values_update"),
            (gspread.Spreadsheet, "values_clear"),
            (gspread.Spreadsheet, "values_append"),
            (gspread.Spreadsheet, "batch_update"),
            (gspread.Spreadsheet, "add_worksheet"),
            (gspread.Spreadsheet, "del_worksheet"),
        ]
        for target_cls, method_name in gs_write_methods:
            if hasattr(target_cls, method_name):
                full_name = f"{target_cls.__name__}.{method_name}"
                mock_fn = MagicMock(side_effect=_forbidden_write(full_name))
                p = patch.object(target_cls, method_name, mock_fn)
                p.start()
                cls._patchers.append(p)
                cls.write_mocks[full_name] = mock_fn

        # 2. Блокируем любые insert/upsert/update/delete в Supabase
        orig_table_fn = supabase.table

        def _readonly_table(table_name: str):
            qb = orig_table_fn(table_name)
            for mut_method in ("insert", "upsert", "update", "delete"):
                if hasattr(qb, mut_method):
                    full_name = f"supabase.table({table_name!r}).{mut_method}"
                    mock_mut = MagicMock(side_effect=_forbidden_write(full_name))
                    setattr(qb, mut_method, mock_mut)
                    cls.write_mocks[full_name] = mock_mut
            return qb

        p_supa = patch.object(supabase, "table", side_effect=_readonly_table)
        p_supa.start()
        cls._patchers.append(p_supa)

        # Читаем реальные листы один раз для тестов парсинга (только чтение!)
        ws_07_12 = find_worksheet_by_date(schedule_sheet, "07.12")
        ws_14_12 = find_worksheet_by_date(schedule_sheet, "14.12")
        assert ws_07_12 is not None, "Лист 07.12 должен существовать в реальной таблице"
        assert ws_14_12 is not None, "Лист 14.12 должен существовать в реальной таблице"

        cls.rows_07_12 = ws_07_12.get_all_values()
        cls.rows_14_12 = ws_14_12.get_all_values()

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls._patchers):
            p.stop()

    def tearDown(self):
        # После каждого теста убеждаемся, что ни один метод записи ни разу не вызывался
        for name, mock_fn in self.write_mocks.items():
            self.assertEqual(
                mock_fn.call_count,
                0,
                f"Обнаружена попытка вызова запрещённого метода записи: {name}",
            )

    def test_1_regression_1_to_1_on_07_12_and_14_12(self):
        """
        Тест 1 (Регрессия 1-в-1): сверяет результат нового парсера с эталонным старым парсером
        на реальных листах 07.12 и 14.12 — количество валидных записей и все поля совпадают на 100%.
        """
        # --- Лист 14.12 ---
        legacy_14_12 = legacy_reference_parse(self.rows_14_12, datetime(2026, 12, 14))
        new_14_12 = parse_sheet_rows(self.rows_14_12, sheet_name="14.12", reference_year=2026)

        self.assertGreater(len(new_14_12), 0, "Лист 14.12 должен содержать записи пациентов")
        self.assertEqual(len(new_14_12), len(legacy_14_12))
        for idx, (new_rec, old_rec) in enumerate(zip(new_14_12, legacy_14_12)):
            self.assertEqual(
                new_rec,
                old_rec,
                f"Несовпадение записи #{idx} на листе 14.12: {new_rec} != {old_rec}",
            )

        # --- Лист 07.12 ---
        raw_legacy_07_12 = legacy_reference_parse(self.rows_07_12, datetime(2026, 12, 7))
        # В эталоне оставляем записи с валидным временем HH:MM (в низу 07.12 на строке 100 есть черновые пометки без времени)
        valid_legacy_07_12 = [
            r for r in raw_legacy_07_12 if re.match(r"^\d{1,2}:\d{2}$", r["time"])
        ]
        skipped_legacy_07_12 = [
            r for r in raw_legacy_07_12 if not re.match(r"^\d{1,2}:\d{2}$", r["time"])
        ]
        for skipped in skipped_legacy_07_12:
            self.assertEqual(skipped["time"], "", "Отфильтрованные черновые строки внизу 07.12 имеют пустое время")

        new_07_12 = parse_sheet_rows(self.rows_07_12, sheet_name="07.12", reference_year=2026)

        self.assertGreater(len(new_07_12), 0, "Лист 07.12 должен содержать записи пациентов")
        self.assertEqual(len(new_07_12), len(valid_legacy_07_12))
        for idx, (new_rec, old_rec) in enumerate(zip(new_07_12, valid_legacy_07_12)):
            self.assertEqual(
                new_rec,
                old_rec,
                f"Несовпадение записи #{idx} на листе 07.12: {new_rec} != {old_rec}",
            )

    def test_2_find_worksheet_whitespace_and_quotes(self):
        """
        Тест 2 (Пробелы и символы в названиях вкладок): проверяет find_worksheet_by_date
        на реальных листах таблицы (включая "14.09'" и "14.12") при передаче
        "14.12", " 14.12 ", "14.12  ", "14.09".
        """
        ws_exact = find_worksheet_by_date(schedule_sheet, "14.12")
        ws_padded = find_worksheet_by_date(schedule_sheet, " 14.12 ")
        ws_trailing = find_worksheet_by_date(schedule_sheet, "14.12  ")

        self.assertIsNotNone(ws_exact)
        self.assertIsNotNone(ws_padded)
        self.assertIsNotNone(ws_trailing)

        self.assertEqual(normalize_sheet_name(ws_exact.title), "14.12")
        self.assertEqual(ws_exact.id, ws_padded.id)
        self.assertEqual(ws_exact.id, ws_trailing.id)

        # Проверка реальной вкладки с апострофом в названии ("14.09'")
        ws_sept = find_worksheet_by_date(schedule_sheet, "14.09")
        self.assertIsNotNone(ws_sept, "Вкладка '14.09\\'' должна находиться по запросу '14.09'")
        self.assertEqual(ws_sept.title, "14.09'")
        self.assertEqual(normalize_sheet_name(ws_sept.title), "14.09")

    def test_3_row_shift_simulation_on_14_12(self):
        """
        Тест 3 (Имитация сдвига строк): берёт реальные данные листа 14.12 в памяти,
        добавляет сверху 1 пустую строку ([""] * 20), затем 2 пустые строки,
        прогоняет через новый парсер и проверяет 100% идентичность несмещённому листу 14.12.
        """
        baseline = parse_sheet_rows(self.rows_14_12, sheet_name="14.12", reference_year=2026)

        shifted_by_1 = [[""] * 20] + copy.deepcopy(self.rows_14_12)
        shifted_by_2 = [[""] * 20, [""] * 20] + copy.deepcopy(self.rows_14_12)

        self.assertEqual(find_anchor_row(self.rows_14_12), 4)
        self.assertEqual(find_anchor_row(shifted_by_1), 5)
        self.assertEqual(find_anchor_row(shifted_by_2), 6)

        parsed_shift_1 = parse_sheet_rows(shifted_by_1, sheet_name="14.12", reference_year=2026)
        parsed_shift_2 = parse_sheet_rows(shifted_by_2, sheet_name="14.12", reference_year=2026)

        self.assertEqual(parsed_shift_1, baseline)
        self.assertEqual(parsed_shift_2, baseline)

    def test_4_garbage_time_protection(self):
        """
        Тест 4 (Защита от мусора): подсовывает строку, где вместо времени стоит "Етап выполнения",
        и проверяет, что парсер её отбрасывает без падения и пишет предупреждение в лог.
        """
        baseline = parse_sheet_rows(self.rows_14_12, sheet_name="14.12", reference_year=2026)

        # Вариант А: добавляем в конец слот, где в ячейке времени стоит "Етап выполнения"
        rows_with_appended_garbage = copy.deepcopy(self.rows_14_12) + [
            ["", "Етап выполнения", "Гастро"] + [""] * 12,
            ["", "ФИО пациента", "Тестовий Мусор 0501234567"] + [""] * 12,
            ["", "Врач", "Тетерник"] + [""] * 12,
            ["", "Наркоз", "Без наркоза"] + [""] * 12,
            ["", "Етап выполнения", "Запланировано"] + [""] * 12,
        ]

        with self.assertLogs("workers.tasks", level="WARNING") as cm_append:
            parsed_appended = parse_sheet_rows(
                rows_with_appended_garbage,
                sheet_name="14.12",
                reference_year=2026,
            )

        self.assertEqual(parsed_appended, baseline)
        self.assertTrue(
            any("14.12" in msg and "Етап выполнения" in msg for msg in cm_append.output),
            f"Ожидалось предупреждение с именем листа и мусорным временем, получено: {cm_append.output}",
        )

        # Вариант Б: портим время существующего слота 8:15 (индекс 9, колонка 1) на "Етап выполнения"
        rows_with_corrupted_slot = copy.deepcopy(self.rows_14_12)
        rows_with_corrupted_slot[9][1] = "Етап выполнения"

        with self.assertLogs("workers.tasks", level="WARNING") as cm_corrupt:
            parsed_corrupted = parse_sheet_rows(
                rows_with_corrupted_slot,
                sheet_name="14.12",
                reference_year=2026,
            )

        self.assertEqual(len(parsed_corrupted), len(baseline) - 1)
        self.assertTrue(all(r["time"] != "Етап выполнения" for r in parsed_corrupted))
        self.assertTrue(
            any("14.12" in msg and "10" in msg for msg in cm_corrupt.output),
            f"Ожидалось предупреждение с именем листа '14.12' и строкой 10, получено: {cm_corrupt.output}",
        )

    def test_5_dry_run_slot_lookup_for_book_and_cancel(self):
        """
        Тест 5 (Dry-run поиска слота для записи/отмены): проверяет, что find_slot_cell корректно
        находит лист по дате с пробелами и вычисляет координаты ячейки на реальном листе,
        а мок подтверждает отсутствие реальных записей в Google Sheets.
        """
        # 1. Понедельник " 14.12.2026 ", слот 8:00 -> лист "14.12", строка 5, колонка 3 (C5:C9)
        loc_mon = find_slot_cell(schedule_sheet, " 14.12.2026 ", target_time_str="8:00")
        self.assertEqual(normalize_sheet_name(loc_mon.worksheet.title), "14.12")
        self.assertEqual(loc_mon.row, 5)
        self.assertEqual(loc_mon.col, 3)
        self.assertEqual(loc_mon.a1_range, "C5:C9")
        self.assertEqual(self.rows_14_12[loc_mon.row - 1][loc_mon.col - 2].strip(), "8:00")

        # 2. Среда "  16.12.2026  ", слот 9:00 (после SKIP_ROWS=25) -> лист "14.12", строка 26, колонка 7 (G26:G30)
        loc_wed = find_slot_cell(schedule_sheet, "  16.12.2026  ", target_time_str="9:00")
        self.assertEqual(normalize_sheet_name(loc_wed.worksheet.title), "14.12")
        self.assertEqual(loc_wed.row, 26)
        self.assertEqual(loc_wed.col, 7)
        self.assertEqual(loc_wed.a1_range, "G26:G30")
        self.assertEqual(self.rows_14_12[loc_wed.row - 1][loc_wed.col - 2].strip(), "9:00")

        # 3. Явная проверка моков: ни одной операции записи в Google Sheets и Supabase не выполнялось
        self.write_mocks["Worksheet.update"].assert_not_called()
        self.write_mocks["Worksheet.update_cell"].assert_not_called()
        self.write_mocks["Worksheet.batch_clear"].assert_not_called()
        self.write_mocks["Worksheet.append_row"].assert_not_called()
        self.write_mocks["Worksheet.delete_rows"].assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
