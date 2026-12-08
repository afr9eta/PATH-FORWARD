"""Create an isolated, fictional workbook for a local demonstration."""
from pathlib import Path
import json
from openpyxl import Workbook

root = Path(__file__).resolve().parents[1]
local = root / ".local-demo"
local.mkdir(exist_ok=True)
workbook = Workbook()
for index, scope in enumerate(("Morocco", "Spain", "Germany")):
    sheet = workbook.active if index == 0 else workbook.create_sheet()
    sheet.title = scope
    sheet.append(["Name Of Project", "KPI", "Responsable", "2025 May (Act)", "2026 May (Act)", "2026 May (Plan)"])
    sheet.append(["Go to market strategy", "Orders", "Demo analyst", 100 + index * 10, 115 + index * 10, 120 + index * 10])
    sheet.append(["Go to market strategy", "Delivery rate", "Demo analyst", 90, 94, 95])
file = local / "demo.xlsx"
workbook.save(file)
config = json.loads((root / "config.template.json").read_text())
config.update(excel_file=str(file), platform_dir=str(local / "platform_data"), users_file=str(local / "platform_data/auth/users.json"), source_roots=[str(local)])
config["local_ai"]["enabled"] = False
config["local_ai"]["auto_start"] = False
config_path = local / "config.json"
config_path.write_text(json.dumps(config, indent=2))
print(f"Demo workbook and config created in {local}")
