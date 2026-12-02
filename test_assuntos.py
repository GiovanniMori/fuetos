# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=11.3,<14", "numpy>=2,<3"]
# ///
import unittest
from agrupar_assuntos import category_folder, unknown_parts, validate_result


class SubjectTests(unittest.TestCase):
    def test_only_unknown_dates_even_if_known_part_requested(self):
        report = {"manter": [[0, 10], [10, 20], [20, 30]], "metadados_trechos": [
            {"data": "2010-05-31"}, {"data": None}, {"data": "2010-09-18"}]}
        self.assertEqual(unknown_parts(report), [2])
        self.assertEqual(unknown_parts(report, [1, 2, 3]), [2])
        self.assertEqual(unknown_parts(report, [1, 3]), [])

    def test_missing_date_analysis_is_rejected(self):
        with self.assertRaises(ValueError):
            unknown_parts({"manter": [[0, 10]]})

    def test_low_confidence_and_mixed_are_review_groups(self):
        base = {"categoria_principal": "aves", "confianca": "alta", "conteudo_misto": False}
        self.assertEqual(category_folder(base), "aves")
        self.assertEqual(category_folder({**base, "confianca": "baixa"}), "revisar")
        self.assertEqual(category_folder({**base, "conteudo_misto": True}), "revisar_misto")

    def test_invalid_model_response_rejected(self):
        result = {"categoria_principal": "aves", "descricao": "Ave verde em quintal.",
                  "tags": ["ave_verde"], "confianca": "alta", "conteudo_misto": False}
        self.assertEqual(validate_result(result)["categoria_principal"], "aves")
        with self.assertRaises(ValueError):
            validate_result({**result, "categoria_principal": "../../outro"})
        with self.assertRaises(ValueError):
            validate_result({**result, "conteudo_misto": "false"})


if __name__ == "__main__":
    unittest.main()
