from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from pathforward.ai_service import AIService
from pathforward.auth_service import AuthService, hash_password, write_users_document
from pathforward.plan_service import PlanService


class FakeExcel:
    def __init__(self):
        headers = [
            "Name Of Project", "Main Target", "KPI",
            "2026 Forecast", "2026 Plan",
        ]
        self.data = {
            "ok": True,
            "updated": "2026-07-20 10:15:30",
            "contentRevision": "ai-test-revision",
            "projects": [
                {
                    "label": "Go to market strategy",
                    "subs": [
                        {
                            "name": "MOROCCO",
                            "headers": headers,
                            "rows": [
                                ["Go to market strategy", "Growth", "Sales", "120", "100"],
                                ["Go to market strategy", "Margin", "Margin", "80", "100"],
                            ],
                            "rowCount": 2,
                            "kpi": {
                                "kpiCount": 2,
                                "responsables": ["Owner Morocco"],
                                "dates": [],
                                "fillRate": 100,
                                "totals": {"2026 Forecast": 200.0, "2026 Plan": 200.0},
                            },
                        },
                        {
                            "name": "GERMANY",
                            "headers": headers,
                            "rows": [["Go to market strategy", "Growth", "Sales", "300", "250"]],
                            "rowCount": 1,
                            "kpi": {
                                "kpiCount": 1,
                                "responsables": ["Owner Germany"],
                                "dates": [],
                                "fillRate": 100,
                                "totals": {"2026 Forecast": 300.0, "2026 Plan": 250.0},
                            },
                        },
                    ],
                }
            ],
        }

    def load(self, force=False):
        del force
        return self.data


class FakePlan:
    def __init__(self):
        self.calls = []
        self.analysis_calls = []

    def slides(self, project, sub, refresh=False):
        self.calls.append((project, sub, refresh))
        return {
            "sourceMode": "teams",
            "slides": [{"index": 1}, {"index": 2}],
            "detectedSlides": [],
            "updated": "2026-07-20 09:00:00",
        }

    def extract_plan_content(self, project, sub, force=False):
        self.analysis_calls.append((project, sub, force))
        return {
            "exists": True,
            "slideCount": 2,
            "slides": [
                {
                    "slideNo": 1,
                    "sections": {
                        "Objectives": ["Increase market share"],
                        "Accomplishments and progress this period": ["Launch completed"],
                        "Key Risks & Issues": ["Pricing pressure"],
                        "Goals for Next Period": ["Prepare customer review"],
                    },
                    "other": [],
                },
                {
                    "slideNo": 2,
                    "sections": {
                        "Objectives": ["Improve margin"],
                        "Accomplishments and progress this period": [],
                        "Key Risks & Issues": [],
                        "Goals for Next Period": [],
                    },
                    "other": [],
                },
            ],
        }


class FakeBackups:
    def list_backups(self, project, sub, force=False, include_completeness=True):
        del project, sub, force, include_completeness
        return {
            "source": [{"name": "proof.xlsx", "modified": "2026-07-20 08:00:00"}],
            "platform": [],
            "completeness": {
                "lastBackup": "2026-07-20 08:00:00",
                "statusLabel": "À jour",
            },
        }


class FakeLocalLLM:
    def __init__(self):
        self.calls = []
        self.plan_calls = []

    def plan_request(self, question, catalog, history=None):
        self.plan_calls.append({"question": question, "catalog": catalog, "history": history})
        return None

    def answer(self, question, context, faq_entries, history=None):
        self.calls.append({
            "question": question,
            "context": context,
            "faq": faq_entries,
            "history": history,
        })
        return {
            "answer": "Analyse locale : croissance identifiée, risque à valider et prochaine action proposée.",
            "mode": "cloud-api",
            "model": "test-local:latest",
        }


class AIServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        users_file = base / "platform_data" / "auth" / "users.json"
        write_users_document(users_file, {"users": [{
            "email": "morocco@example.test",
            "name": "Morocco Owner",
            "role": "user",
            "password": hash_password("SafeTemporaryPassword!123", iterations=100_000),
            "scopes": [{"project": "Go to market strategy", "sub": "MOROCCO"}],
            "active": True,
        }]})
        root = Path(__file__).resolve().parents[1]
        self.settings = SimpleNamespace(
            base_dir=root,
            platform_dir=base / "platform_data",
            raw={"users_file": str(users_file)},
        )
        self.auth = AuthService(self.settings)
        self.user = self.auth.all_users()[0]
        self.plan = FakePlan()
        self.excel = FakeExcel()
        self.ai = AIService(
            self.settings, self.excel, self.plan, FakeBackups(), self.auth
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_analysis_and_python_calculations(self):
        analysis = self.ai.answer(self.user, "Analyse Morocco")
        self.assertEqual(analysis["intent"], "analysis")
        self.assertIn("2 ligne(s) KPI", analysis["answer"])
        self.assertIn("taux de remplissage 100", analysis["answer"])
        self.assertIn("Sales", analysis["answer"])
        self.assertIn("2026 Forecast 120", analysis["answer"])
        self.assertIn("2026 Plan 100", analysis["answer"])
        self.assertIn("écart +20", analysis["answer"])
        self.assertIn("KPI hétérogènes", analysis["answer"])

        difference = self.ai.answer(
            self.user,
            "Calcule l'écart 2026 Forecast vs 2026 Plan pour Morocco",
        )
        self.assertEqual(difference["intent"], "calculation")
        self.assertIn("écart", difference["answer"])
        self.assertIn("= 0", difference["answer"])

        average = self.ai.answer(
            self.user, "Calcule la moyenne de 2026 Plan pour Morocco"
        )
        self.assertIn("moyenne de 2026 Plan = 100", average["answer"])

        # Si Forecast n'existe pas, ne jamais présenter le total Plan comme
        # s'il s'agissait de l'écart demandé.
        morocco = self.excel.data["projects"][0]["subs"][0]
        morocco["headers"].remove("2026 Forecast")
        morocco["rows"] = [row[:3] + row[4:] for row in morocco["rows"]]
        morocco["kpi"]["totals"].pop("2026 Forecast")
        unavailable = self.ai.answer(
            self.user,
            "Calcule l'écart 2026 Forecast vs 2026 Plan pour Morocco",
        )
        self.assertIn("Écart non calculé", unavailable["answer"])
        self.assertIn("Forecast", unavailable["answer"])

    def test_questions_produce_different_kpi_and_plan_answers(self):
        below = self.ai.answer(self.user, "Quels KPI sont inférieurs au plan 2026 ?")
        self.assertEqual(below.get("analysisFocus"), "below_plan")
        self.assertIn("Margin", below["answer"])
        self.assertNotIn("Sales", below["answer"])

        threshold = self.ai.answer(self.user, "Identifie les KPI dont l'écart dépasse 10 %.")
        self.assertEqual(threshold.get("analysisFocus"), "threshold")
        self.assertIn("Sales", threshold["answer"])
        self.assertIn("Margin", threshold["answer"])

        missing = self.ai.answer(self.user, "Quels KPI ne contiennent pas assez de données ?")
        self.assertEqual(missing.get("analysisFocus"), "missing_data")
        self.assertIn("Aucun résultat", missing["answer"])
        self.assertNotIn("2026 Forecast 120", missing["answer"])

        plan_risks = self.ai.answer(self.user, "Quels risques sont mentionnés dans le plan ?")
        self.assertEqual(plan_risks.get("analysisFocus"), "risks")
        self.assertIn("Pricing pressure", plan_risks["answer"])
        self.assertNotIn("Improve margin", plan_risks["answer"])

        per_page = self.ai.answer(self.user, "Résume chaque page en une phrase.")
        self.assertEqual(per_page.get("analysisFocus"), "per_page")
        self.assertIn("Page 1", per_page["answer"])
        self.assertIn("Page 2", per_page["answer"])

    def test_plan_backup_and_navigation_actions(self):
        plan = self.ai.answer(self.user, "Donne-moi le plan de saisie Morocco")
        self.assertEqual(plan["intent"], "plan")
        self.assertIn("2 page(s)", plan["answer"])
        self.assertEqual(plan["actions"][0]["choice"], "plan")

        analysis = self.ai.answer(
            self.user, "Analyse le plan de saisie Morocco"
        )
        self.assertEqual(analysis["intent"], "plan_analysis")
        self.assertIn("Increase market share", analysis["answer"])
        self.assertIn("Pricing pressure", analysis["answer"])
        self.assertIn("sans ouvrir PowerPoint", analysis["answer"])

        backups = self.ai.answer(self.user, "Quels backups pour Morocco ?")
        self.assertEqual(backups["intent"], "backup")
        self.assertIn("proof.xlsx", backups["answer"])
        self.assertEqual(backups["actions"][0]["choice"], "backup")

    def test_structured_analysis_uses_fast_python_data_analyst_path(self):
        local = FakeLocalLLM()
        self.ai.ai_model = local
        result = self.ai.answer(
            self.user,
            "Analyse Morocco et propose les priorités",
            history=[{"role": "user", "content": "Je regarde les ventes."}],
        )
        self.assertEqual(result["mode"], "python-data-analyst")
        self.assertIn("Actions prioritaires", result["answer"])
        self.assertIn("Vérifier", result["answer"])
        self.assertIn("Sales", result["answer"])
        # Une analyse structurée ne doit plus déclencher de reformulation Qwen.
        self.assertEqual(local.calls, [])
        self.assertEqual(local.plan_calls, [])

    def test_trend_answer_is_quantified_and_data_analyst_oriented(self):
        morocco = self.excel.data["projects"][0]["subs"][0]
        morocco["headers"] = [
            "Name Of Project", "Main Target", "KPI", "Unit",
            "2026 Plan", "2027 Plan", "2028 Plan", "2029 Plan", "2030 Plan",
        ]
        morocco["rows"] = [
            ["Go to market strategy", "Hospitality", "Funnel hospitality total", "M€", 7.10, 7.40, 6.80, 7.20, 6.90],
            ["Go to market strategy", "Hospitality", "Quotes hospitality total", "M€", 2.60, 2.50, 2.30, 2.40, 2.10],
            ["Go to market strategy", "Hospitality", "Funnel hospitality Kohler", "M€", 3.00, 2.90, 3.20, 3.00, 3.10],
        ]
        morocco["kpi"] = {
            "kpiCount": 3, "responsables": ["Owner Morocco"], "dates": [],
            "fillRate": 100, "totals": {},
        }
        local = FakeLocalLLM()
        self.ai.ai_model = local
        result = self.ai.answer(
            self.user,
            "Quelles sont les tendances entre 2026 Plan et 2030 Plan pour Morocco ?",
        )
        self.assertEqual(result["mode"], "python-data-analyst")
        self.assertEqual(result.get("analysisFocus"), "trends")
        self.assertIn("variation nette", result["answer"])
        self.assertIn("−19,2 %", result["answer"])
        self.assertIn("maximum", result["answer"])
        self.assertIn("amplitude", result["answer"])
        self.assertIn("2 en recul", result["answer"])
        self.assertIn("1 en progression", result["answer"])
        self.assertNotIn("Actions recommandées", result["answer"])
        self.assertNotIn("Question nécessaire", result["answer"])
        self.assertEqual(local.calls, [])
        self.assertEqual(local.plan_calls, [])

    def test_ambiguous_gap_asks_for_columns_then_accepts_follow_up(self):
        first = self.ai.answer(self.user, "Calcul écart", sub="MOROCCO", project="Go to market strategy")
        self.assertTrue(first.get("needsClarification"))
        self.assertIn("Entre quelles deux colonnes", first["answer"])
        second = self.ai.answer(
            self.user,
            "2026 Forecast et 2026 Plan",
            sub="MOROCCO",
            project="Go to market strategy",
            history=[{"role": "assistant", "content": first["answer"]}],
        )
        self.assertEqual(second["intent"], "calculation")
        self.assertIn("= 0", second["answer"])

    def test_inaccessible_scope_is_never_queried(self):
        result = self.ai.answer(
            self.user, "Donne-moi le plan de saisie Germany",
            project="Go to market strategy", sub="MOROCCO",
        )
        self.assertEqual(result["intent"], "access_denied")
        self.assertEqual(self.plan.calls, [])
        self.assertEqual(self.plan.analysis_calls, [])
        self.assertNotIn("Owner Germany", result["answer"])

    def test_faq_reload_and_safe_arithmetic(self):
        # Use a fictional FAQ instead of the excluded business knowledge file.
        self.ai.knowledge_file.write_text(json.dumps({"version": 1, "entries": [{"id": "demo_calculation", "questions": ["Est-ce que l'IA invente les calculs ?"], "answer": "Les calculs sont effectues par Python."}]}), encoding="utf-8")
        faq = self.ai.answer(self.user, "Est-ce que l'IA invente les calculs ?")
        self.assertEqual(faq["intent"], "knowledge")
        self.assertIn("Python", faq["answer"])

        # Une question personnalisée est relue sans redémarrage.
        custom = {
            "version": 1,
            "entries": [{
                "id": "custom_test",
                "questions": ["Qui valide les données finales ?"],
                "answer": "Le responsable métier valide les données finales.",
            }],
        }
        self.ai.knowledge_file.write_text(
            json.dumps(custom, ensure_ascii=False), encoding="utf-8"
        )
        answer = self.ai.answer(self.user, "Qui valide les données finales ?")
        self.assertEqual(answer["intent"], "knowledge")
        self.assertIn("responsable métier", answer["answer"])

        arithmetic = self.ai.answer(self.user, "Calcule 20 + 30")
        self.assertEqual(arithmetic["intent"], "calculation")
        self.assertIn("= 50", arithmetic["answer"])

        standalone = self.ai.answer(self.user, "20 + 30")
        self.assertEqual(standalone["intent"], "calculation")

        # Une date ne doit jamais être interprétée comme une soustraction.
        date_question = self.ai.answer(
            self.user, "Quelle est la date 2026-07-20 ?"
        )
        self.assertNotEqual(date_question["intent"], "calculation")

    def test_real_pptx_plan_text_extraction_without_powerpoint(self):
        from pptx import Presentation
        from pptx.util import Inches

        ppt_path = Path(self.temp.name) / "Morocco Plan.pptx"
        png_path = Path(self.temp.name) / "plan-chart.png"
        png_path.write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ))
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_picture(
            str(png_path), Inches(8.8), Inches(0.3), width=Inches(0.8)
        )
        contents = [
            "Objectives",
            "Increase market share",
            "Accomplishments and progress this period",
            "Launch completed",
            "Key Risks & Issues",
            "Pricing pressure",
            "Goals for Next Period",
            "Prepare customer review",
        ]
        for index, content in enumerate(contents):
            box = slide.shapes.add_textbox(
                Inches(0.5), Inches(0.3 + index * 0.55), Inches(8), Inches(0.45)
            )
            box.text_frame.text = content
        presentation.save(ppt_path)

        service = object.__new__(PlanService)
        service._plan_text_cache = {}
        service.settings = SimpleNamespace(
            platform_dir=Path(self.temp.name) / "platform_data"
        )
        service.has_no_plan = lambda project, sub: False
        service._read_manifest = lambda project, sub: None
        service.find_source_ppt = lambda project, sub, force=False: ppt_path
        service.matching_plan_slides = lambda path: [{
            "slideNo": 1,
            "headings": [
                "Objectives",
                "Accomplishments and progress this period",
                "Key Risks & Issues",
                "Goals for Next Period",
            ],
        }]

        extracted = PlanService.extract_plan_content(
            service, "Go to market strategy", "MOROCCO"
        )
        self.assertEqual(extracted["slideCount"], 1)
        sections = extracted["slides"][0]["sections"]
        self.assertEqual(sections["Objectives"], ["Increase market share"])
        self.assertEqual(sections["Key Risks & Issues"], ["Pricing pressure"])

        visual_paths = PlanService.analysis_image_paths(
            service, "Go to market strategy", "MOROCCO", max_images=4
        )
        self.assertEqual(len(visual_paths), 1)
        self.assertTrue(visual_paths[0].is_file())
        self.assertIn("ai_cache", str(visual_paths[0]))


if __name__ == "__main__":
    unittest.main()
