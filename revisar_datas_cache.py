# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3"]
# ///
"""Reinterpreta o cache OCR e promove datas desconhecidas, sem recodificar."""
import argparse
import copy
import csv
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

from cortar_fita import output_target, previous_exports
from organizar_datas import atomic_json, label_segment, parse_stamp, timestamp, update_catalog


def review(plan):
    plan = plan.resolve(strict=True)
    report = json.loads(plan.read_text(encoding="utf-8"))
    source = Path(report["video"])
    stat = source.stat()
    if (stat.st_size, stat.st_mtime_ns) != (report["tamanho"], report["modificado_ns"]):
        raise ValueError("O original foi alterado desde a análise.")
    cache = json.loads(Path(report["ocr"]["cache"]).read_text(encoding="utf-8"))
    identity = cache["identidade"]
    if any(identity[key] != report[key] for key in ("video", "tamanho", "modificado_ns")):
        raise ValueError("O cache não corresponde ao vídeo.")
    rows = []
    for key, raw in cache["leituras"].items():
        position = float(key)
        if not any(start <= position < end for start, end in report["manter"]):
            continue
        parsed = parse_stamp(raw["textos"], raw["scores"], report["ocr"]["confianca"])
        rows.append({"tempo": position, "textos": raw["textos"],
                     **(parsed or {"data": None, "data_hora": None, "confianca": 0})})
    fixed = copy.deepcopy(report)
    changed = []
    for index, (start, end) in enumerate(report["manter"], 1):
        if report["metadados_trechos"][index - 1]["data"]:
            continue
        label = label_segment(start, end, rows, report["ocr"]["intervalo"], report["fita"])
        if label["data"]:
            fixed["metadados_trechos"][index - 1] = label
            changed.append(index)
    if not changed:
        print("Nenhuma identificação adicional confirmada no cache.")
        return
    folder = (plan.parent / "videos").resolve()
    moves = []
    for index in changed:
        start, end = report["manter"][index - 1]
        old = output_target(report, folder, index, start, end).resolve()
        new = output_target(fixed, folder, index, start, end).resolve()
        if not old.is_relative_to(folder) or not new.is_relative_to(folder):
            raise ValueError("Caminho fora da pasta dos vídeos.")
        if not old.is_file() or new.exists():
            raise ValueError(f"Origem ausente ou destino já existe: {old} -> {new}")
        moves.append((old, new))
    now = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    fixed.setdefault("correcoes", []).append({"quando": now, "motivo": "revisao do cache OCR", "partes_identificadas": changed})
    catalog = source.parent / "catalogo_fitas.csv"
    readings = plan.parent / "leituras.csv"
    backups = {}
    for path in (plan, catalog, readings):
        if path.exists():
            backup = path.with_name(path.stem + "_antes_revisao_" + now + path.suffix)
            shutil.copy2(path, backup)
            backups[path] = backup
    moved = []
    try:
        for old, new in moves:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            moved.append((old, new))
        atomic_json(plan, fixed)
        update_catalog(catalog, fixed, plan)
        with readings.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(["tempo_video", "data", "data_hora", "confianca", "texto_lido"])
            for row in sorted(rows, key=lambda item: item["tempo"]):
                writer.writerow([timestamp(row["tempo"]), row["data"], row["data_hora"], row["confianca"], " | ".join(row["textos"])])
    except BaseException:
        for old, new in reversed(moved):
            new.rename(old)
        for path, backup in backups.items():
            shutil.copy2(backup, path)
        raise
    print(f"Partes identificadas agora: {changed}")
    print(f"Com data: {sum(bool(item['data']) for item in fixed['metadados_trechos'])}/{len(fixed['manter'])}")
    for _, new in moves:
        print(new)
    print("Vídeos e limites dos cortes preservados; backups do plano e catálogo criados.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plano", type=Path)
    args = parser.parse_args()
    try:
        review(args.plano)
    except (OSError, ValueError, KeyError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        sys.exit(1)
