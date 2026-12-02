"""Remove intervalos internos longos, sem recodificar e remapeando os planos."""
from __future__ import annotations

import argparse
import bisect
import csv
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

from enxugar_captura import info


def keyframes(source, start, end):
    result = subprocess.check_output(['ffprobe', '-v', 'error', '-skip_frame', 'nokey',
        '-read_intervals', f'{max(0, start):.6f}%{end:.6f}', '-select_streams', 'v:0',
        '-show_frames', '-show_entries', 'frame=best_effort_timestamp_time', '-of', 'json', str(source)])
    return sorted(float(frame['best_effort_timestamp_time']) for frame in json.loads(result)['frames']
                  if 'best_effort_timestamp_time' in frame)


def plan_removals(report, minimum=60, margin=10):
    duration = float(report['duracao'])
    if not math.isfinite(duration) or minimum <= 2 * margin or margin < 0:
        raise ValueError('Parâmetros de intervalo inválidos.')
    result = []
    for a, b in report.get('remover', []):
        # Only interior blanks; the existing tail compactor handles the end.
        if 0 < a < b < duration - .1 and b - a >= minimum:
            result.append((a + margin, b - margin))
    return result


def remap_time(value, removed):
    return value - sum(max(0, min(value, b) - a) for a, b in removed if value > a)


def remap_report(data, removed, duration, stat):
    data = json.loads(json.dumps(data))
    data['captura_antes_dos_intervalos'] = {key: data[key] for key in ('duracao', 'tamanho', 'modificado_ns')}
    data['intervalos_internos_removidos'] = [list(pair) for pair in removed]
    data.update(duracao=duration, tamanho=stat.st_size, modificado_ns=stat.st_mtime_ns)
    for key in ('manter', 'remover', 'intervalos_detectados'):
        pairs = [[remap_time(a, removed), remap_time(b, removed)] for a, b in data.get(key, [])]
        data[key] = [[round(a, 6), round(b, 6)] for a, b in pairs if b - a > .001]
    for label in data.get('metadados_trechos', []):
        for key in ('inicio', 'fim'):
            label[key] = round(remap_time(label[key], removed), 6)
    for key in ('cenas_candidatas', 'cortes_de_cena', 'saltos_de_relogio'):
        for item in data.get(key, []):
            for name in ('tempo', 'inicio', 'fim'):
                if isinstance(item.get(name), (int, float)):
                    item[name] = round(remap_time(item[name], removed), 6)
    return data


def streamhash(args):
    return subprocess.check_output(['ffmpeg', '-v', 'error', '-nostdin', *args,
        '-map', '0:v?', '-map', '0:a?', '-c', 'copy', '-f', 'streamhash', '-hash', 'sha256', 'pipe:1']).strip()


def remap_csv(raw, removed, tape=None):
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')), delimiter=';')
    fields = reader.fieldnames
    if not fields:
        return raw
    rows = list(reader)
    def seconds(value):
        if ':' in value:
            h, m, s = value.split(':')
            return float(h) * 3600 + float(m) * 60 + float(s)
        return float(value)
    def clock(value):
        ms = round(value * 1000)
        return f'{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02}.{ms%1000:03}'
    time_fields = {'inicio', 'fim', 'tempo', 'segundos', 'tempo_video', 'inicio_video', 'fim_video'}
    for row in rows:
        if tape and row.get('fita') != tape:
            continue
        for field in time_fields.intersection(fields):
            value = row.get(field, '')
            if value:
                converted = remap_time(seconds(value), removed)
                row[field] = clock(converted) if ':' in value else str(round(converted, 6))
        if all(row.get(key) for key in ('inicio', 'fim', 'duracao_segundos')):
            row['duracao_segundos'] = str(round(seconds(row['fim']) - seconds(row['inicio']), 3))
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fields, delimiter=';')
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode('utf-8-sig')


def related_plans(plan, source, original):
    roots = {plan.parent}
    # Bounded project report roots, not whole disks or personal folders.
    if Path('E:/Fuetos_processamento').is_dir():
        roots.add(Path('E:/Fuetos_processamento'))
        roots.update(Path('E:/').glob('*_cortes'))
    found = {}
    for root in roots:
        for path in root.rglob('plano.json'):
            raw = path.read_bytes()
            data = json.loads(raw)
            if Path(data.get('video', '')).resolve() != source:
                continue
            if (data.get('tamanho'), data.get('modificado_ns')) == (original.st_size, original.st_mtime_ns):
                found[path.resolve()] = (raw, data)
    if plan not in found:
        raise ValueError('O plano não corresponde à captura atual.')
    return found


def compact_internal(plan, replace=False, minimum=60, margin=10):
    # Serialize replacement jobs: catalogs may contain rows from multiple tapes.
    if not replace:
        return _compact_internal(plan, replace, minimum, margin)
    import msvcrt
    with (Path(tempfile.gettempdir()) / 'fuetos_intervalos.lock').open('a+b') as lock:
        if lock.tell() == 0:
            lock.write(b'0')
            lock.flush()
        deadline = time.monotonic() + 1800
        while True:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise ValueError('Outra compactação continua em andamento.')
                time.sleep(.2)
        try:
            return _compact_internal(plan, replace, minimum, margin)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _compact_internal(plan, replace=False, minimum=60, margin=10):
    plan = plan.resolve(strict=True)
    report = json.loads(plan.read_text(encoding='utf-8'))
    candidates = plan_removals(report, minimum, margin)
    if not candidates:
        print('Sem intervalos internos vazios de pelo menos 1 minuto.', flush=True)
        return None
    source = Path(report['video']).resolve(strict=True)
    original = source.stat()
    if (original.st_size, original.st_mtime_ns) != (report['tamanho'], report['modificado_ns']):
        raise ValueError('Captura modificada desde a análise.')
    if source.suffix.lower() != '.mkv':
        raise ValueError('Esta compactação sem recodificar requer captura MKV.')
    removed = []
    for a, b in candidates:
        frames = keyframes(source, a - 5, b + 5)
        left = bisect.bisect_left(frames, a)
        right = bisect.bisect_right(frames, b) - 1
        if left < right:
            removed.append((frames[left], frames[right]))
    if not removed:
        print('Sem bordas seguras em quadros-chave; captura preservada.', flush=True)
        return None
    # No retained scene or its camera timestamp may fall inside a removal.
    if any(max(a, x) < min(b, y) for a, b in removed for x, y in report['manter']):
        raise ValueError('Um intervalo alcança uma cena mantida; captura preservada.')
    duration = float(report['duracao'])
    spans, cursor = [], 0.0
    for a, b in removed:
        spans.append((cursor, a))
        cursor = b
    spans.append((cursor, duration))
    expected_duration = sum(b - a for a, b in spans)
    if shutil.disk_usage(source.parent).free < original.st_size + 256 * 1024**2:
        raise ValueError('Sem espaço temporário para validar a captura montada.')
    reports = related_plans(plan, source, original)
    tag = uuid.uuid4().hex[:10]
    target = source.with_name(source.stem + '_sem_intervalos.mkv')
    if not replace and target.exists():
        raise ValueError(f'O destino já existe: {target}')
    backup = source.with_name(source.stem + f'.antes_intervalos_{tag}.mkv')
    changes = []
    with tempfile.TemporaryDirectory(prefix='intervalos_', dir=source.parent) as temp:
        temp = Path(temp)
        script = temp / 'lista.ffconcat'
        # ffconcat is its own quoting language; source filenames are escaped.
        quoted = str(source).replace('\\', '/').replace("'", "'\\''")
        lines = ['ffconcat version 1.0']
        for a, b in spans:
            lines += [f"file '{quoted}'", f'inpoint {a:.6f}', f'outpoint {b:.6f}', f'duration {b-a:.6f}']
        script.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        assembled = temp / 'captura.mkv'
        input_args = ['-f', 'concat', '-safe', '0', '-auto_convert', '0', '-i', str(script)]
        print(f'{source.name}: removendo {len(removed)} intervalo(s), {duration-expected_duration:.1f}s; sem recodificar.', flush=True)
        subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-nostdin', '-n', *input_args,
                        '-map', '0', '-c', 'copy', str(assembled)], check=True)
        actual = float(info(assembled)['format']['duration'])
        if abs(actual - expected_duration) > .15:
            raise ValueError('Duração da montagem divergiu; captura preservada.')
        print('Validando os pacotes de áudio e vídeo dos trechos preservados…', flush=True)
        if streamhash(input_args) != streamhash(['-i', str(assembled)]):
            raise ValueError('Os pacotes da montagem não conferem; captura preservada.')
        if (source.stat().st_size, source.stat().st_mtime_ns) != (original.st_size, original.st_mtime_ns):
            raise ValueError('A captura mudou durante a montagem.')
        if not replace:
            assembled.rename(target)
            return target
        stat = assembled.stat()
        for path, (raw, data) in reports.items():
            updated = remap_report(data, removed, actual, stat)
            staged = path.with_name(path.name + f'.{tag}.tmp')
            staged.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding='utf-8')
            changes.append((path, staged, raw))
        csv_files = {p for path in reports for p in path.parent.glob('*.csv') if '_antes_' not in p.name}
        catalogs = {Path.home() / 'Videos' / 'catalogo_fitas.csv',
                    Path('E:/videos/catalogo_fitas.csv'), source.parent / 'catalogo_fitas.csv'}
        csv_files.update(p for p in catalogs if p.is_file())
        for path in csv_files:
            raw = path.read_bytes()
            updated = remap_csv(raw, removed, source.stem if path in catalogs else None)
            staged = path.with_name(path.name + f'.{tag}.tmp')
            staged.write_bytes(updated)
            changes.append((path, staged, raw))
        # Persist an old-to-new timeline and the exact old plans before replacing.
        audit = source.parent / 'relatorios' / f'{source.stem}_intervalos_{tag}'
        audit.mkdir(parents=True, exist_ok=False)
        (audit / 'mapa.json').write_text(json.dumps({'origem': str(source), 'intervalos_removidos': removed,
            'duracao_anterior': duration, 'duracao_nova': actual,
            'planos': [str(p) for p in reports]}, ensure_ascii=False, indent=2), encoding='utf-8')
        for index, (path, _, raw) in enumerate(changes):
            (audit / f'anterior_{index:03}_{path.name}').write_bytes(raw)
        source.rename(backup)
        try:
            assembled.rename(source)
            for path, staged, _ in changes:
                staged.replace(path)
        except BaseException:
            for path, _, raw in changes:
                path.write_bytes(raw)
            backup.replace(source)
            raise
        finally:
            for _, staged, _ in changes:
                staged.unlink(missing_ok=True)
        saved = original.st_size - source.stat().st_size
        backup.unlink()
        print(f'Pronto: {source} | removidos {duration-actual:.1f}s | liberados {saved/1024**2:.1f} MiB', flush=True)
        return source


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plano', type=Path)
    parser.add_argument('--substituir', action='store_true')
    args = parser.parse_args()
    compact_internal(args.plano, args.substituir)
