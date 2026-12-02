# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3", "rapidocr>=3.10,<4", "onnxruntime>=1.20,<2", "tzdata>=2025"]
# ///
"""Lê o relógio da câmera e organiza um plano de cortes por data, localmente."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from cortar_fita import positive, timestamp, tool

MONTHS = {name: index for index, name in enumerate(
    "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
DIGITS = str.maketrans({"O": "0", "I": "1", "L": "1", "|": "1"})
NUMBER = r"[0-9OIL|]"
ENGLISH_DATE = re.compile(rf"\b({'|'.join(MONTHS)})\s*({NUMBER}{{1,2}})[\s.-]*([12]{NUMBER}{{3}})\b")
NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-]([12]\d{3})\b")
ISO_DATE = re.compile(r"\b([12]\d{3})-(\d{2})-(\d{2})\b")
CLOCK = re.compile(rf"(?<![\d:])({NUMBER}{{1,2}})\s*:\s*({NUMBER}{{2}})\s*:\s*({NUMBER}{{2}})\s*([AP]\s*\.?\s*M\.?)?")
LOOSE_CLOCK = re.compile(rf"(?<![\d:])({NUMBER}{{1,2}})\s*[:. -]\s*({NUMBER}{{2}})\s*[:. -]\s*({NUMBER}{{2}})\s*([AP]\s*\.?\s*M\.?)")
EPOCH = datetime(1970, 1, 1)
OCR_WIDTH, OCR_HEIGHT = 960, 336


def atomic_json(path, data):
    handle, name = tempfile.mkstemp(prefix=".ocr_", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_stamp(texts, scores, minimum=0.82):
    """Só aceita datas válidas; não corrige números fora dos campos numéricos."""
    def clean(text):
        text = re.sub(r"(?<=[A-Z])['’](?=[A-Z])", "", text.upper().strip())
        # Ruído pode colocar um ponto entre os dígitos do dia, ou um hífen
        # entre os dígitos dos segundos. Corrige somente nesses contextos.
        text = re.sub(rf"\b({'|'.join(MONTHS)})\s*({NUMBER})\s*\.\s*({NUMBER})(?=[\s.-]*[12]{NUMBER}{{3}}\b)",
                      r"\1 \2\3", text)
        return re.sub(rf"([:]\s*{NUMBER})-({NUMBER})(?=\s*[AP]\s*\.?\s*M)", r"\1\2", text)

    trusted = [(clean(text), float(score)) for text, score in zip(texts, scores) if score >= minimum]
    # O OCR pode devolver 'MAY 31', '2010' e até 'PM' em caixas separadas.
    # Junta os fragmentos e também procura mês/dia e ano independentemente.
    if trusted:
        joined = " ".join(text for text, _ in trusted)
        trusted.append((joined, min(score for _, score in trusted)))
    date = clock = None
    date_score = clock_score = 0.0
    english_context = bool(trusted and re.search(rf"\b({'|'.join(MONTHS)})\b", trusted[-1][0]))
    for text, confidence in trusted:
        match = ENGLISH_DATE.search(text)
        try:
            if match:
                month, day, year = match.groups()
                date = datetime(int(year.translate(DIGITS)), MONTHS[month], int(day.translate(DIGITS)))
                date_score = float(confidence)
            elif (match := ISO_DATE.search(text)):
                date = datetime(*map(int, match.groups()))
                date_score = float(confidence)
            elif not english_context and (match := NUMERIC_DATE.search(text)):
                day, month, year = map(int, match.groups())
                date = datetime(year, month, day)
                date_score = float(confidence)
        except ValueError:
            pass
        match = CLOCK.search(text) or LOOSE_CLOCK.search(text)
        if match:
            hour, minute, second, period = match.groups()
            hour, minute, second = (int(item.translate(DIGITS)) for item in (hour, minute, second))
            if period:
                period = re.sub(r"[\s.]", "", period)
                if not 1 <= hour <= 12:
                    continue
                hour = hour % 12 + (12 if period == "PM" else 0)
            if 0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60:
                clock = (hour, minute, second)
                clock_score = float(confidence)
    if date is None and trusted:
        joined = trusted[-1][0]
        month_day = re.search(rf"\b({'|'.join(MONTHS)})\s*({NUMBER}{{1,2}})(?!{NUMBER})", joined)
        year = re.search(rf"\b([12]{NUMBER}{{3}})\b", joined)
        month = re.search(rf"\b({'|'.join(MONTHS)})\b", joined)
        # Algumas caixas vêm em ordem inversa: '182010', 'SEP'. Separa dia e
        # ano nesse token, sem depender de o mês aparecer primeiro no texto.
        compact = next((re.fullmatch(rf"({NUMBER}{{1,2}})([12]{NUMBER}{{3}})", text)
                        for text, _ in trusted[:-1]
                        if re.fullmatch(rf"{NUMBER}{{5,6}}", text)), None)
        if month and compact:
            day, compact_year = compact.groups()
            try:
                date = datetime(int(compact_year.translate(DIGITS)), MONTHS[month[1]], int(day.translate(DIGITS)))
                date_score = trusted[-1][1]
            except ValueError:
                pass
        isolated_day = next((text for text, _ in trusted[:-1]
                             if re.fullmatch(rf"{NUMBER}{{1,2}}", text)), None)
        if date is None and year and (month_day or (month and isolated_day)):
            name, day = month_day.groups() if month_day else (month[1], isolated_day)
            try:
                date = datetime(int(year[1].translate(DIGITS)), MONTHS[name], int(day.translate(DIGITS)))
                date_score = trusted[-1][1]
            except ValueError:
                pass
    if date is None or not 1980 <= date.year <= 2100:
        return None
    if clock is None:
        return {"data": date.date().isoformat(), "data_hora": None, "confianca": date_score}
    value = date.replace(hour=clock[0], minute=clock[1], second=clock[2])
    return {"data": value.date().isoformat(), "data_hora": value.isoformat(),
            "confianca": min(date_score, clock_score)}


def offset_of(reading):
    if not reading.get("data_hora"):
        return None
    return (datetime.fromisoformat(reading["data_hora"]) - EPOCH).total_seconds() - reading["tempo"]


def clock_groups(readings, tolerance=3):
    groups = []
    for reading in sorted(readings, key=lambda item: item["tempo"]):
        offset = offset_of(reading)
        if offset is None:
            continue
        if groups and abs(offset - statistics.median(offset_of(item) for item in groups[-1])) <= tolerance:
            groups[-1].append(reading)
        else:
            groups.append([reading])
    # Leituras isoladas nunca criam um novo grupo; unem-se grupos equivalentes
    # separados por uma leitura espúria, sem aproveitá-la como evidência.
    supported = []
    for group in groups:
        if len(group) < 3:
            continue
        offset = statistics.median(offset_of(item) for item in group)
        if supported and abs(offset - statistics.median(offset_of(item) for item in supported[-1])) <= tolerance:
            supported[-1].extend(group)
        else:
            supported.append(group)
    return supported


def date_groups(readings):
    groups = []
    for reading in sorted(readings, key=lambda item: item["tempo"]):
        if not reading.get("data"):
            continue
        if groups and groups[-1][0]["data"] == reading["data"]:
            groups[-1].append(reading)
        else:
            groups.append([reading])
    supported = []
    for group in groups:
        if len(group) < 3:
            continue
        if supported and supported[-1][0]["data"] == group[0]["data"]:
            supported[-1].extend(group)
        else:
            supported.append(group)
    return supported


class Reader:
    def __init__(self, source, args):
        from rapidocr import RapidOCR

        self.source, self.args = source, args
        stat = source.stat()
        self.identity = {"video": str(source), "tamanho": stat.st_size,
                         "modificado_ns": stat.st_mtime_ns, "roi": list(args.roi),
                         "engine": "rapidocr-v3-ppocrv6", "versao": 1}
        self.path = source.parent / f"{source.stem}_ocr_cache.json"
        self.cache = {}
        if self.path.exists():
            previous = json.loads(self.path.read_text(encoding="utf-8"))
            if previous.get("identidade") == self.identity:
                self.cache = previous.get("leituras", {})
        self.engine = RapidOCR(params={"Global.log_level": "error"})
        self.readings = {}
        self.new = self.hits = 0

    def save(self):
        atomic_json(self.path, {"identidade": self.identity, "leituras": self.cache})

    def read(self, position):
        position = round(position, 3)
        key = f"{position:.3f}"
        raw = self.cache.get(key)
        if raw is None:
            x, y, width, height = self.args.roi
            vf = f"crop=iw*{width}:ih*{height}:iw*{x}:ih*{y},scale={OCR_WIDTH}:{OCR_HEIGHT}"
            result = subprocess.run(
                [tool("ffmpeg"), "-v", "error", "-nostdin", "-threads", "4",
                 "-ss", str(position), "-i", str(self.source), "-map", "0:v:0",
                 "-frames:v", "1", "-an", "-sn", "-vf", vf,
                 "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
                capture_output=True, check=True, timeout=30,
            )
            expected = OCR_WIDTH * OCR_HEIGHT * 3
            if len(result.stdout) != expected:
                raw = {"textos": [], "scores": []}
            else:
                image = np.frombuffer(result.stdout, dtype=np.uint8).reshape(OCR_HEIGHT, OCR_WIDTH, 3)
                ocr = self.engine(image)
                raw = {"textos": list(ocr.txts) if ocr.txts is not None else [],
                       "scores": [float(score) for score in ocr.scores] if ocr.scores is not None else []}
            self.cache[key] = raw
            self.new += 1
            if self.new % 20 == 0:
                self.save()
        else:
            self.hits += 1
        parsed = parse_stamp(raw["textos"], raw["scores"], self.args.confianca)
        reading = {"tempo": position, "data": None, "data_hora": None,
                   "confianca": 0.0, "textos": raw["textos"]}
        if parsed:
            reading.update(parsed)
        self.readings[key] = reading
        return reading


def sample_times(start, end, interval):
    inset = min(1.0, (end - start) / 6)
    points = {round(start + inset, 3), round((start + end) / 2, 3), round(end - inset, 3)}
    count = 1
    while start + inset + count * interval < end - inset:
        points.add(round(start + inset + count * interval, 3))
        count += 1
    return sorted(points)


def refine_boundary(reader, left, right, scene_candidates):
    low, high = left[-1]["tempo"], right[0]["tempo"]
    different_dates = left[0]["data"] != right[0]["data"]
    old = statistics.median(offset_of(item) for item in left) if not different_dates else None
    new = statistics.median(offset_of(item) for item in right) if not different_dates else None
    def matches(reading, group, offset):
        if different_dates:
            return reading.get("data") == group[0]["data"]
        value = offset_of(reading)
        return value is not None and abs(value - offset) <= 3

    while high - low > 0.5:
        middle = (low + high) / 2
        reading = reader.read(middle)
        offset = offset_of(reading)
        if (different_dates and reading["data"] == left[0]["data"]) or (
                not different_dates and offset is not None and abs(offset - old) <= 3):
            low = middle
        elif (different_dates and reading["data"] == right[0]["data"]) or (
                not different_dates and offset is not None and abs(offset - new) <= 3):
            high = middle
        else:
            break
    if high - low > 2:
        # A data pode sumir justamente no corte por interferência. Aproveita os
        # candidatos visuais já calculados, mas só aceita com OCR dos dois lados.
        nearby = sorted((item for item in scene_candidates if low < item["tempo"] < high),
                        key=lambda item: item["score"], reverse=True)
        for candidate in nearby[:5]:
            for distance in (0.5, 1.0):
                before = reader.read(max(low, candidate["tempo"] - distance))
                after = reader.read(min(high, candidate["tempo"] + distance))
                if matches(before, left, old) and matches(after, right, new):
                    return {"tempo": candidate["tempo"], "entre": [before["tempo"], after["tempo"]],
                            "status": "salto_confirmado", "precisao_segundos": after["tempo"] - before["tempo"],
                            "ajustado_pela_cena": True}
        return {"tempo": None, "entre": [low, high], "status": "revisar_transicao_sem_relogio"}
    nearby = [item for item in scene_candidates if low <= item["tempo"] <= high]
    position = max(nearby, key=lambda item: item["score"])["tempo"] if nearby else (low + high) / 2
    return {"tempo": position, "entre": [low, high], "status": "salto_confirmado",
            "precisao_segundos": high - low, "ajustado_pela_cena": bool(nearby)}


def label_segment(start, end, readings, interval, tape):
    valid = [item for item in readings if start <= item["tempo"] < end and item.get("data")]
    groups = clock_groups(valid)
    label = {"inicio": start, "fim": end, "fita": tape, "data": None,
             "data_hora_inicio_estimada": None, "status": "data_desconhecida",
             "leituras_confirmadas": 0}
    if len(groups) == 1:
        group = groups[0]
        supported_dates = date_groups(valid)
        if any(other[0]["data"] != group[0]["data"] for other in supported_dates):
            label["status"] = "revisar_multiplas_datas"
            return label
        gaps = [group[0]["tempo"] - start, end - group[-1]["tempo"]]
        gaps.extend(b["tempo"] - a["tempo"] for a, b in zip(group, group[1:]))
        confirmed_start = sum(0 <= item["tempo"] - start <= 2 for item in group) >= 3
        long_gap = max(gaps) > max(30, interval * 3)
        if long_gap and not confirmed_start:
            label["status"] = "revisar_lacuna_sem_data"
            return label
        offset = statistics.median(offset_of(item) for item in group)
        estimated = EPOCH + timedelta(seconds=round(offset + start))
        first = min(valid, key=lambda item: item["tempo"])
        direct_start = (abs(first["tempo"] - start) <= 0.05 and first.get("data_hora")
                        and first["data"] == group[0]["data"]
                        and abs(offset_of(first) - offset) <= 3)
        if direct_start:
            estimated = datetime.fromisoformat(first["data_hora"])
        label.update(data=estimated.date().isoformat(),
                     data_hora_inicio_estimada=estimated.isoformat(),
                     status="relogio_confirmado_por_repeticao", leituras_confirmadas=len(group),
                     horario_origem="lido_primeiro_quadro" if direct_start else "estimado_pelas_leituras",
                     cobertura_data="inicio_confirmado" if long_gap else "leituras_distribuidas",
                     confianca=min(item["confianca"] for item in group))
    elif len(groups) > 1:
        label["status"] = "revisar_multiplos_horarios"
    else:
        supported = date_groups(valid)
        if len(supported) == 1:
            ordered = supported[0]
            gaps = [ordered[0]["tempo"] - start, end - ordered[-1]["tempo"]]
            gaps.extend(b["tempo"] - a["tempo"] for a, b in zip(ordered, ordered[1:]))
            confirmed_start = sum(0 <= item["tempo"] - start <= 2 for item in ordered) >= 3
            long_gap = max(gaps) > max(30, interval * 3)
            if not long_gap or confirmed_start:
                label.update(data=ordered[0]["data"], status="somente_data_sem_hora",
                             cobertura_data="inicio_confirmado" if long_gap else "leituras_distribuidas",
                             leituras_confirmadas=len(ordered))
            else:
                label["status"] = "revisar_lacuna_sem_data"
    return label


def recover_labels(reader, parts, interval, tape):
    # Aproveita leituras anteriores do mesmo vídeo/ROI, não só as posições da
    # execução atual. O texto bruto é reinterpretado pelo parser atualizado.
    cache = getattr(reader, "cache", {})
    for key in list(cache):
        position = float(key)
        if any(start <= position < end for start, end in parts):
            reader.read(position)
    labels = []
    for index, (start, end) in enumerate(parts, 1):
        label = label_segment(start, end, list(reader.readings.values()), interval, tape)
        if not label["data"]:
            print(f"Conferindo primeiros quadros do trecho {index}/{len(parts)}...", flush=True)
            for delta in (0, 0.25, 0.5, 0.75, 1.25, 1.75):
                if start + delta < end:
                    reader.read(start + delta)
            label = label_segment(start, end, list(reader.readings.values()), interval, tape)
        labels.append(label)
    return labels


def update_catalog(path, report, plan_path):
    fields = ["data", "hora_inicio_estimada", "fita", "parte", "inicio_video", "fim_video",
              "status", "leituras_confirmadas", "video_original", "plano"]
    rows = []
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file, delimiter=";"))
    source, tape = report["video"], report["fita"]
    rows = [row for row in rows if not (row["video_original"] == source and row["fita"] == tape)]
    for index, label in enumerate(report["metadados_trechos"], 1):
        rows.append({"data": label["data"] or "", "hora_inicio_estimada": label["data_hora_inicio_estimada"] or "",
                     "fita": tape, "parte": index, "inicio_video": timestamp(label["inicio"]),
                     "fim_video": timestamp(label["fim"]), "status": label["status"],
                     "leituras_confirmadas": label["leituras_confirmadas"],
                     "video_original": source, "plano": str(plan_path)})
    rows.sort(key=lambda row: (row["data"] or "9999", row["hora_inicio_estimada"], row["fita"], float(row["parte"])))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def scene_context(source, report):
    if report.get("cenas_candidatas"):
        return report.get("cenas_candidatas", []), report.get("cortes_de_cena", []), None
    root = source.parent / f"{source.stem}_cortes"
    for path in sorted(root.glob("*/plano.json"), reverse=True):
        try:
            other = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (other.get("video") == report["video"] and other.get("tamanho") == report["tamanho"]
                and other.get("modificado_ns") == report["modificado_ns"] and other.get("cenas_candidatas")):
            return other["cenas_candidatas"], other.get("cortes_de_cena", []), str(path)
    return [], [], None


def organize(args):
    plan_path = args.plano.expanduser().resolve(strict=True)
    report = json.loads(plan_path.read_text(encoding="utf-8"))
    if report.get("versao") != 1:
        raise ValueError("Plano não suportado.")
    source = Path(report["video"]).resolve(strict=True)
    stat = source.stat()
    if (stat.st_size, stat.st_mtime_ns) != (report["tamanho"], report["modificado_ns"]):
        raise ValueError("O vídeo mudou desde a análise. Gere um plano atualizado.")
    tape = re.sub(r"[^a-zA-Z0-9_-]", "_", args.fita or source.stem)[:80]
    if not tape:
        raise ValueError("Identificação de fita vazia.")
    print("Lendo datas localmente; cortes existentes serão reaproveitados. Original preservado.", flush=True)
    started = time.monotonic()
    reader = Reader(source, args)
    candidates, scene_cuts, context_plan = scene_context(source, report)
    points = {point for start, end in report["manter"] for point in sample_times(start, end, args.intervalo)}
    for candidate in scene_cuts:
        for delta in (-0.75, 0.75, 1.5):
            point = round(candidate["tempo"] + delta, 3)
            if any(start <= point < end for start, end in report["manter"]):
                points.add(point)
    times = sorted(points)
    if not times:
        raise ValueError("Não há trechos para organizar.")
    try:
        previous = None
        for index, point in enumerate(times, 1):
            reading = reader.read(point)
            if reading.get("data"):
                old_offset = offset_of(previous) if previous else None
                new_offset = offset_of(reading)
                changed = previous is None or previous["data"] != reading["data"] or (
                    old_offset is not None and new_offset is not None and abs(old_offset - new_offset) >= args.salto)
                if changed:
                    for nearby in (point - 0.5, point + 0.5):
                        if any(start <= nearby < end for start, end in report["manter"]):
                            reader.read(nearby)
                previous = reading
            if index == 1 or index % 10 == 0 or index == len(times):
                elapsed = time.monotonic() - started
                remaining = elapsed / index * (len(times) - index)
                print(f"OCR {index}/{len(times)} ({100 * index / len(times):.1f}%) | "
                      f"posição {timestamp(point)} | decorrido {timestamp(elapsed)} | "
                      f"falta ~{timestamp(remaining)}", flush=True)
        parts, jumps = [], []
        print("Confirmando saltos do relógio e datas dos trechos...", flush=True)
        for segment_index, (start, end) in enumerate(report["manter"], 1):
            readings = [item for item in reader.readings.values() if start <= item["tempo"] < end]
            groups = clock_groups(readings)
            boundaries = []
            for left, right in zip(groups, groups[1:]):
                if left[0]["data"] != right[0]["data"]:
                    continue
                difference = abs(statistics.median(offset_of(item) for item in right)
                                 - statistics.median(offset_of(item) for item in left))
                if difference >= args.salto:
                    boundary = refine_boundary(reader, left, right, candidates)
                    jumps.append(boundary)
                    if boundary["tempo"] is not None:
                        boundaries.append(boundary["tempo"])
            dates = date_groups(readings)
            for left, right in zip(dates, dates[1:]):
                boundary = refine_boundary(reader, left, right, candidates)
                jumps.append(boundary)
                if boundary["tempo"] is not None:
                    boundaries.append(boundary["tempo"])
            cursor = start
            for point in sorted(set(boundaries)):
                parts.append([cursor, point])
                cursor = point
            parts.append([cursor, end])
            print(f"Trecho {segment_index}/{len(report['manter'])}: {len(boundaries)} nova(s) divisão(ões).", flush=True)
        # Após refinar, obtém três leituras também nas partes novas/curtas.
        for start, end in parts:
            for point in sample_times(start, end, max(args.intervalo, end - start)):
                reader.read(point)
        current = source.stat()
        if (current.st_size, current.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            raise ValueError("O vídeo foi alterado durante o OCR. Os resultados não serão aplicados.")
        labels = recover_labels(reader, parts, args.intervalo, tape)
    finally:
        reader.save()
    run = Path(tempfile.mkdtemp(prefix="datas_" + datetime.now().strftime("%Y%m%d_%H%M%S_"), dir=plan_path.parent))
    output = run / "plano.json"
    report.update(manter=parts, metadados_trechos=labels, fita=tape, saltos_de_relogio=jumps,
                  plano_anterior=str(plan_path), plano_cenas_auxiliar=context_plan,
                  ocr={"intervalo": args.intervalo, "salto": args.salto,
                  "confianca": args.confianca, "roi": list(args.roi), "cache": str(reader.path)})
    atomic_json(output, report)
    with (run / "leituras.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["tempo_video", "data", "data_hora", "confianca", "texto_lido"])
        for reading in sorted(reader.readings.values(), key=lambda item: item["tempo"]):
            writer.writerow([timestamp(reading["tempo"]), reading["data"], reading["data_hora"],
                             reading["confianca"], " | ".join(reading["textos"])])
    catalog = args.catalogo.expanduser().resolve() if args.catalogo else source.parent / "catalogo_fitas.csv"
    update_catalog(catalog, report, output)
    known = sum(bool(label["data"]) for label in labels)
    print(f"\n{len(parts)} partes: {known} com data e {len(parts) - known} sem data confirmada.")
    print(f"Plano com datas: {output}\nCatálogo cronológico: {catalog}\nCache OCR: {reader.path}")
    print(f"Leituras novas: {reader.new}; reutilizadas: {reader.hits}.")
    if args.resultado:
        args.resultado.write_text(str(output), encoding="utf-8")
    if args.exportar:
        from cortar_fita import export
        export(argparse.Namespace(plano=output, crf=args.crf, preset=args.preset))
    elif not args.resultado:
        print(f'Para gerar os vídeos datados: uv run --python 3.12 "{Path(__file__).with_name("cortar_fita.py")}" exportar "{output}"')
    return output


def roi(value):
    try:
        x, y, width, height = map(float, value.split(","))
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use x,y,largura,altura, em proporções de 0 a 1.") from error
    if not all(math.isfinite(item) for item in (x, y, width, height)) or not (
        0 <= x < 1 and 0 <= y < 1 and width > 0 and height > 0 and x + width <= 1 and y + height <= 1):
        raise argparse.ArgumentTypeError("A área deve caber na imagem; use valores de 0 a 1.")
    return x, y, width, height


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plano", type=Path, help="plano.json gerado por cortar_fita.py.")
    parser.add_argument("--fita", help="Identificação preservada nos nomes: fita_001, fita_002 etc.")
    parser.add_argument("--intervalo", type=positive, default=10, help="Intervalo entre amostras OCR em segundos (10).")
    parser.add_argument("--salto", type=positive, default=15, help="Salto mínimo no relógio para propor outro corte (15 s).")
    parser.add_argument("--confianca", type=positive, default=0.82, help="Confiança mínima da leitura OCR (0.82).")
    parser.add_argument("--roi", type=roi, default=(0.4, 0.65, 0.55, 0.35), help="Área de data/hora em proporções: x,y,largura,altura.")
    parser.add_argument("--catalogo", type=Path, help="CSV compartilhado entre várias fitas.")
    parser.add_argument("--exportar", action="store_true", help="Após ler as datas, já gera os vídeos nomeados.")
    parser.add_argument("--crf", type=int, choices=range(52), default=18)
    parser.add_argument("--preset", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"], default="fast")
    parser.add_argument("--resultado", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.confianca > 1:
        parser.error("--confianca deve ser no máximo 1.")
    try:
        organize(args)
    except KeyboardInterrupt:
        print("\nInterrompido. O cache salvo permite reaproveitar as leituras.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
