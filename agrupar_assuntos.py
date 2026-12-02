# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=11.3,<14", "numpy>=2,<3", "onnxruntime>=1.20,<2", "tokenizers>=0.21,<1"]
# ///
"""Agrupa por assunto somente partes sem data, usando CLIP ONNX no computador."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

from cortar_fita import output_target, reuse_export, timestamp, tool
from organizar_datas import atomic_json

CATEGORIES = ["aniversario", "aves", "obra", "encontro_familiar", "outros_animais",
              "natureza", "passeio", "outros", "indefinido"]
PROMPT_VERSION = 1


def validate_result(value):
    if not isinstance(value, dict) or value.get("categoria_principal") not in CATEGORIES:
        raise ValueError("Categoria inválida retornada pelo modelo.")
    if value.get("confianca") not in {"alta", "media", "baixa"}:
        raise ValueError("Confiança inválida retornada pelo modelo.")
    if type(value.get("conteudo_misto")) is not bool or not isinstance(value.get("descricao"), str):
        raise ValueError("Descrição ou conteúdo misto inválido.")
    if not isinstance(value.get("tags"), list) or len(value["tags"]) > 8 or not all(isinstance(tag, str) for tag in value["tags"]):
        raise ValueError("Tags inválidas retornadas pelo modelo.")
    value["descricao"] = value["descricao"][:1000]
    value["tags"] = [tag[:100] for tag in value["tags"]]
    return value


def category_folder(result):
    if result["confianca"] == "baixa" or result["categoria_principal"] == "indefinido":
        return "revisar"
    if result["conteudo_misto"]:
        return "revisar_misto"
    return result["categoria_principal"]


def unknown_parts(report, requested=None, limit=None):
    labels = report.get("metadados_trechos")
    if labels is None or len(labels) != len(report["manter"]):
        raise ValueError("Use o plano com a leitura de datas, para selecionar somente as desconhecidas.")
    selected = [index for index, label in enumerate(labels, 1) if not label.get("data")]
    if requested:
        selected = [index for index in selected if index in set(requested)]
    return selected[:limit] if limit else selected


def montage(source, start, duration, count, target, part):
    cols, width, height, bar = 3, 320, 180, 22
    rows = math.ceil(count / cols)
    canvas = Image.new("RGB", (cols * width, rows * (height + bar)), "#202020")
    draw = ImageDraw.Draw(canvas)
    points = []
    for index in range(count):
        local = duration * (0.05 + 0.9 * index / max(1, count - 1))
        result = subprocess.run(
            [tool("ffmpeg"), "-v", "error", "-nostdin", "-threads", "4", "-ss", str(start + local),
             "-i", str(source), "-map", "0:v:0", "-frames:v", "1", "-an", "-sn",
             "-vf", f"scale={width}:{height}", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
            capture_output=True, check=True, timeout=40)
        with Image.open(io.BytesIO(result.stdout)) as frame:
            x, y = index % cols * width, index // cols * (height + bar)
            canvas.paste(frame.convert("RGB"), (x, y + bar))
            draw.text((x + 5, y + 4), f"parte {part:03} | +{timestamp(local)}", fill="white")
        points.append(local)
    target.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(target, "JPEG", quality=90)
    canvas.close()
    return points


def write_catalog(root, source_key, entries):
    path = root / "catalogo_assuntos.csv"
    fields = ["origem_id", "fita", "parte", "assunto", "descricao", "tags", "confianca_ia",
              "conteudo_misto", "inicio_original", "fim_original", "video", "amostras", "grupo"]
    rows = []
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as file:
            rows = [row for row in csv.DictReader(file, delimiter=";") if row.get("origem_id") != source_key]
    for entry in entries:
        result = entry["resultado"]
        rows.append({"origem_id": source_key, "fita": entry["fita"], "parte": entry["parte"],
                     "assunto": result["categoria_principal"], "descricao": result["descricao"],
                     "tags": ", ".join(result["tags"]), "confianca_ia": result["confianca"],
                     "conteudo_misto": result["conteudo_misto"], "inicio_original": timestamp(entry["inicio"]),
                     "fim_original": timestamp(entry["fim"]), "video": entry["arquivo"],
                     "amostras": entry["painel"], "grupo": entry.get("grupo", "")})
    rows.sort(key=lambda row: (row["assunto"], row["fita"], int(row["parte"])))
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def run(args):
    plan = args.plano.expanduser().resolve(strict=True)
    report = json.loads(plan.read_text(encoding="utf-8"))
    original = Path(report["video"]).resolve(strict=True)
    stat = original.stat()
    if (stat.st_size, stat.st_mtime_ns) != (report["tamanho"], report["modificado_ns"]):
        raise ValueError("O vídeo mudou desde a análise.")
    labels = report.get("metadados_trechos")
    if labels is None or len(labels) != len(report["manter"]):
        raise ValueError("Use o plano com a leitura de datas, para selecionar somente as desconhecidas.")
    unknown = unknown_parts(report, args.partes, args.limite)
    if not unknown:
        print("Nenhuma parte com data desconhecida para analisar.")
        return
    from clip_local import CLIPLocal
    classifier = CLIPLocal()
    model = {"name": "CLIP-ViT-B32-ONNX-local", "digest": classifier.digest}
    source_key = hashlib.sha256(f"{original}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:12]
    root = args.saida.expanduser().resolve() if args.saida else original.parent / "acervo_por_assunto"
    run_dir = root / "analises" / source_key
    run_dir.mkdir(parents=True, exist_ok=True)
    cache_path = run_dir / "cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    tape = re.sub(r"[^a-zA-Z0-9_-]", "_", report.get("fita", original.stem))[:80]
    entries = {}
    manifest = run_dir / "analise.json"
    if manifest.exists():
        entries = {item["parte"]: item for item in json.loads(manifest.read_text(encoding="utf-8"))["partes"]}
    started = time.monotonic()
    print(f"IA local: {len(unknown)} parte(s) sem data. As partes datadas não serão agrupadas.", flush=True)
    for ordinal, index in enumerate(unknown, 1):
        start, end = report["manter"][index - 1]
        clip = output_target(report, plan.parent / "videos", index, start, end)
        source, offset = (clip, 0.0) if clip.is_file() else (original, start)
        panel = run_dir / "amostras" / f"parte_{index:03}.jpg"
        key = hashlib.sha256(json.dumps([source_key, start, end, model["digest"], args.amostras,
                                         PROMPT_VERSION], sort_keys=True).encode()).hexdigest()
        print(f"[{ordinal}/{len(unknown)}] Parte {index:03}: preparando amostras...", flush=True)
        if key in cache and panel.exists():
            result = validate_result(cache[key])
            cached = True
        else:
            montage(source, offset, end - start, args.amostras, panel, index)
            print(f"Parte {index:03}: analisando no computador...", flush=True)
            result = validate_result(classifier.classify(panel, args.amostras))
            cache[key] = result
            atomic_json(cache_path, cache)
            cached = False
        entry = {"parte": index, "fita": tape, "inicio": start, "fim": end,
                 "data": None, "arquivo": str(clip), "painel": str(panel),
                 "resultado": result, "reutilizado_do_cache": cached}
        if args.organizar and clip.is_file():
            target = root / "grupos" / category_folder(result) / f"{tape}_{source_key}" / clip.name
            if not target.resolve().is_relative_to(root):
                raise ValueError("Destino fora da pasta de assuntos.")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                if not reuse_export(clip, target, end - start):
                    raise ValueError(f"Duração inconsistente no MP4 da parte {index}.")
            entry["grupo"] = str(target)
        entries[index] = entry
        ordered = [entries[key] for key in sorted(entries) if key in
                   {i for i, label in enumerate(labels, 1) if not label.get("data")}]
        atomic_json(manifest, {"versao": 1, "modelo": model["name"], "digest": model["digest"],
                              "plano": str(plan), "somente_sem_data": True, "partes": ordered})
        write_catalog(root, source_key, ordered)
        print(f"Parte {index:03}: {result['categoria_principal']} ({result['confianca']}) | "
              f"{timestamp(time.monotonic() - started)} decorridos", flush=True)
    print(f"\nCatálogo: {root / 'catalogo_assuntos.csv'}\nPainéis e resultados: {run_dir}")
    if args.organizar:
        print(f"Pastas por assunto: {root / 'grupos'}")
    print("Datas e vídeos existentes preservados. Os rótulos da IA são sugestões para revisão.")


def parts(value):
    try:
        numbers = [int(item) for item in value.split(",")]
        if not numbers or any(item < 1 for item in numbers):
            raise ValueError()
        return numbers
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use números separados por vírgula: 1,4,17.") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plano", type=Path)
    parser.add_argument("--saida", type=Path)
    parser.add_argument("--amostras", type=int, choices=range(3, 13), default=6)
    parser.add_argument("--partes", type=parts, help="Testa apenas estas partes desconhecidas.")
    parser.add_argument("--limite", type=int, choices=range(1, 10000), metavar="N")
    parser.add_argument("--organizar", action="store_true", help="Cria links/cópias dos MP4s nas pastas por assunto.")
    args = parser.parse_args()
    try:
        run(args)
    except KeyboardInterrupt:
        print("\nInterrompido. As classificações concluídas estão salvas no cache.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
