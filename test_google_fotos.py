# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3", "tzdata>=2025"]
# ///
import argparse
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from preparar_google_fotos import filming_time, inspect, payload_hash, stamp_copy, tool
import cortar_fita as cutter


class PhotoMetadataTests(unittest.TestCase):
    def test_historical_brazil_daylight_saving(self):
        zone = ZoneInfo("America/Sao_Paulo")
        may = filming_time({"data": "2010-05-31", "data_hora_inicio_estimada": "2010-05-31T14:14:56"}, zone, "meio-dia")
        january = filming_time({"data": "2011-01-27", "data_hora_inicio_estimada": "2011-01-27T14:14:56"}, zone, "meio-dia")
        self.assertEqual(may["utc"], "2010-05-31T17:14:56Z")
        self.assertEqual(january["utc"], "2011-01-27T16:14:56Z")

    def test_unknown_dates_and_explicit_noon(self):
        zone = ZoneInfo("America/Sao_Paulo")
        self.assertIsNone(filming_time({"data": None}, zone, "meio-dia"))
        label = {"data": "2010-09-18", "data_hora_inicio_estimada": None}
        self.assertIsNone(filming_time(label, zone, "nao-marcar"))
        result = filming_time(label, zone, "meio-dia")
        self.assertEqual(result["local"], "2010-09-18T12:00:00-03:00")
        self.assertIn("apenas_para_indexar", result["precisao"])

    def test_copy_metadata_preserves_audio_video_packets_and_source(self):
        with tempfile.TemporaryDirectory(prefix="photos_metadata_test_") as temporary:
            root = Path(temporary)
            source = root / "source.mp4"
            target = root / "2010-05-31_fita_001_parte_004.mp4"
            subprocess.run([tool("ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=10:duration=2", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=2", "-c:v", "libx264", "-c:a", "aac", str(source)], check=True)
            original_bytes = source.read_bytes()
            original_stat = source.stat()
            stamp = filming_time({"data": "2010-05-31", "data_hora_inicio_estimada": "2010-05-31T14:14:56"},
                                 ZoneInfo("America/Sao_Paulo"), "meio-dia")
            stamp_copy(source, target, stamp)
            self.assertEqual(source.read_bytes(), original_bytes)
            self.assertEqual(source.stat().st_mtime_ns, original_stat.st_mtime_ns)
            self.assertEqual(payload_hash(source), payload_hash(target))
            info = inspect(target)
            self.assertEqual({item["codec_type"] for item in info["streams"]}, {"video", "audio"})
            self.assertEqual(info["format"]["tags"]["com.apple.quicktime.creationdate"], "2010-05-31T14:14:56-03:00")
            for stream in info["streams"]:
                self.assertEqual(stream["tags"]["creation_time"], "2010-05-31T17:14:56.000000Z")

    def test_export_integrates_metadata_and_reuses_old_cuts(self):
        with tempfile.TemporaryDirectory(prefix="integrated_dates_test_") as temporary:
            root = Path(temporary)
            source = root / "original.mkv"
            subprocess.run([tool("ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=10:duration=6", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=6", "-c:v", "libx264", "-c:a", "aac", str(source)], check=True)
            stat = source.stat()
            report = {"versao": 1, "video": str(source), "tamanho": stat.st_size,
                      "modificado_ns": stat.st_mtime_ns, "duracao": 6.021,
                      "manter": [[0, 2], [2, 4], [4, 6]], "remover": []}
            old_folder = root / "antigo"
            old_folder.mkdir()
            old_plan = old_folder / "plano.json"
            old_plan.write_text(json.dumps(report), encoding="utf-8")
            cutter.export(argparse.Namespace(plano=old_plan, preset="ultrafast", crf=18))
            old_files = sorted((old_folder / "videos").glob("*.mp4"))
            old_hashes = [payload_hash(path) for path in old_files]
            old_stats = [(path.stat().st_size, path.stat().st_mtime_ns) for path in old_files]
            new_folder = root / "datado"
            new_folder.mkdir()
            new_plan = new_folder / "plano.json"
            report["plano_anterior"] = str(old_plan)
            report["metadados_trechos"] = [
                {"inicio": 0, "fim": 2, "fita": "fita_002", "data": "2010-05-31",
                 "data_hora_inicio_estimada": "2010-05-31T14:14:56"},
                {"inicio": 2, "fim": 4, "fita": "fita_002", "data": "2010-09-18",
                 "data_hora_inicio_estimada": None},
                {"inicio": 4, "fim": 6, "fita": "fita_002", "data": None,
                 "data_hora_inicio_estimada": None}]
            new_plan.write_text(json.dumps(report), encoding="utf-8")
            # Um preset inválido comprova que os três trechos são reaproveitados.
            cutter.export(argparse.Namespace(plano=new_plan, preset="MUST_NOT_ENCODE", crf=18))
            files = [cutter.output_target(report, new_folder / "videos", i, a, b)
                     for i, (a, b) in enumerate(report["manter"], 1)]
            self.assertEqual([payload_hash(path) for path in files], old_hashes)
            self.assertEqual([(path.stat().st_size, path.stat().st_mtime_ns) for path in old_files], old_stats)
            self.assertFalse(os.path.samefile(files[0], old_files[0]))
            self.assertFalse(os.path.samefile(files[1], old_files[1]))
            first = inspect(files[0])["format"]["tags"]
            second = inspect(files[1])["format"]["tags"]
            self.assertEqual(first["com.apple.quicktime.creationdate"], "2010-05-31T14:14:56-03:00")
            self.assertEqual(second["com.apple.quicktime.creationdate"], "2010-09-18T12:00:00-03:00")
            self.assertNotIn("com.apple.quicktime.creationdate", inspect(files[2])["format"].get("tags", {}))
            manifest = json.loads((new_folder / "exportacao.json").read_text(encoding="utf-8"))
            self.assertIsNone(manifest["arquivos"][2]["metadados"])
            self.assertIn("12h_apenas", manifest["arquivos"][1]["metadados"]["precisao"])
            self.assertEqual(len(list(new_folder.rglob("*.mp4"))), 3)


if __name__ == "__main__":
    unittest.main()
