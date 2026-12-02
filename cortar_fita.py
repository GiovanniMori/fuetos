#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3", "tzdata>=2025"]
# ///
"""Separa capturas de fita por intervalos pretos/azuis e, opcionalmente, cenas."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime
from pathlib import Path

import numpy as np

WIDTH, HEIGHT = 160, 90
SCENE_LOG = re.compile(r"lavfi\.scd\.score:\s*([\d.eE+-]+),\s*lavfi\.scd\.time:\s*([\d.eE+-]+)")


def tool(name: str) -> str:
    executable = shutil.which(name)
    if not executable:
        raise ValueError(f"{name} não encontrado no PATH. Instale o FFmpeg e reabra o terminal.")
    return executable


def timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    return f"{hours:02}:{minutes:02}:{remainder / 1000:06.3f}"


def probe(source: Path) -> float:
    result = subprocess.run(
        [tool("ffprobe"), "-v", "error", "-show_format", "-show_streams", "-of", "json", str(source)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    info = json.loads(result.stdout)
    if not any(s.get("codec_type") == "video" for s in info["streams"]):
        raise ValueError("O arquivo não contém uma faixa de vídeo.")
    duration = float(info.get("format", {}).get("duration", 0))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Duração indisponível. Finalize a gravação no OBS antes de analisar.")
    return duration


def classify(frame: bytes, black_level: int, fraction: float, blue: bool) -> bool:
    """Heurística visual; não usa áudio, movimento ou reconhecimento de cenas."""
    pixels = np.frombuffer(frame, dtype=np.uint8).reshape(-1, 3)
    black = np.count_nonzero(np.all(pixels <= black_level, axis=1)) / len(pixels)
    if black >= fraction:
        return True
    if not blue:
        return False
    red, green, b = pixels[:, 0], pixels[:, 1], pixels[:, 2]
    blue_pixels = (b >= 70) & (b > red * 1.6) & (b > green * 1.25)
    return bool(np.count_nonzero(blue_pixels) / len(pixels) >= fraction)


def read_frame(pipe, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        data = pipe.read(size - len(chunks))
        if not data:
            break
        chunks.extend(data)
    if chunks and len(chunks) != size:
        raise ValueError("FFmpeg encerrou com um quadro incompleto.")
    return bytes(chunks)


def scan_chunk(source, offset, length, args, cancelled, update, decoder_threads):
    scenes_enabled = getattr(args, "cenas", False)
    # Contexto anterior permite detectar uma cena que comece exatamente na
    # divisão dos blocos. O contexto não entra nos resultados de preto/azul.
    overlap = math.ceil(args.fps) / args.fps if scenes_enabled else 0
    seek = max(0.0, offset - overlap)
    lead = offset - seek
    filters = ["setpts=PTS-STARTPTS"]
    if not scenes_enabled:
        filters.append(f"fps=fps={args.fps}:start_time=0")
    if args.crop:
        filters.append(f"crop={args.crop}")
    filters.append(f"scale={WIDTH}:{HEIGHT}")
    if scenes_enabled:
        # Executado antes de fps: examina todos os quadros, sem limitar os cortes
        # de cena à amostragem de 2 FPS usada para detectar telas vazias.
        filters.extend([f"scdet=threshold={args.limiar_cena}", f"trim=start={lead}",
                        "setpts=PTS-STARTPTS", f"fps=fps={args.fps}:start_time=0"])
    filters.append("format=rgb24")
    command = [tool("ffmpeg"), "-hide_banner", "-nostats", "-loglevel",
               "info" if scenes_enabled else "error", "-nostdin",
               "-threads", str(decoder_threads),
               "-ss", str(seek), "-i", str(source), "-t", str(length),
               "-filter_threads", "1", "-map", "0:v:0", "-an", "-sn", "-dn",
               "-vf", ",".join(filters), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    samples = bytearray()

    # Arquivo temporário evita bloquear os pipes quando o FFmpeg escreve erros.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
        try:
            while True:
                if cancelled.is_set():
                    return samples, []
                frame = read_frame(process.stdout, WIDTH * HEIGHT * 3)
                if not frame:
                    break
                blank = classify(frame, args.limiar_preto, args.proporcao, not args.somente_preto)
                samples.append(blank)
                update(min(len(samples) / args.fps, length))
            returncode = process.wait()
            if returncode:
                errors.seek(0)
                raise ValueError(errors.read().decode("utf-8", errors="replace")[-4000:])
            if not samples:
                raise ValueError("Nenhum quadro foi decodificado.")
            scenes = []
            if scenes_enabled:
                errors.seek(0)
                for line in errors:
                    match = SCENE_LOG.search(line.decode("utf-8", errors="replace"))
                    if match:
                        score, position = map(float, match.groups())
                        position += seek
                        if offset <= position < offset + length:
                            scenes.append({"tempo": position, "score": score})
            update(length)
            return samples, scenes
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdout.close()


def detect(source: Path, duration: float, args, scene_candidates=None) -> list[list[float]]:
    # Divisões na grade de amostragem; a duração mínima só é aplicada após unir
    # os resultados, para não perder um intervalo que atravesse dois blocos.
    block_samples = max(1, round(120 * args.fps))
    block_duration = block_samples / args.fps
    chunks = []
    index = 0
    while index * block_duration < duration:
        offset = index * block_duration
        length = min(block_duration, duration - offset)
        # A duração do contêiner pode exceder a do vídeo por alguns ms.
        # Não cria um processo só para uma sobra menor que um quadro amostrado.
        if chunks and length < max(1, 1 / args.fps):
            previous_offset, previous_length = chunks[-1]
            chunks[-1] = (previous_offset, previous_length + length)
            break
        chunks.append((offset, length))
        index += 1
    workers = min(args.workers, len(chunks))
    progress = [0.0] * len(chunks)
    results = {}
    lock = threading.Lock()
    cancelled = threading.Event()
    started = time.monotonic()
    last_print = started - 5

    def updater(index):
        def update(seconds):
            with lock:
                progress[index] = seconds
        return update

    def print_progress(force=False):
        nonlocal last_print
        now = time.monotonic()
        if not force and now - last_print < 5:
            return
        last_print = now
        with lock:
            analyzed = min(sum(progress), duration)
        elapsed = now - started
        speed = analyzed / elapsed if elapsed else 0
        remaining = timestamp((duration - analyzed) / speed) if speed > 0 else "calculando"
        print(f"{100 * analyzed / duration:5.1f}% | vídeo analisado {timestamp(analyzed)} / "
              f"{timestamp(duration)} | decorrido {timestamp(elapsed)} | "
              f"{speed:.1f}x | falta ~{remaining}", flush=True)

    print(f"Análise com {workers} processo(s) FFmpeg em paralelo. Progresso soma os blocos.", flush=True)
    executor = ThreadPoolExecutor(max_workers=workers)
    pending = {}
    next_chunk = 0
    try:
        # Limita os trabalhos em voo; uma falha não inicia dezenas de processos.
        while next_chunk < len(chunks) or pending:
            while next_chunk < len(chunks) and len(pending) < workers:
                offset, length = chunks[next_chunk]
                future = executor.submit(scan_chunk, source, offset, length, args,
                                         cancelled, updater(next_chunk),
                                         max(2, (os.cpu_count() or 2) // workers))
                pending[future] = next_chunk
                next_chunk += 1
            completed, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            for future in completed:
                chunk_index = pending.pop(future)
                results[chunk_index] = future.result()
            if pending:
                print_progress()
        print_progress(force=True)
    finally:
        cancelled.set()
        executor.shutdown(wait=True, cancel_futures=True)

    intervals = []
    start = None
    for chunk_index, (offset, length) in enumerate(chunks):
        samples, scenes = results[chunk_index]
        if scene_candidates is not None:
            scene_candidates.extend(scenes)
        for sample, blank in enumerate(samples):
            position = min(offset + sample / args.fps, offset + length)
            if blank and start is None:
                start = position
            elif not blank and start is not None:
                if position - start >= args.min_intervalo:
                    intervals.append([start, position])
                start = None
    if start is not None and duration - start >= args.min_intervalo:
        intervals.append([start, duration])
    return intervals


def plan_segments(duration: float, blanks: list[list[float]], margin: float):
    removed = []
    for start, end in blanks:
        left = start + margin if start > 0 else 0.0
        right = end - margin if end < duration else duration
        if right > left:
            removed.append([left, right])
    kept = []
    cursor = 0.0
    for start, end in removed:
        if start > cursor:
            kept.append([cursor, start])
        cursor = end
    if cursor < duration:
        kept.append([cursor, duration])
    return kept, removed


def split_scenes(kept, blanks, candidates, minimum, blank_tolerance):
    """Divide sem descartar conteúdo; rejeita cortes perto de telas vazias."""
    unique = {}
    for candidate in candidates:
        position = candidate["tempo"]
        key = round(position, 6)
        if key not in unique or candidate["score"] > unique[key]["score"]:
            unique[key] = candidate
    output, accepted = [], []
    for start, end in kept:
        possible = [candidate for candidate in unique.values()
                    if start + minimum <= candidate["tempo"] <= end - minimum
                    and not any(a - blank_tolerance <= candidate["tempo"] <= b + blank_tolerance
                                for a, b in blanks)]
        # Entre cortes próximos, prefere a mudança mais forte. Isso limita
        # fragmentos curtos provocados por ruído, flashes e movimentos rápidos.
        chosen = []
        for candidate in sorted(possible, key=lambda item: (-item["score"], item["tempo"])):
            if all(abs(candidate["tempo"] - other["tempo"]) >= minimum for other in chosen):
                chosen.append(candidate)
        cursor = start
        for candidate in sorted(chosen, key=lambda item: item["tempo"]):
            position = candidate["tempo"]
            output.append([cursor, position])
            accepted.append(candidate)
            cursor = position
        output.append([cursor, end])
    return output, accepted


def analyze(args):
    source = args.video.expanduser().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Informe um arquivo de vídeo.")
    duration = probe(source)
    if args.min_intervalo <= 2 * args.margem:
        raise ValueError("--min-intervalo deve ser maior que duas vezes --margem.")
    print("Analisando imagem; áudio não será usado para decidir os cortes.", flush=True)
    scene_candidates = []
    blanks = detect(source, duration, args, scene_candidates)
    kept, removed = plan_segments(duration, blanks, args.margem)
    scene_cuts = []
    if args.cenas:
        kept, scene_cuts = split_scenes(kept, blanks, scene_candidates, args.min_cena,
                                       max(args.margem, 1 / args.fps))
        print(f"Mudanças de cena: {len(scene_candidates)} candidata(s), "
              f"{len(scene_cuts)} corte(s) após filtrar duração e telas vazias.", flush=True)
    folder = args.saida.expanduser().resolve() if args.saida else source.parent / f"{source.stem}_cortes"
    folder.mkdir(parents=True, exist_ok=True)
    # Uma pasta exclusiva por análise preserva relatórios e exportações anteriores.
    run = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d_%H%M%S_"), dir=folder))
    stat = source.stat()
    report = {
        "versao": 1, "video": str(source), "tamanho": stat.st_size,
        "modificado_ns": stat.st_mtime_ns, "duracao": duration,
        "configuracao": {key: value for key, value in vars(args).items()
                         if key not in {"handler", "video", "saida", "comando"}},
        "intervalos_detectados": blanks, "remover": removed, "manter": kept,
        "cenas_candidatas": scene_candidates, "cortes_de_cena": scene_cuts,
    }
    target = run / "plano.json"
    target.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    with (run / "tempos.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["acao", "inicio", "fim", "duracao_segundos"])
        for action, intervals in [("manter", kept), ("remover", removed)]:
            for start, end in intervals:
                writer.writerow([action, timestamp(start), timestamp(end), round(end - start, 3)])
    print(f"\n{len(kept)} trecho(s) para exportar; {timestamp(sum(b - a for a, b in removed))} para remover.")
    print(f"Relatório: {run / 'tempos.csv'}")
    if args.cenas:
        with (run / "cenas.csv").open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(["tempo", "segundos", "intensidade", "usado_no_corte"])
            accepted_times = {item["tempo"] for item in scene_cuts}
            for candidate in sorted(scene_candidates, key=lambda item: item["tempo"]):
                position = candidate["tempo"]
                writer.writerow([timestamp(position), position, candidate["score"],
                                 "sim" if position in accepted_times else "nao"])
        print(f"Mudanças de cena: {run / 'cenas.csv'}")
    if args.comando != "cortar" and not getattr(args, "datas", False):
        if shutil.which("uv"):
            print(f'Para exportar: uv run --python 3.12 "{Path(__file__).resolve()}" exportar "{target}"')
        else:
            print(f'Para exportar no PowerShell: & "{sys.executable}" "{Path(__file__).resolve()}" exportar "{target}"')
    if not removed and not scene_cuts:
        print("Nenhum intervalo correspondeu aos critérios: o plano mantém o vídeo inteiro.")
    if not kept:
        print("Toda a imagem correspondeu aos critérios. Revise os parâmetros antes de continuar.")
    if getattr(args, "datas", False):
        return organize_dates(target, args)
    return target


def organize_dates(plan, args):
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("A leitura de datas requer uv para instalar o OCR separadamente. Instale uv ou execute organizar_datas.py com suas dependências.")
    with tempfile.TemporaryDirectory(prefix="fita_data_resultado_") as temporary:
        result = Path(temporary) / "resultado.txt"
        command = [uv, "run", "--python", "3.12", str(Path(__file__).with_name("organizar_datas.py")),
                   str(plan), "--resultado", str(result),
                   "--intervalo", str(args.intervalo_ocr), "--salto", str(args.salto_relogio)]
        if args.fita:
            command.extend(["--fita", args.fita])
        subprocess.run(command, check=True)
        return Path(result.read_text(encoding="utf-8"))


def date_existing(args):
    plan = organize_dates(args.plano, args)
    if args.exportar:
        export(argparse.Namespace(plano=plan, crf=args.crf, preset=args.preset,
                                  reexportar=args.reexportar, assuntos=args.assuntos,
                                  fuso=args.fuso, sem_hora=args.sem_hora))
    else:
        print(f'Para exportar: uv run --python 3.12 "{Path(__file__).resolve()}" exportar "{plan}"')


def cut(args):
    report_path = analyze(args)
    export(argparse.Namespace(plano=report_path, crf=args.crf, preset=args.preset,
                              reexportar=args.reexportar, assuntos=args.assuntos,
                              fuso=args.fuso, sem_hora=args.sem_hora))


def output_target(report, folder, index, start, end):
    labels = report.get("metadados_trechos")
    if labels is None:
        return folder / f"parte_{index:03}.mp4"
    if len(labels) != len(report["manter"]):
        raise ValueError("Os metadados de datas não correspondem à quantidade de trechos.")
    label = labels[index - 1]
    if abs(label["inicio"] - start) > 0.001 or abs(label["fim"] - end) > 0.001:
        raise ValueError("Os tempos do plano foram editados após a leitura das datas. Gere os metadados novamente.")
    tape = label["fita"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", tape):
        raise ValueError("Identificação de fita inválida no plano.")
    date = label.get("data")
    if not date:
        return folder / "data_desconhecida" / f"{tape}_parte_{index:03}.mp4"
    parsed = datetime.strptime(date, "%Y-%m-%d")
    date = parsed.strftime("%Y-%m-%d")
    clock = label.get("data_hora_inicio_estimada")
    if clock:
        parsed_clock = datetime.fromisoformat(clock)
        if parsed_clock.date() != parsed.date():
            raise ValueError("Data e horário inconsistentes no plano.")
        clock = parsed_clock.strftime("%H-%M-%S")
    else:
        clock = "sem_hora"
    return folder / str(parsed.year) / date / f"{date}_{clock}_{tape}_parte_{index:03}.mp4"


def previous_exports(report):
    found = {}
    previous = report.get("plano_anterior")
    visited = set()
    while previous and previous not in visited and len(visited) < 10:
        visited.add(previous)
        path = Path(previous)
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            if any(old.get(key) != report.get(key) for key in ("video", "tamanho", "modificado_ns")):
                break
            for index, (start, end) in enumerate(old["manter"], 1):
                target = output_target(old, path.parent / "videos", index, start, end)
                if target.is_file() and target.stat().st_size:
                    found.setdefault((round(start, 6), round(end, 6)), target)
            previous = old.get("plano_anterior")
        except (OSError, ValueError, KeyError, TypeError):
            break
    return found


def reuse_export(source, target, expected_duration):
    try:
        if abs(probe(source) - expected_duration) > 0.3:
            return False
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    try:
        # Mesmo disco: novo nome para os mesmos dados, sem perda ou recodificação.
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        # Outro disco ou sistema sem hard links: cópia exclusiva, sem sobrescrever.
        with target.open("xb") as output:
            try:
                with source.open("rb") as input_file:
                    shutil.copyfileobj(input_file, output, length=1024 * 1024)
            except BaseException:
                output.close()
                target.unlink(missing_ok=True)
                raise
    return True


def export(args):
    report_path = args.plano.expanduser().resolve(strict=True)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if getattr(args, "assuntos", False) and not report.get("metadados_trechos"):
        raise ValueError("Para agrupar somente as partes desconhecidas, execute a leitura de datas primeiro (--datas).")
    if report.get("versao") != 1:
        raise ValueError("Versão de plano não suportada.")
    source = Path(report["video"]).resolve(strict=True)
    stat = source.stat()
    if stat.st_size != report["tamanho"] or stat.st_mtime_ns != report["modificado_ns"]:
        raise ValueError("O vídeo foi alterado desde a análise. Analise novamente.")
    duration = report["duracao"]
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Duração inválida no plano.")
    previous_end = 0.0
    for segment in report["manter"]:
        start, end = segment
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in segment):
            raise ValueError("Tempo inválido no plano.")
        if not 0 <= previous_end <= start < end <= duration:
            raise ValueError("Intervalos fora de ordem ou fora da duração do vídeo.")
        previous_end = end
    ffmpeg = tool("ffmpeg")
    if not report["manter"]:
        print("Não há trechos para exportar. Revise o relatório.")
        return
    folder = report_path.parent / "videos"
    folder.mkdir(exist_ok=True)
    previous = {} if getattr(args, "reexportar", False) else previous_exports(report)
    labels = report.get("metadados_trechos")
    stamps = [None] * len(report["manter"])
    if labels is not None:
        from zoneinfo import ZoneInfo
        from preparar_google_fotos import filming_time, inspect, metadata_options, stamp_copy, validate_stamp
        zone = ZoneInfo(getattr(args, "fuso", "America/Sao_Paulo"))
        policy = getattr(args, "sem_hora", "meio-dia")
        if len(labels) != len(stamps):
            raise ValueError("Quantidade de metadados diferente da quantidade de cortes.")
        # Valida todas as datas antes de começar a gerar arquivos.
        stamps = [filming_time(label, zone, policy) for label in labels]
        print("Datas conhecidas serão gravadas nos metadados dos próprios MP4s.", flush=True)
    results = []

    def finish_part(index, target, action):
        stamp = stamps[index - 1]
        if stamp and action != "reaproveitado":
            instant = datetime.fromisoformat(stamp["utc"].replace("Z", "+00:00")).timestamp()
            os.utime(target, (instant, instant))
        results.append({"parte": index, "arquivo": str(target), "metadados": stamp, "acao": action})
        if labels is not None:
            from organizar_datas import atomic_json
            atomic_json(report_path.parent / "exportacao.json", {
                "versao": 1, "plano": str(report_path), "arquivos": results,
                "sem_hora": policy, "fuso": zone.key, "enviado_ao_google": False})

    for index, (start, end) in enumerate(report["manter"], 1):
        target = output_target(report, folder, index, start, end)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError(f"Arquivo já existe: {target}. Não será sobrescrito.")
        existing = previous.get((round(start, 6), round(end, 6)))
        stamp = stamps[index - 1]
        existing_valid = False
        if existing and stamp:
            try:
                existing_valid = abs(probe(existing) - (end - start)) <= 0.3
            except (OSError, ValueError, subprocess.CalledProcessError):
                pass
        if existing_valid:
            try:
                validate_stamp(inspect(existing), stamp, target.stem)
                current_metadata = True
            except (OSError, ValueError, subprocess.CalledProcessError):
                current_metadata = False
            if not current_metadata:
                # Nunca altera o MP4 anterior ou um hard link compartilhado.
                # Reempacota uma cópia independente, preservando os pacotes.
                stamp_copy(existing, target, stamp)
                finish_part(index, target, "reaproveitado_com_metadados_atualizados")
                print(f"[{index}/{len(report['manter'])}] Data interna atualizada sem recodificar: {target}", flush=True)
                continue
        if existing and reuse_export(existing, target, end - start):
            finish_part(index, target, "reaproveitado")
            print(f"[{index}/{len(report['manter'])}] Reaproveitado sem recodificar: {target}", flush=True)
            continue
        temporary = target.with_name(target.stem + ".incompleto.mp4")
        print(f"\nExportando {index}/{len(report['manter'])}: {timestamp(start)} até {timestamp(end)}", flush=True)
        command = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-nostdin", "-n",
                   "-ss", str(start), "-i", str(source), "-t", str(end - start),
                   "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn",
                   "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"]
        command.extend(metadata_options(stamp, target.stem) if stamp else ["-movflags", "+faststart"])
        command.append(str(temporary))
        subprocess.run(command, check=True)
        if stamp:
            validate_stamp(inspect(temporary), stamp, target.stem)
        temporary.rename(target)
        finish_part(index, target, "corte_exportado_com_data" if stamp else "corte_exportado_sem_data")
    print(f"\nPronto! Vídeos em: {folder}\nO arquivo original foi preservado.")
    if labels is not None:
        known = sum(stamp is not None for stamp in stamps)
        print(f"Prontos para enviar: {known} MP4(s) com data interna e {len(stamps) - known} sem data de filmagem atribuída.", flush=True)
    if getattr(args, "assuntos", False):
        subprocess.run([tool("uv"), "run", "--python", "3.12", str(Path(__file__).with_name("agrupar_assuntos.py")),
                        str(report_path), "--organizar", "--saida", str(report_path.parent / "assuntos")], check=True)


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Use um número maior que zero.")
    return number


def nonnegative(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("Use um número maior ou igual a zero.")
    return number


def fraction(value):
    number = positive(value)
    if number > 1:
        raise argparse.ArgumentTypeError("Use um número entre 0 e 1.")
    return number


def crop(value):
    if not re.fullmatch(r"[1-9]\d*:[1-9]\d*:\d+:\d+", value):
        raise argparse.ArgumentTypeError("Formato: largura:altura:x:y (somente inteiros).")
    return value


def scene_threshold(value):
    number = positive(value)
    if number > 100:
        raise argparse.ArgumentTypeError("Use um número maior que 0 e até 100.")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="comando", required=True)
    analyze_parser = commands.add_parser("analisar", help="Detecta intervalos e salva plano.json e tempos.csv.")
    analyze_parser.add_argument("video", type=Path)
    analyze_parser.add_argument("--saida", type=Path, help="Pasta dos relatórios e cortes.")
    analyze_parser.add_argument("--min-intervalo", type=positive, default=5, help="Duração mínima da tela preta/azul, em segundos (5).")
    analyze_parser.add_argument("--margem", type=nonnegative, default=1, help="Segundos preservados em cada borda (1).")
    analyze_parser.add_argument("--fps", type=positive, default=2, help="Quadros analisados por segundo (2).")
    analyze_parser.add_argument("--workers", type=int, choices=range(1, 17), metavar="1-16",
                                default=1,
                                help="Processos FFmpeg em paralelo (1 por padrão; cada processo já usa threads).")
    analyze_parser.add_argument("--limiar-preto", type=int, choices=range(256), metavar="0-255", default=24)
    analyze_parser.add_argument("--proporcao", type=fraction, default=0.98, help="Proporção mínima de pixels pretos ou azuis (0.98).")
    analyze_parser.add_argument("--somente-preto", action="store_true", help="Desliga a detecção de azul.")
    analyze_parser.add_argument("--crop", type=crop, help="Área da imagem para analisar: largura:altura:x:y. Não recorta os arquivos exportados.")
    analyze_parser.add_argument("--cenas", action="store_true", help="Também separa mudanças bruscas de cena sem tela preta/azul.")
    analyze_parser.add_argument("--limiar-cena", type=scene_threshold, default=12,
                                help="Intensidade mínima da mudança (12). Menor = mais cortes; maior = menos cortes.")
    analyze_parser.add_argument("--min-cena", type=positive, default=10,
                                help="Duração mínima das partes geradas por mudanças de cena, em segundos (10). Partes menores são mantidas juntas.")
    analyze_parser.add_argument("--datas", action="store_true", help="Lê datas/horas da câmera por OCR e organiza os cortes por data.")
    analyze_parser.add_argument("--fita", help="Identificação da fita, por exemplo fita_001.")
    analyze_parser.add_argument("--intervalo-ocr", type=positive, default=10, help="Intervalo de amostragem das datas em segundos (10).")
    analyze_parser.add_argument("--salto-relogio", type=positive, default=15, help="Salto mínimo no relógio para separar outra gravação (15 s).")
    analyze_parser.set_defaults(handler=analyze)
    export_parser = commands.add_parser("exportar", help="Exporta MP4s a partir do plano, sem repetir análise.")
    export_parser.add_argument("plano", type=Path)
    export_parser.set_defaults(handler=export)
    cut_parser = commands.add_parser("cortar", parents=[analyze_parser], add_help=False,
                                     help="Analisa e já exporta todos os cortes em uma execução.")
    cut_parser.set_defaults(handler=cut)
    date_parser = commands.add_parser("datar", help="Reaproveita um plano existente para ler datas, sem repetir a análise visual.")
    date_parser.add_argument("plano", type=Path)
    date_parser.add_argument("--fita")
    date_parser.add_argument("--intervalo-ocr", type=positive, default=10)
    date_parser.add_argument("--salto-relogio", type=positive, default=15)
    date_parser.add_argument("--exportar", action="store_true", help="Já gera os vídeos organizados por data.")
    date_parser.set_defaults(handler=date_existing)
    for subparser in (export_parser, cut_parser, date_parser):
        subparser.add_argument("--crf", type=int, choices=range(52), default=18, metavar="0-51", help="Qualidade H.264; menor = arquivo maior (18).")
        subparser.add_argument("--preset", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"], default="fast")
        subparser.add_argument("--reexportar", action="store_true", help="Recodifica mesmo quando há um MP4 anterior com os mesmos tempos.")
        subparser.add_argument("--assuntos", action="store_true", help="Após exportar, agrupa somente partes sem data usando IA visual local.")
        subparser.add_argument("--fuso", default="America/Sao_Paulo", help="Fuso da filmagem nos metadados (America/Sao_Paulo).")
        subparser.add_argument("--sem-hora", choices=["meio-dia", "nao-marcar"], default="meio-dia",
                               help="Com data e sem horário, usa 12:00 só para indexar o dia (padrão: meio-dia).")
    args = parser.parse_args()
    if getattr(args, "assuntos", False):
        if args.comando == "cortar" and not args.datas:
            parser.error("--assuntos requer --datas, pois só agrupa os trechos com data desconhecida.")
        if args.comando == "datar" and not args.exportar:
            parser.error("Use --exportar junto com --assuntos.")
    try:
        args.handler(args)
    except KeyboardInterrupt:
        print("\nInterrompido. Original preservado; uma exportação parcial pode ficar como .incompleto.mp4.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
