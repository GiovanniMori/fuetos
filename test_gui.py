import tempfile
import unittest
from pathlib import Path

from fitas_gui import command, result_path


class GuiTest(unittest.TestCase):
    def test_complete_pipeline_preserves_paths_with_spaces(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'fita com espaços.mkv'
            source.touch()
            args = command(str(source), str(Path(temp) / 'saida com espaços'), 'fita_003')
            self.assertIn(str(source.resolve()), args)
            for flag in ('--cenas', '--datas', '--assuntos'):
                self.assertIn(flag, args)
            self.assertEqual(args[args.index('--fita') + 1], 'fita_003')

    def test_subjects_require_dates(self):
        with tempfile.NamedTemporaryFile(suffix='.mkv') as source:
            args = command(source.name, 'saida', 'fita_003', dates=False)
            self.assertNotIn('--datas', args)
            self.assertNotIn('--assuntos', args)

    def test_validation(self):
        with self.assertRaises(ValueError):
            command('missing.mkv', 'saida', 'fita_003')
        with tempfile.NamedTemporaryFile(suffix='.mkv') as source:
            for tape in ('', '../../erro', 'fita com espaço'):
                with self.assertRaises(ValueError):
                    command(source.name, 'saida', tape)

    def test_final_folder_extraction(self):
        self.assertEqual(result_path('Pronto! Vídeos em: E:\\cortes\\datas\\videos'),
                         ('videos', 'E:\\cortes\\datas\\videos'))
        self.assertEqual(result_path('Pastas por assunto: E:\\cortes\\grupos'),
                         ('subjects', 'E:\\cortes\\grupos'))
        self.assertIsNone(result_path('Exportando 1/4: teste.mp4'))


if __name__ == '__main__':
    unittest.main()
