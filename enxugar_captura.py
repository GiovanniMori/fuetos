"""Remove somente a sobra final detectada, preservando os pacotes originais."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import uuid


def info(path):
    return json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_format',
                                             '-show_streams', '-of', 'json', str(path)]))


def cutoff(report, margin=10, minimum=60):
    duration = float(report['duracao'])
    kept = report['manter']
    if not math.isfinite(duration) or duration <= 0 or margin < 0 or minimum <= 0:
        raise ValueError('Duração ou margem inválida.')
    if not kept:
        raise ValueError('Nenhuma cena útil confirmada; a captura não será alterada.')
    end = max(float(pair[1]) for pair in kept)
    if not 0 < end <= duration:
        raise ValueError('Plano de cortes inconsistente.')
    # Require an explicitly detected blank interval reaching the end, not just
    # the last dated scene (undated scenes must also be preserved).
    tail = any(a <= end + .001 and abs(b - duration) < .1 for a, b in report.get('remover', []))
    keep = min(duration, end + margin)
    return keep if tail and duration - keep >= minimum else None


def packet_hash(path, until=None):
    args = ['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path)]
    if until is not None:
        args += ['-t', str(until)]
    args += ['-map', '0:v?', '-map', '0:a?', '-c', 'copy', '-f', 'streamhash', '-hash', 'sha256', 'pipe:1']
    return subprocess.check_output(args).decode('ascii').strip()


def compact(plan, replace=False, require_exports=True):
    plan = plan.resolve(strict=True)
    report = json.loads(plan.read_text(encoding='utf-8'))
    until = cutoff(report)
    if until is None:
        print('Captura mantida: não há sobra final confirmada de pelo menos 1 minuto.', flush=True)
        return None
    source = Path(report['video']).resolve(strict=True)
    original = source.stat()
    if (original.st_size, original.st_mtime_ns) != (report['tamanho'], report['modificado_ns']):
        raise ValueError('A captura mudou desde a análise; não será substituída.')
    # Successful export is a prerequisite for discarding any captured packets.
    if require_exports:
        exports = json.loads((plan.parent / 'exportacao.json').read_text(encoding='utf-8'))['arquivos']
        if len(exports) != len(report['manter']) or not all(Path(e['arquivo']).is_file() for e in exports):
            raise ValueError('Os cortes ainda não foram concluídos; captura preservada.')
    if shutil.disk_usage(source.parent).free < original.st_size * until / report['duracao'] * 1.15 + 256 * 1024**2:
        raise ValueError('Sem espaço temporário para validar a captura reduzida. Original preservado.')
    tag = uuid.uuid4().hex[:10]
    temporary = source.with_name(source.stem + f'.enxugando_{tag}' + source.suffix)
    backup = source.with_name(source.stem + f'.antes_enxugar_{tag}' + source.suffix)
    corrected = source.with_name(source.stem + '_sem_sobra' + source.suffix)
    if not replace and corrected.exists():
        raise ValueError(f'O destino já existe: {corrected}')
    changed_reports = []
    print(f'Captura única: preservando os primeiros {until:.3f}s sem recodificar…', flush=True)
    try:
        subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-nostdin', '-n', '-i', str(source),
                        '-t', str(until), '-map', '0', '-c', 'copy', str(temporary)], check=True)
        metadata = info(temporary)
        duration = float(metadata['format']['duration'])
        if abs(duration - until) > 2 or duration < max(b for a, b in report['manter']):
            raise ValueError('A duração da captura reduzida não confere.')
        print('Validando os pacotes de áudio e vídeo da captura única…', flush=True)
        if packet_hash(source, until) != packet_hash(temporary):
            raise ValueError('Pacotes divergentes; a captura original será preservada.')
        if (source.stat().st_size, source.stat().st_mtime_ns) != (original.st_size, original.st_mtime_ns):
            raise ValueError('A captura foi modificada durante a validação.')
        if not replace:
            temporary.rename(corrected)
            print(f'Captura reduzida: {corrected}', flush=True)
            return corrected
        new_stat = temporary.stat()
        # Update only this plan and its parent plans, preserving the original
        # identity as audit data. This keeps re-export and reuse working.
        current = plan
        visited = set()
        while current and current not in visited:
            visited.add(current)
            old_bytes = current.read_bytes()
            data = json.loads(old_bytes)
            if Path(data['video']).resolve() != source:
                raise ValueError('Plano anterior aponta para outra captura.')
            data['captura_antes_de_enxugar'] = {k: data[k] for k in ('tamanho', 'modificado_ns', 'duracao')}
            data.update(tamanho=new_stat.st_size, modificado_ns=new_stat.st_mtime_ns, duracao=duration)
            for key in ('remover', 'intervalos_detectados'):
                data[key] = [[a, min(b, duration)] for a, b in data.get(key, []) if a < duration]
            staged = current.with_name(current.name + f'.{tag}.tmp')
            staged.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            changed_reports.append((current, staged, old_bytes))
            previous = data.get('plano_anterior')
            current = Path(previous).resolve(strict=True) if previous else None
        source.rename(backup)
        try:
            temporary.rename(source)
            for current, staged, _ in changed_reports:
                staged.replace(current)
        except BaseException:
            for current, _, old_bytes in changed_reports:
                current.write_bytes(old_bytes)
            os.replace(backup, source)
            raise
        # A verified replacement is now in place; remove only this job's backup.
        saved = original.st_size - source.stat().st_size
        backup.unlink()
        print(f'Captura original enxugada: {source} | liberados {saved / 1024**3:.2f} GiB', flush=True)
        return source
    finally:
        temporary.unlink(missing_ok=True)
        for _, staged, _ in changed_reports:
            staged.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plano', type=Path)
    parser.add_argument('--substituir', action='store_true', help='Substitui a captura longa após validar; sem a opção, cria _sem_sobra.')
    parser.add_argument('--somente-captura', action='store_true', help='Enxuga a captura usando o plano de análise, sem exigir cortes MP4 separados.')
    args = parser.parse_args()
    compact(args.plano, args.substituir, require_exports=not args.somente_captura)
