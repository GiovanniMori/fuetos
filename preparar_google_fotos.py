# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy>=2,<3", "tzdata>=2025"]
# ///
"""Prepara cópias MP4 com nomes e datas internas para upload no Google Fotos."""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from cortar_fita import output_target, tool
from organizar_datas import atomic_json


def filming_time(label, zone, no_clock):
    if not label.get("data"):
        return None
    day = datetime.strptime(label["data"], "%Y-%m-%d").date()
    clock = label.get("data_hora_inicio_estimada")
    if clock:
        local = datetime.fromisoformat(clock)
        if local.tzinfo is not None or local.date() != day:
            raise ValueError("Data/hora inconsistente no plano.")
        precision = "horario_lido" if label.get("horario_origem") == "lido_primeiro_quadro" else "horario_estimado"
    elif no_clock == "meio-dia":
        local = datetime.combine(day, datetime.min.time()).replace(hour=12)
        precision = "12h_apenas_para_indexar_dia_sem_hora_conhecida"
    else:
        return None
    aware = local.replace(tzinfo=zone)
    utc = aware.astimezone(timezone.utc)
    if utc.astimezone(zone).replace(tzinfo=None) != local:
        raise ValueError(f"Horário inexistente nesse fuso: {local}. Confira o relógio da câmera.")
    return {"local": aware.isoformat(), "utc": utc.isoformat().replace("+00:00", "Z"),
            "precisao": precision, "fuso_assumido": zone.key}


def inspect(path):
    result = subprocess.run([tool("ffprobe"), "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    return json.loads(result.stdout)


def payload_hash(path):
    # Com -c copy, compara os pacotes comprimidos de cada faixa, sem decodificar.
    result = subprocess.run([tool("ffmpeg"), "-v", "error", "-nostdin", "-i", str(path),
                             "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "streamhash",
                             "-hash", "sha256", "pipe:1"], capture_output=True, check=True)
    return result.stdout.decode("ascii").strip()


def metadata_options(stamp, title):
    comment = ("Data de filmagem lida na fita. " +
               ("Horario desconhecido; 12:00 usado apenas para indexar o dia." if stamp["precisao"].startswith("12h_")
                else "Horario inicial " + ("lido no primeiro quadro." if stamp["precisao"] == "horario_lido" else "estimado a partir do relogio da camera.")))
    return ["-map_metadata", "-1", "-map_metadata:s", "-1",
               "-metadata", "creation_time=" + stamp["utc"],
               "-metadata:s", "creation_time=" + stamp["utc"],
               "-metadata", "com.apple.quicktime.creationdate=" + stamp["local"],
               "-metadata", "title=" + title, "-metadata", "comment=" + comment,
               "-movflags", "+faststart+use_metadata_tags"]


def validate_stamp(metadata, stamp, title=None):
    actual = metadata["format"].get("tags", {}).get("creation_time")
    # FFprobe pode reunir MovieHeader e a chave MDTA homônima com ';'.
    # As duas datas precisam representar o mesmo instante, sem divergências.
    expected = datetime.fromisoformat(stamp["utc"].replace("Z", "+00:00"))
    if not actual or any(datetime.fromisoformat(item.replace("Z", "+00:00")) != expected for item in actual.split(";")):
        raise ValueError("A data interna não corresponde à filmagem.")
    if metadata["format"]["tags"].get("com.apple.quicktime.creationdate") != stamp["local"]:
        raise ValueError("A data com fuso não foi preservada.")
    if title is not None and metadata["format"]["tags"].get("title") != title:
        raise ValueError("O título interno não corresponde ao nome do arquivo.")
    for stream in metadata["streams"]:
        if stream.get("codec_type") in {"video", "audio"}:
            actual = stream.get("tags", {}).get("creation_time")
            if not actual or datetime.fromisoformat(actual.replace("Z", "+00:00")) != expected:
                raise ValueError("A data de uma faixa não corresponde à filmagem.")


def stamp_copy(source, target, stamp):
    temporary = target.with_name(target.stem + ".incompleto.mp4")
    command = [tool("ffmpeg"), "-hide_banner", "-v", "error", "-nostdin", "-n", "-i", str(source),
               "-map", "0", "-c", "copy", *metadata_options(stamp, target.stem), str(temporary)]
    subprocess.run(command, check=True)
    validate_stamp(inspect(temporary), stamp, target.stem)
    before, after = payload_hash(source), payload_hash(temporary)
    if before != after:
        raise ValueError(f"Os pacotes de áudio/vídeo mudaram: {source.name}")
    temporary.rename(target)
    instant = datetime.fromisoformat(stamp["utc"].replace("Z", "+00:00")).timestamp()
    # Somente a cópia independente tem a data de modificação ajustada.
    os.utime(target, (instant, instant))
    return before


def exclusive_copy(source, target):
    try:
        os.link(source, target)
        return "link_fisico_sem_alterar_original"
    except FileExistsError:
        raise
    except OSError:
        with target.open("xb") as output:
            try:
                with source.open("rb") as input_file:
                    shutil.copyfileobj(input_file, output, length=1024 * 1024)
            except BaseException:
                output.close()
                target.unlink(missing_ok=True)
                raise
        return "copia_sem_alterar_original"


def prepare(args):
    plan = args.plano.expanduser().resolve(strict=True)
    report = json.loads(plan.read_text(encoding="utf-8"))
    labels = report.get("metadados_trechos")
    if labels is None or len(labels) != len(report["manter"]):
        raise ValueError("Use o plano datado, gerado com --datas.")
    zone = ZoneInfo(args.fuso)
    sources = []
    for index, (start, end) in enumerate(report["manter"], 1):
        source = output_target(report, plan.parent / "videos", index, start, end).resolve(strict=True)
        if not source.is_file():
            raise ValueError(f"MP4 ausente: {source}")
        sources.append(source)
    root = args.saida.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    required = sum(source.stat().st_size for source in sources)
    if shutil.disk_usage(root).free < required + 512 * 1024 * 1024:
        raise ValueError("Espaço insuficiente para preparar uma cópia independente de todos os vídeos.")
    run = Path(tempfile.mkdtemp(prefix="upload_" + datetime.now().strftime("%Y%m%d_%H%M%S_"), dir=root))
    manifest = {"versao": 1, "plano": str(plan), "fuso": args.fuso, "sem_hora": args.sem_hora,
                "enviado_ao_google": False, "arquivos": []}
    for index, (source, label) in enumerate(zip(sources, labels), 1):
        stat = source.stat()
        stamp = filming_time(label, zone, args.sem_hora)
        relative = Path("com_data") / label["data"] if stamp else Path("sem_data_nos_metadados")
        target = run / relative / source.name
        if not target.resolve().is_relative_to(run):
            raise ValueError("Destino inválido.")
        target.parent.mkdir(parents=True, exist_ok=True)
        print(f"[{index}/{len(sources)}] {source.name}: " + ("gravando data interna..." if stamp else "preservando sem atribuir data..."), flush=True)
        if stamp:
            signature = stamp_copy(source, target, stamp)
            action = "metadados_atualizados_sem_recodificar"
        else:
            action = exclusive_copy(source, target)
            signature = None
        current = source.stat()
        if current.st_size != stat.st_size or current.st_mtime_ns != stat.st_mtime_ns:
            raise ValueError(f"O MP4 de origem foi alterado durante o preparo: {source}")
        manifest["arquivos"].append({"parte": index, "origem": str(source), "arquivo": str(target),
                                    "nome_preservado": source.name, "data_filmagem": label.get("data"),
                                    "metadados": stamp, "acao": action, "hash_pacotes": signature})
        atomic_json(run / "manifesto.json", manifest)
    with (run / "arquivos.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["parte", "nome", "data_filmagem", "data_interna_local", "precisao", "arquivo"])
        for entry in manifest["arquivos"]:
            stamp = entry["metadados"] or {}
            writer.writerow([entry["parte"], entry["nome_preservado"], entry["data_filmagem"],
                             stamp.get("local", ""), stamp.get("precisao", "sem_data_conhecida"), entry["arquivo"]])
    known = sum(bool(entry["metadados"]) for entry in manifest["arquivos"])
    print(f"\nPronto: {known} vídeos com data interna; {len(sources) - known} sem data atribuída.")
    print(f"Pasta para upload: {run}")
    print("Envie apenas os MP4s. Os JSON/CSV são relatórios locais.")
    print("Os arquivos não foram enviados ao Google. Valide um vídeo no Fotos antes de subir o restante.")
    return run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plano", type=Path)
    parser.add_argument("--saida", type=Path, required=True)
    parser.add_argument("--fuso", default="America/Sao_Paulo")
    parser.add_argument("--sem-hora", choices=["meio-dia", "nao-marcar"], required=True,
                        help="Política explícita para vídeos com dia conhecido e hora desconhecida.")
    args = parser.parse_args()
    try:
        prepare(args)
    except KeyboardInterrupt:
        print("\nInterrompido. Origens preservadas; a pasta de saída pode estar incompleta.", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
