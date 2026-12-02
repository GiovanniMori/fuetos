import hashlib
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import fitas_gui
from juntar_fitas import inspect, join


class JoinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='fuetos_uniao_')
        cls.root = Path(cls.temp.name)
        cls.parts = []
        for name, color, frequency, size in [
            ("parte 1 d'água.mkv", 'red', 440, '160x120'),
            ('parte 2.mkv', 'blue', 880, '160x120'),
            ('incompativel.mkv', 'green', 440, '320x240')]:
            path = cls.root / name
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                f'color=c={color}:s={size}:r=10:d=1', '-f', 'lavfi', '-i',
                f'sine=frequency={frequency}:duration=1', '-c:v', 'libx264',
                '-preset', 'ultrafast', '-g', '10', '-c:a', 'aac', str(path)], check=True)
            cls.parts.append(path)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def frame(self, path, seconds):
        return subprocess.check_output(['ffmpeg', '-v', 'error', '-ss', str(seconds),
            '-i', str(path), '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'])

    def test_real_join_preserves_order_packets_and_sources(self):
        parts = self.parts[:2]
        before = [hashlib.sha256(p.read_bytes()).digest() for p in parts]
        target = self.root / 'fita única.mkv'
        join(parts, target)
        self.assertEqual(self.frame(target, .4), self.frame(parts[0], .4))
        self.assertEqual(self.frame(target, 1.5), self.frame(parts[1], .4))
        self.assertEqual([hashlib.sha256(p.read_bytes()).digest() for p in parts], before)
        self.assertAlmostEqual(float(inspect(target)['format']['duration']), 2.046, delta=.15)
        # Both audio and video compressed payloads survive byte for byte.
        def payload(path, stream):
            return subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path),
                '-map', f'0:{stream}', '-c', 'copy', '-f', 'data', 'pipe:1'])
        for stream in ('v:0', 'a:0'):
            self.assertEqual(payload(target, stream), b''.join(payload(p, stream) for p in parts))

    def test_rejects_different_settings_without_output(self):
        target = self.root / 'invalida.mkv'
        with self.assertRaisesRegex(ValueError, 'configurações'):
            join([self.parts[0], self.parts[2]], target)
        self.assertFalse(target.exists())

    def test_b_frames_preserve_presentation_times_and_decode(self):
        target = self.root / 'timestamps_corrigidos.mkv'
        source = self.root / 'bframes.mkv'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
            'testsrc2=s=160x120:r=60:d=1', '-c:v', 'libx264', '-bf', '2',
            '-g', '60', str(source)], check=True)
        second = self.root / 'bframes2.mkv'
        second.write_bytes(source.read_bytes())
        self.assertGreater(inspect(source)['streams'][0]['has_b_frames'], 0)
        join([source, second], target)
        self.assertTrue(target.is_file())
        inspect(target, check_timestamps=True)
        decoded = subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(target),
            '-fps_mode', 'passthrough', '-enc_time_base', 'demux', '-f', 'null', '-'],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
        self.assertEqual(decoded.stderr, b'')

    def test_hash_mismatch_never_publishes_output(self):
        target = self.root / 'conteudo_alterado.mkv'
        def changed_payload(path, fingerprints=None, **kwargs):
            data = inspect(path, fingerprints, **kwargs)
            if path.name == 'unida.mkv':
                fingerprints[0].update(b'changed packet payload')
            return data
        with patch('juntar_fitas.inspect', side_effect=changed_payload):
            with self.assertRaisesRegex(ValueError, 'hashes'):
                join(self.parts[:2], target)
        self.assertFalse(target.exists())

    def test_never_overwrites_or_duplicates(self):
        target = self.root / 'existente.mkv'
        target.write_bytes(b'preservar')
        with self.assertRaises(ValueError):
            join(self.parts[:2], target)
        self.assertEqual(target.read_bytes(), b'preservar')
        with self.assertRaises(ValueError):
            join([self.parts[0]] * 2, self.root / 'duplicada.mkv')

    def test_rejects_unfinished_file(self):
        broken = self.root / 'interrompida.mkv'
        broken.write_bytes(b'not a video')
        with self.assertRaises(subprocess.SubprocessError):
            join([self.parts[0], broken], self.root / 'quebrada.mkv')

    def test_gui_joins_selects_output_and_continues_automatically(self):
        with patch.object(fitas_gui, 'STATE', self.root / 'interface-test.json'):
            app = fitas_gui.App()
            app.withdraw()
            try:
                dialog = fitas_gui.JoinDialog(app)
                dialog.withdraw()
                dialog.parts = [str(p) for p in self.parts[:2]]
                dialog.refresh(1)
                dialog.move(-1)
                self.assertEqual(dialog.parts[0], str(self.parts[1]))
                dialog.destroy()
                app.start = Mock()
                target = self.root / 'interface_unida.mkv'
                app.start_join([str(p) for p in self.parts[:2]], str(target), True)
                deadline = time.monotonic() + 15
                while (app.running or not app.start.called) and time.monotonic() < deadline:
                    app.update()
                    time.sleep(.01)
                self.assertFalse(app.running)
                self.assertTrue(target.is_file())
                self.assertEqual(app.video.get(), str(target))
                self.assertEqual(app.status.get(), 'Gravações unidas!')
                app.start.assert_called_once_with()
            finally:
                app.destroy()


if __name__ == '__main__':
    unittest.main()
