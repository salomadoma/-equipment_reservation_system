"""Импортирует только названия техники и явную отметку о поломке из Excel."""
import argparse
import json
import re
from pathlib import Path

import openpyxl

CATEGORIES = {
    "CM": "Камеры", "LN": "Объективы", "AD": "Адаптеры",
    "CL": "Постоянный свет", "PL": "Вспышки", "SD": "Звук",
    "TS": "Штативы и стабилизаторы", "TR": "Штативы и стабилизаторы",
    "ST": "Стойки", "BB": "Сумки и рюкзаки",
}


def read_inventory(path):
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    items = []
    try:
        for row_number, row in enumerate(workbook.worksheets[0].iter_rows(values_only=True), 1):
            if len(row) < 4 or not isinstance(row[2], str):
                continue
            label = " ".join(row[2].split())
            match = re.match(r"^([A-Z]{2}\d+)/\s*(.+)", label)
            if match:
                code, name = match.groups()
                category = CATEGORIES.get(code[:2], "Другое")
            elif label == "Стойка маленькая (no name)":
                code, name, category = f"LOCAL-ST-{row_number}", label, "Стойки"
            else:
                continue
            items.append({
                "inventory_code": code, "name": name, "category": category,
                "description": f"Единица из каталога ЦАТ, строка {row_number}. Доступность в стенде демонстрационная.",
                "condition": "maintenance" if str(row[3]).strip().lower() == "сломан" else "ready",
                "source_row": row_number,
            })
    finally:
        workbook.close()
    # Первые три готовые единицы сохраняют совместимость с тестами прежнего API.
    items.sort(key=lambda item: item["condition"] != "ready")
    for number, item in enumerate(items, 1):
        item["id"] = number
    return items


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    args = parser.parse_args()
    target = Path(__file__).resolve().parents[1] / "data" / "equipment.json"
    items = read_inventory(args.workbook)
    target.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Импортировано {len(items)} единиц в {target}")
