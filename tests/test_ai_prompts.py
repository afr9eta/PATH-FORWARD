from __future__ import annotations

import unittest

from pathforward.ai_prompts import (
    ANSWER_SCHEMA,
    PLANNER_SCHEMA,
    answer_system_prompt,
    format_structured_answer,
    planner_system_prompt,
)


class AIPromptTests(unittest.TestCase):
    def test_schemas_are_closed_and_require_every_field(self):
        self.assertFalse(PLANNER_SCHEMA["additionalProperties"])
        self.assertFalse(ANSWER_SCHEMA["additionalProperties"])
        self.assertEqual(
            set(PLANNER_SCHEMA["required"]),
            set(PLANNER_SCHEMA["properties"]),
        )
        self.assertEqual(
            set(ANSWER_SCHEMA["required"]),
            set(ANSWER_SCHEMA["properties"]),
        )

    def test_prompts_separate_routing_and_business_analysis(self):
        self.assertIn("Tu ne calcules rien", planner_system_prompt())
        analysis_prompt = answer_system_prompt("kpi_analysis")
        self.assertIn("faits", analysis_prompt.casefold())
        self.assertIn("Ne somme jamais", analysis_prompt)
        self.assertIn("schéma", analysis_prompt)

    def test_structured_answer_is_clean_and_stable(self):
        rendered = format_structured_answer({
            "title": "  Analyse   Morocco ",
            "summary": "Le résultat principal est confirmé par les données Python disponibles.",
            "strengths": ["L'objectif est confirmé par les données disponibles"],
            "observations": [
                "Le point A est confirmé par la source Python",
                "le point a est confirmé par la source python",
                "Le point B reste un constat factuel distinct",
            ],
            "risks": ["Une valeur reste à vérifier dans la source"],
            "actions": ["Contrôler la ligne concernée dans le fichier source"],
            "limits": ["L'unité du KPI n'est pas disponible"],
            "clarification": "",
            "confidence": "high",
        })
        self.assertIn("Analyse Morocco", rendered)
        self.assertEqual(rendered.casefold().count("le point a est confirmé par la source python"), 1)
        self.assertIn("Points favorables", rendered)
        self.assertIn("Alertes / écarts à traiter", rendered)
        self.assertIn("Actions recommandées", rendered)
        self.assertIn("Limites de l'analyse", rendered)


if __name__ == "__main__":
    unittest.main()
