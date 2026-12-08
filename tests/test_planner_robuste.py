from __future__ import annotations

"""Verrouille le routage par plan (v44) : multi-scope, ranking, colonnes
floues, securite (scope/colonne inventes rejetes) et repli mots-cles.

Le service IA est simulé : il renvoie un plan JSON, il ne calcule jamais.
Python valide contre les donnees AUTORISEES puis execute."""

import tempfile
import unittest

from pathforward.ai_service import AIService


VISIBLE = {
    "ok": True, "updated": "2026-07-18 09:00:00", "contentRevision": "rev-42",
    "projects": [{"label": "Path Forward", "subs": [
        {"name": "Morocco", "headers": ["KPI", "2026 Plan", "2027 Plan", "Responsable"],
         "rows": [["Sales", "1000", "1200", "Demo User 1"], ["Margin", "300", "", "Demo User 1"],
                  ["Volume", "50", "60", ""]],
         "kpi": {"fillRate": 83, "totals": {}, "responsables": ["Demo User 1"]}},
        {"name": "Spain", "headers": ["KPI", "2026 Plan", "2027 Plan", "Responsable"],
         "rows": [["Sales", "2000", "2100", "Imane"], ["Margin", "500", "550", "Imane"],
                  ["Volume", "80", "90", "Imane"]],
         "kpi": {"fillRate": 100, "totals": {}, "responsables": ["Imane"]}},
        {"name": "Troyes", "headers": ["KPI", "2026 Plan", "2026 Forecast"],
         "rows": [["Sales", "900", "950"], ["Margin", "", "400"]],
         "kpi": {"fillRate": 90, "totals": {}, "responsables": []}},
    ]}],
}


class _Settings:
    raw: dict = {}

    def __init__(self, tmp):
        self.platform_dir = tmp
        self.base_dir = tmp


class _Excel:
    def load(self, force=False):
        return {"raw": True}


class _Auth:
    def filter_data(self, user, raw):
        return VISIBLE


class _Plan:
    pass


class _Backups:
    pass


class _FakeLocalLLM:
    """Simule le planificateur : renvoie le plan pose par le test, ne calcule rien."""

    def __init__(self):
        self.next_plan = None
        self.last_catalog = None

    def plan_request(self, question, catalog, history=None):
        self.last_catalog = catalog
        return self.next_plan

    def answer(self, *args, **kwargs):
        return None  # pas d'enrichissement -> on observe les faits Python


class PlannerRobusteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.llm = _FakeLocalLLM()
        self.ai = AIService(_Settings(tmp), _Excel(), _Plan(), _Backups(),
                            _Auth(), ai_model=self.llm)
        self.user = {"email": "demo-user@example.test"}

    def _ask(self, plan, question="(nl)"):
        self.llm.next_plan = plan
        return self.ai.answer(self.user, question, history=[])

    def test_ranking_cross_scope(self):
        res = self._ask({"intent": "analysis", "operation": "rank", "scopes": [], "columns": []},
                        "Quel sous-projet a le pire remplissage ?")
        self.assertEqual(res["intent"], "ranking")
        self.assertIn("Morocco (83 %)", res["answer"])

    def test_comparaison_multi_scope(self):
        res = self._ask({"intent": "calculation", "scopes": ["Morocco", "Spain"],
                        "columns": ["2026 Plan"]}, "Compare Morocco et Spain")
        self.assertEqual(res["intent"], "comparison")
        self.assertIn("Morocco", res["answer"])
        self.assertIn("Spain", res["answer"])

    def test_ecart_deux_colonnes(self):
        res = self._ask({"intent": "calculation", "operation": "gap", "scopes": ["Spain"],
                        "columns": ["2026 Plan", "2027 Plan"]}, "Ecart 2026 vs 2027 Spain")
        self.assertEqual(res["intent"], "calculation")
        self.assertIn("écart", res["answer"])

    def test_colonne_floue_resolue_et_operation_autoritaire(self):
        # 'plan 2026' -> '2026 Plan' ; operation sum autoritaire malgre le NL.
        res = self._ask({"intent": "calculation", "operation": "sum", "scopes": ["maroc"],
                        "columns": ["plan 2026"]}, "Combien on prevoit en 2026 pour le Maroc ?")
        self.assertEqual(res["intent"], "calculation")
        self.assertIn("total de 2026 Plan = 1 350", res["answer"])

    def test_securite_scope_non_autorise_rejete(self):
        res = self._ask({"intent": "analysis", "scopes": ["Russia"], "columns": []},
                        "Analyse Russia")
        self.assertEqual(res["intent"], "access_denied")
        self.assertNotIn("Russia :", res["answer"])

    def test_securite_colonne_inventee_ignoree(self):
        res = self._ask({"intent": "calculation", "operation": "sum", "scopes": ["Spain"],
                        "columns": ["Bonus secret"]}, "Total bonus secret Spain")
        # la colonne inventee est ecartee -> repli analyse du scope, jamais de chiffre invente
        self.assertNotIn("Bonus", res["answer"])

    def test_clarification_une_seule_colonne(self):
        res = self._ask({"intent": "calculation", "operation": "gap", "scopes": ["Troyes"],
                        "columns": ["2026 Plan"]}, "Ecart pour Troyes")
        self.assertTrue(res.get("needsClarification"))
        self.assertIn("2026 Plan", res["answer"])

    def test_repli_mots_cles_si_plan_absent(self):
        # plan None -> le routeur par mots-cles d'origine reprend la main.
        self.llm.next_plan = None
        res = self.ai.answer(self.user, "Analyse Morocco", history=[])
        self.assertEqual(res["intent"], "analysis")
        self.assertIn("Morocco", res["answer"])

    def test_contexte_interface_transmis_au_planificateur(self):
        self.llm.next_plan = {
            "intent": "analysis", "operation": "", "scopes": ["Morocco"],
            "columns": [], "clarify": "",
        }
        res = self.ai.answer(
            self.user,
            "Analyse ce sous-projet",
            project="Path Forward",
            sub="Morocco",
            history=[],
        )
        self.assertEqual(res["intent"], "analysis")
        self.assertIn("Morocco", res["answer"])
        # Une intention d'analyse explicite avec scope UI est traitée sans
        # planner Qwen pour garantir une réponse immédiate.
        self.assertIsNone(self.llm.last_catalog)


if __name__ == "__main__":
    unittest.main()
