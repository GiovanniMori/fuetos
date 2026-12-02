"""Une capturas finalizadas da mesma fita, sem recodificar ou alterar as partes."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from fractions import Fraction
import shutil
import subprocess
import tempfile


def nearest(value):
    """Arredondamento de timestamps compatível com av_rescale_q."""
    return (value.numerator * 2 + value.denominator) // (2 * value.denominator) if value >= 0 else -nearest(-value)


def packet_audit(path, fingerprints=None, check_timestamps=False, presentation=None,
                 time_bases=None, offset=Fraction(0)):
    """Conta e verifica os pacotes em fluxo, sem carregar horas de vídeo na RAM.

    Cada hash agrega os SHA256 dos pacotes, em ordem, de uma faixa. O mesmo
    acumulador atravessa todas as partes para comparar com a faixa já unida.
    Timestamps não entram no hash: o remux pode corrigir DTS sem mudar conteúdo.
    """
    args = ['ffprobe', '-v', 'error', '-show_packets', '-show_entries',
            'packet=stream_index,pts,dts,data_hash:packet_side_data=', '-of', 'compact=p=0:nk=0']
    if fingerprints is not None:
        args += ['-show_data_hash', 'sha256']
    args.append(str(path))
    counts, last_dts = {}, {}
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors,
                              text=True, encoding='utf-8', errors='replace') as process:
            try:
                with process.stdout as output:
                    for line in output:
                        fields = dict(item.split('=', 1) for item in line.strip().split('|') if '=' in item)
                        if 'stream_index' not in fields:
                            continue
                        index = int(fields['stream_index'])
                        counts[index] = counts.get(index, 0) + 1
                        if presentation is not None:
                            if fields.get('pts', 'N/A') == 'N/A':
                                raise ValueError(f'Pacote sem tempo de apresentação: {path.name}.')
                            tb = time_bases[index]
                            pts = int(fields['pts']) + nearest(offset / tb)
                            milliseconds = nearest(pts * tb * 1000)
                            presentation.setdefault(index, hashlib.sha256()).update(f'{milliseconds};'.encode('ascii'))
                        if fingerprints is not None:
                            value = fields.get('data_hash', '')
                            if not value.startswith('SHA256:'):
                                raise ValueError(f'Pacote sem hash verificável: {path.name}.')
                            fingerprints.setdefault(index, hashlib.sha256()).update(bytes.fromhex(value[7:]))
                        if check_timestamps and fields.get('dts', 'N/A') != 'N/A':
                            dts = int(fields['dts'])
                            if index in last_dts and dts < last_dts[index]:
                                raise ValueError(f'Timestamps ainda fora de ordem na faixa {index}: {path.name}.')
                            last_dts[index] = dts
                code = process.wait()
                if code:
                    raise subprocess.CalledProcessError(code, args)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        errors.seek(0)
        diagnostic = errors.read().decode('utf-8', errors='replace').strip()
        if diagnostic:
            raise ValueError(f'Arquivo com erros de leitura: {path.name}\n{diagnostic[-1500:]}')
    return counts


def inspect(path, fingerprints=None, check_timestamps=False, presentation=None,
            timeline_start=None, reference_video_start=None):
    result = subprocess.run(['ffprobe', '-v', 'error',
        '-show_streams', '-show_format', '-show_data_hash', 'sha256', '-of', 'json', str(path)],
        capture_output=True, text=True, encoding='utf-8', errors='replace', check=True)
    if result.stderr.strip():
        raise ValueError(f'Arquivo com erros de leitura: {path.name}\n{result.stderr[-1500:]}')
    data = json.loads(result.stdout)
    duration = float(data['format'].get('duration', 0))
    streams = data['streams']
    if not math.isfinite(duration) or duration <= 0 or not any(s['codec_type'] == 'video' for s in streams):
        raise ValueError(f'Vídeo sem duração válida: {path.name}. Finalize a gravação primeiro.')
    if any(s['codec_type'] not in ('video', 'audio') for s in streams):
        raise ValueError(f'{path.name}: há faixas extras além de áudio/vídeo; união automática indisponível.')
    offset = Fraction(0) if timeline_start is None else timeline_start - Fraction(data['format'].get('start_time', '0'))
    if reference_video_start is not None:
        # AAC priming may make Matroska shift ALL streams by a few ms. Compare
        # the relative timeline, preserving the same offset for audio and video.
        video = next(s for s in streams if s['codec_type'] == 'video')
        offset = reference_video_start - Fraction(video.get('start_time', '0'))
    counts = packet_audit(path, fingerprints, check_timestamps, presentation,
                          {s['index']: Fraction(s['time_base']) for s in streams}, offset)
    for stream in streams:
        stream['nb_read_packets'] = counts.get(stream['index'], 0)
    if any(s['nb_read_packets'] <= 0 for s in streams):
        raise ValueError(f'Faixa vazia ou ilegível: {path.name}.')
    return data


def signature(data):
    fields = ('codec_type', 'codec_name', 'profile', 'level', 'width', 'height',
              'pix_fmt', 'sample_aspect_ratio', 'field_order', 'r_frame_rate', 'time_base',
              'sample_rate', 'channels', 'channel_layout', 'extradata_hash')
    return [tuple(stream.get(field) for field in fields) for stream in data['streams']]


def concat_path(path):
    value = path.resolve().as_posix()
    if '\n' in value or '\r' in value:
        raise ValueError('Nome de arquivo com quebra de linha não é aceito.')
    return "'" + value.replace("'", "'\\''") + "'"


def join(sources, destination):
    sources = [Path(p).resolve(strict=True) for p in sources]
    destination = Path(destination).resolve()
    if len(sources) < 2 or len(set(sources)) != len(sources):
        raise ValueError('Escolha pelo menos dois arquivos diferentes, na ordem de reprodução.')
    if any(not p.is_file() for p in sources):
        raise ValueError('Todas as partes precisam ser arquivos de vídeo finalizados.')
    if destination in sources or destination.exists():
        raise ValueError('O destino já existe. Escolha outro nome; nenhum arquivo será sobrescrito.')
    if destination.suffix.lower() != '.mkv':
        raise ValueError('Salve a fita unida como .mkv (sem recompressão).')
    original_stats = [(p.stat().st_size, p.stat().st_mtime_ns) for p in sources]
    destination.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(destination.parent).free < sum(s[0] for s in original_stats) * 1.05 + 64 * 1024**2:
        raise ValueError('Sem espaço livre para uma cópia completa da fita unida.')
    infos, source_hashes, source_pts = [], {}, {}
    timeline_start = Fraction(0)
    for index, source in enumerate(sources, 1):
        print(f'Conferindo parte {index}/{len(sources)}: {source.name}', flush=True)
        data = inspect(source, source_hashes, presentation=source_pts, timeline_start=timeline_start)
        if infos and signature(data) != signature(infos[0]):
            raise ValueError(f'{source.name}: configurações de áudio/vídeo diferentes da primeira parte. '
                             'Grave todas as partes com as mesmas configurações do OBS para unir sem perda.')
        infos.append(data)
        timeline_start += Fraction(data['format']['duration'])
    duration = sum(float(d['format']['duration']) for d in infos)
    with tempfile.TemporaryDirectory(prefix='.fuetos_unindo_', dir=destination.parent) as temp:
        folder = Path(temp)
        listing = folder / 'partes.ffconcat'
        listing.write_text('ffconcat version 1.0\n' + ''.join(
            f'file {concat_path(p)}\nduration {float(d["format"]["duration"]):.9f}\n'
            for p, d in zip(sources, infos)), encoding='utf-8')
        output = folder / 'unida.mkv'
        print('Unindo gravações sem recompressão…', flush=True)
        # OBS H.264 may change reorder depth after recording starts. Reserve
        # decode lead time and clamp DTS only; preserve PTS explicitly (setts
        # otherwise defaults PTS to DTS). Matroska stores presentation times.
        # Negative DTS are allowed so the muxer does not shift all PTS/audio.
        # Full packet and PTS hashes below reject any content/timeline changes.
        dts_filter = r'setts=pts=PTS:dts=max(if(eq(DTS\,NOPTS)\,PTS\,DTS)-1/TB\,PREV_OUTDTS+1)'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-xerror',
            '-nostdin', '-n', '-f', 'concat', '-safe', '0', '-auto_convert', '0', '-i', str(listing),
            '-map', '0', '-c', 'copy', '-map_metadata', '-1', '-map_chapters', '-1',
            '-bsf:v', dts_filter, '-avoid_negative_ts', 'disabled',
            '-progress', 'pipe:1', '-nostats', str(output)], check=True)
        print('Validando duração, timestamps e hashes de todos os pacotes…', flush=True)
        merged_hashes, merged_pts = {}, {}
        first_video = next(s for s in infos[0]['streams'] if s['codec_type'] == 'video')
        first_pts = Fraction(first_video.get('start_time', '0')) - Fraction(infos[0]['format'].get('start_time', '0'))
        merged = inspect(output, merged_hashes, check_timestamps=True,
                         presentation=merged_pts, reference_video_start=first_pts)
        expected = [sum(int(d['streams'][i]['nb_read_packets']) for d in infos)
                    for i in range(len(infos[0]['streams']))]
        actual = [int(s['nb_read_packets']) for s in merged['streams']]
        if actual != expected or abs(float(merged['format']['duration']) - duration) > max(1, len(sources) * .1):
            raise ValueError('A união não passou na validação de duração/pacotes. Partes originais preservadas.')
        if {i: h.digest() for i, h in source_hashes.items()} != {i: h.digest() for i, h in merged_hashes.items()}:
            raise ValueError('Os hashes dos pacotes não conferem. A união não será publicada; originais preservados.')
        if {i: h.digest() for i, h in source_pts.items()} != {i: h.digest() for i, h in merged_pts.items()}:
            raise ValueError('Os tempos de apresentação mudaram. A união não será publicada; originais preservados.')
        if original_stats != [(p.stat().st_size, p.stat().st_mtime_ns) for p in sources]:
            raise ValueError('Uma gravação mudou durante a união. Pare o OBS antes de juntar.')
        # Windows rename refuses to replace a file created after the initial check.
        if os.name == 'nt':
            output.rename(destination)
        else:
            os.link(output, destination)
    print(f'Fita unida: {destination}', flush=True)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('partes', nargs='+', type=Path, help='Partes em ordem de reprodução')
    parser.add_argument('--saida', required=True, type=Path)
    args = parser.parse_args()
    try:
        join(args.partes, args.saida)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Não foi possível juntar: {error}\n')


if __name__ == '__main__':
    main()
