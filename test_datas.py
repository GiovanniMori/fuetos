# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3", "tzdata>=2025"]
# ///
"""Testes: uv run --python 3.12 test_datas.py"""
import argparse
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import organizar_datas as dates
import cortar_fita as cutter


def reading(position, base):
    value = base + timedelta(seconds=int(position))
    return {"tempo": position, "data": value.date().isoformat(),
            "data_hora": value.isoformat(), "confianca": .99, "textos": []}


class DateTests(unittest.TestCase):
    def test_fragmented_date_and_pm(self):
        result = dates.parse_stamp(["MAY 31", "2010", "2:11:09", "PM"], [.99] * 4)
        self.assertEqual(result["data_hora"], "2010-05-31T14:11:09")

    def test_reordered_fields(self):
        result = dates.parse_stamp(["2010", "MAY31", "2:11:09PM"], [.99] * 3)
        self.assertEqual(result["data_hora"], "2010-05-31T14:11:09")

    def test_compact_day_year_before_month(self):
        result = dates.parse_stamp(["182010", "SEP"], [.99964, .99994])
        self.assertEqual(result["data"], "2010-09-18")

    def test_date_without_clock(self):
        result = dates.parse_stamp(["AUG", "2010", "8"], [.99] * 3)
        self.assertEqual(result["data"], "2010-08-08")
        self.assertIsNone(result["data_hora"])

    def test_noon_and_midnight(self):
        for period, hour in [("AM", "00"), ("PM", "12")]:
            result = dates.parse_stamp(["31/05/2010", f"12:00:00{period}"], [.99, .99])
            self.assertEqual(result["data_hora"], f"2010-05-31T{hour}:00:00")

    def test_invalid_date_and_low_confidence(self):
        self.assertIsNone(dates.parse_stamp(["FEB 30 2010", "2:00:00PM"], [.99, .99]))
        self.assertIsNone(dates.parse_stamp(["MAY 31 2010", "2:00:00PM"], [.4, .99]))

    def test_numeric_ocr_corrections(self):
        result = dates.parse_stamp(["MAY 3I 2OIO", "2:II:O9PM"], [.99, .99])
        self.assertEqual(result["data_hora"], "2010-05-31T14:11:09")

    def test_tape_noise_does_not_turn_may_31_into_january_3(self):
        result = dates.parse_stamp(["MAY 3.1-2010", "2:15:0-1PM"], [.9681, .95093])
        self.assertEqual(result["data_hora"], "2010-05-31T14:15:01")

    def test_punctuation_in_month_and_clock(self):
        result = dates.parse_stamp(["MA'Y", "312010", "2.15.06PM"], [.99] * 3)
        self.assertEqual(result["data_hora"], "2010-05-31T14:15:06")
        result = dates.parse_stamp(["MAY31", "2010", "2-15 06PM"], [.99] * 3)
        self.assertEqual(result["data_hora"], "2010-05-31T14:15:06")

    def test_continuous_clock_crossing_midnight(self):
        base = datetime(2010, 5, 31, 23, 59, 58)
        group = [reading(t, base) for t in (0, 1, 2, 3, 4)]
        self.assertEqual(len(dates.clock_groups(group)), 1)

    def test_single_bad_read_does_not_split(self):
        base = datetime(2010, 5, 31, 14)
        values = [reading(t, base) for t in (0, 1, 2, 3)]
        values += [reading(4, base + timedelta(days=365))]
        values += [reading(t, base) for t in (5, 6, 7, 8)]
        self.assertEqual(len(dates.clock_groups(values)), 1)

    def test_mixed_clock_not_given_a_single_date(self):
        base = datetime(2010, 5, 31, 14)
        values = [reading(t, base) for t in (1, 2, 3)]
        values += [reading(t, base + timedelta(hours=1)) for t in (5, 6, 7)]
        label = dates.label_segment(0, 8, values, 1, "fita_001")
        self.assertIsNone(label["data"])

    def test_gaps_remain_unknown(self):
        values = [reading(t, datetime(2010, 5, 31, 14)) for t in (1, 2, 3)]
        label = dates.label_segment(0, 100, values, 1, "fita_001")
        self.assertEqual(label["status"], "revisar_lacuna_sem_data")
        self.assertIsNone(label["data"])

    def test_visible_first_frame_clock_is_preferred(self):
        base = datetime(2010, 5, 31, 14, 14, 55)
        values = [reading(0, base + timedelta(seconds=1))]
        values += [reading(t, base) for t in (1, 2, 3, 4)]
        label = dates.label_segment(0, 5, values, 1, "fita_001")
        self.assertEqual(label["data_hora_inicio_estimada"], "2010-05-31T14:14:56")
        self.assertEqual(label["horario_origem"], "lido_primeiro_quadro")

    def test_date_visible_only_at_start_identifies_start(self):
        values = [reading(t, datetime(2010, 5, 31, 14)) for t in (0, .5, 1)]
        label = dates.label_segment(0, 100, values, 10, "fita_001")
        self.assertEqual(label["data"], "2010-05-31")
        self.assertEqual(label["cobertura_data"], "inicio_confirmado")

    def test_conflicting_later_date_requires_review(self):
        values = [reading(t, datetime(2010, 5, 31, 14)) for t in (0, .5, 1)]
        values += [reading(t, datetime(2011, 1, 1)) for t in (50, 51, 52)]
        label = dates.label_segment(0, 100, values, 10, "fita_001")
        self.assertIsNone(label["data"])


class ExportIntegration(unittest.TestCase):
    def test_confirmed_jump_exports_dated_files_with_audio(self):
        class DeterministicReader:
            def __init__(self, source, args):
                self.readings = {}
                self.path = source.with_suffix(".cache.json")
                self.new = self.hits = 0

            def read(self, position):
                base = datetime(2010, 5, 31, 14) if position < 5 else datetime(2010, 8, 8, 16) - timedelta(seconds=5)
                item = reading(round(position, 3), base)
                self.readings[str(item["tempo"])] = item
                self.new += 1
                return item

            def save(self):
                pass

        with tempfile.TemporaryDirectory(prefix="dates_export_test_") as temporary:
            root = Path(temporary)
            source = root / "original.mkv"
            subprocess.run([dates.tool("ffmpeg"), "-v", "error", "-nostdin",
                            "-f", "lavfi", "-i", "color=gray:size=160x90:rate=10:duration=10",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
                            "-c:v", "libx264", "-c:a", "aac", str(source)], check=True)
            stat = source.stat()
            report = {"versao": 1, "video": str(source), "tamanho": stat.st_size,
                      "modificado_ns": stat.st_mtime_ns, "duracao": 10.021, "manter": [[0, 10]],
                      "remover": [], "cenas_candidatas": [{"tempo": 5, "score": 30}],
                      "cortes_de_cena": []}
            plan = root / "plano.json"
            plan.write_text(json.dumps(report), encoding="utf-8")
            args = argparse.Namespace(plano=plan, fita="fita_001", intervalo=1, salto=15,
                                      confianca=.82, roi=(.4, .65, .55, .35),
                                      catalogo=root / "catalogo.csv", exportar=True,
                                      crf=18, preset="ultrafast", resultado=None)
            with patch.object(dates, "Reader", DeterministicReader):
                output = dates.organize(args)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["manter"], [[0, 5], [5, 10]])
            self.assertEqual([item["data"] for item in result["metadados_trechos"]],
                             ["2010-05-31", "2010-08-08"])
            files = sorted(output.parent.glob("videos/*/*/*.mp4"))
            self.assertEqual(len(files), 2)
            total = 0
            for file in files:
                info = json.loads(subprocess.check_output([dates.tool("ffprobe"), "-v", "error",
                                  "-show_streams", "-show_format", "-of", "json", str(file)]))
                self.assertEqual({s["codec_type"] for s in info["streams"]}, {"video", "audio"})
                total += float(info["format"]["duration"])
            self.assertAlmostEqual(total, 10, delta=.2)
            self.assertEqual(source.stat().st_size, stat.st_size)
            self.assertEqual(source.stat().st_mtime_ns, stat.st_mtime_ns)
            with (root / "catalogo.csv").open(encoding="utf-8-sig") as file:
                self.assertIn("fita_001", file.read())
            # Organizar os mesmos intervalos novamente deve reaproveitar os
            # MP4s, inclusive se um preset impossível impediria recodificação.
            second = root / "reorganizado"
            second.mkdir()
            result["plano_anterior"] = str(output)
            second_plan = second / "plano.json"
            second_plan.write_text(json.dumps(result), encoding="utf-8")
            with patch.object(cutter, "reuse_export", wraps=cutter.reuse_export) as reuse:
                cutter.export(argparse.Namespace(plano=second_plan, crf=18, preset="MUST_NOT_ENCODE"))
            self.assertEqual(reuse.call_count, 2)
            new_files = sorted(second.glob("videos/*/*/*.mp4"))
            self.assertEqual(len(new_files), 2)
            for old_file, new_file in zip(files, new_files):
                self.assertEqual(old_file.read_bytes(), new_file.read_bytes())


if __name__ == "__main__":
    unittest.main()
