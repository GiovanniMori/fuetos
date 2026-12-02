import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from compactar_intervalos import compact_internal, plan_removals, remap_csv, remap_time


class InternalBlankTest(unittest.TestCase):
    def test_only_long_interior_blanks_with_margins(self):
        report = {'duracao': 400, 'remover': [[0, 70], [80, 90], [100, 180], [300, 400]]}
        self.assertEqual(plan_removals(report), [(110, 170)])
        self.assertEqual(remap_time(200, [(110, 170)]), 140)

    def test_catalog_remaps_only_affected_tape(self):
        raw = b'fita;inicio_video;fim_video;data\nfita_001;00:03:20.000;00:03:30.000;2000-01-01\nfita_002;00:03:20.000;00:03:30.000;2001-01-01\n'
        result = remap_csv(raw, [(110, 170)], tape='fita_001').decode('utf-8-sig')
        self.assertIn('fita_001;00:02:20.000;00:02:30.000;2000-01-01', result)
        self.assertIn('fita_002;00:03:20.000;00:03:30.000;2001-01-01', result)

    def test_real_remux_preserves_later_scene_and_updates_plan(self):
        def frame(path, seconds):
            return subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', str(seconds), '-i', str(path),
                                            '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'])
        with tempfile.TemporaryDirectory(prefix='fuetos_intervalos_test_') as temp:
            root = Path(temp)
            source = root / 'captura.mkv'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                'testsrc2=size=160x120:rate=10:duration=140', '-f', 'lavfi', '-i',
                'sine=frequency=440:duration=140', '-c:v', 'libx264', '-preset', 'ultrafast',
                '-g', '10', '-sc_threshold', '0', '-c:a', 'aac', str(source)], check=True)
            expected = frame(source, 130)
            stat = source.stat()
            report = {'video': str(source), 'duracao': 140.023, 'tamanho': stat.st_size,
                      'modificado_ns': stat.st_mtime_ns, 'manter': [[0, 30], [110, 140]],
                      'remover': [[30, 110]], 'metadados_trechos': [
                          {'inicio': 0, 'fim': 30, 'data': '2000-01-01'},
                          {'inicio': 110, 'fim': 140, 'data': '2000-01-02'}]}
            plan = root / 'plano.json'
            plan.write_text(json.dumps(report))
            compact_internal(plan, replace=True)
            updated = json.loads(plan.read_text())
            self.assertAlmostEqual(updated['duracao'], 80.023, places=2)
            self.assertEqual(updated['manter'], [[0, 30], [50, 80]])
            self.assertEqual(updated['metadados_trechos'][1]['inicio'], 50)
            self.assertEqual(updated['metadados_trechos'][1]['data'], '2000-01-02')
            self.assertEqual(frame(source, 70), expected)
            self.assertIsNone(compact_internal(plan, replace=True))


if __name__ == '__main__':
    unittest.main()
