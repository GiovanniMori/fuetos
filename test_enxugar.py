import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from enxugar_captura import compact, cutoff


class CaptureTest(unittest.TestCase):
    def test_keeps_undated_scene_after_last_known_date(self):
        report = {'duracao': 300, 'manter': [[0, 20], [100, 140]], 'remover': [[140, 300]]}
        self.assertEqual(cutoff(report), 150)

    def test_requires_confirmed_blank_through_the_end(self):
        self.assertIsNone(cutoff({'duracao': 300, 'manter': [[0, 20]], 'remover': [[20, 250]]}))
        self.assertIsNone(cutoff({'duracao': 70, 'manter': [[0, 20]], 'remover': [[20, 70]]}))
        with self.assertRaises(ValueError):
            cutoff({'duracao': 300, 'manter': [], 'remover': [[0, 300]]})

    def test_report_commit_failure_restores_original_capture(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'capture.mkv'
            source.write_bytes(b'original capture')
            stat = source.stat()
            report = {'video': str(source), 'tamanho': stat.st_size, 'modificado_ns': stat.st_mtime_ns,
                      'duracao': 100, 'manter': [[0, 2]], 'remover': [[2, 100]]}
            plan = root / 'plano.json'
            original_report = json.dumps(report).encode()
            plan.write_bytes(original_report)
            exported = root / 'parte.mp4'
            exported.touch()
            (root / 'exportacao.json').write_text(json.dumps({'arquivos': [{'arquivo': str(exported)}]}))
            def remux(args, **kwargs):
                Path(args[-1]).write_bytes(b'remuxed')
            with patch('enxugar_captura.subprocess.run', side_effect=remux), \
                 patch('enxugar_captura.info', return_value={'format': {'duration': '12'}}), \
                 patch('enxugar_captura.packet_hash', return_value='same packets'), \
                 patch.object(Path, 'replace', side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):
                    compact(plan, replace=True)
            self.assertEqual(source.read_bytes(), b'original capture')
            self.assertEqual(plan.read_bytes(), original_report)
            self.assertFalse(list(root.glob('*.antes_enxugar_*')))
            self.assertFalse(list(root.glob('*.enxugando_*')))


if __name__ == '__main__':
    unittest.main()
