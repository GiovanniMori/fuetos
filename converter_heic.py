# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow>=11.3,<14", "pillow-heif>=1.0,<2"]
# ///
"""Converte um HEIC/HEIF ou uma pasta inteira para JPG/PNG, sem sobrescrever."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener


def convert(source: Path, target: Path, fmt: str, quality: int):
    with Image.open(source) as original:
        # O plugin abre a imagem principal; fotos auxiliares não são exportadas.
        with ImageOps.exif_transpose(original) as oriented:
            metadata = {}
            exif = oriented.getexif()
            if exif:
                metadata["exif"] = exif.tobytes()
            if oriented.info.get("icc_profile"):
                metadata["icc_profile"] = oriented.info["icc_profile"]
            if fmt == "jpg":
                # JPEG não suporta transparência: compõe sobre fundo branco.
                if "A" in oriented.getbands():
                    image = Image.new("RGB", oriented.size, "white")
                    image.paste(oriented, mask=oriented.getchannel("A"))
                else:
                    image = oriented.convert("RGB")
                options = dict(format="JPEG", quality=quality, subsampling=0, optimize=True)
            else:
                image = oriented.convert("RGBA" if "A" in oriented.getbands() else "RGB")
                options = dict(format="PNG")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                # Criação exclusiva também protege contra colisões de nomes.
                with target.open("xb") as file:
                    try:
                        image.save(file, **options, **metadata)
                    except BaseException:
                        file.close()
                        target.unlink(missing_ok=True)
                        raise
            finally:
                image.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entrada", type=Path, help="Arquivo .heic/.heif ou pasta.")
    parser.add_argument("--formato", choices=["jpg", "jpeg", "png"], default="jpg")
    parser.add_argument("--saida", type=Path, help="Pasta de destino. Padrão: convertidos_jpg ou convertidos_png.")
    parser.add_argument("--recursivo", action="store_true", help="Inclui subpastas e preserva sua estrutura.")
    parser.add_argument("--qualidade", type=int, choices=range(1, 101), default=95, metavar="1-100", help="Qualidade do JPG (95). Não se aplica ao PNG.")
    args = parser.parse_args()
    source = args.entrada.expanduser().resolve()
    if not source.exists():
        parser.error(f"Caminho não encontrado: {source}")
    extensions = {".heic", ".heif"}
    if source.is_file():
        if source.suffix.lower() not in extensions:
            parser.error("Informe um arquivo HEIC/HEIF ou uma pasta.")
        files, base = [source], source.parent
    else:
        base = source
        candidates = source.rglob("*") if args.recursivo else source.iterdir()
        files = sorted(p for p in candidates if p.is_file() and p.suffix.lower() in extensions)
    if not files:
        print("Nenhum arquivo HEIC/HEIF encontrado. Use --recursivo para incluir subpastas.")
        return 1
    fmt = "jpg" if args.formato == "jpeg" else args.formato
    output = args.saida.expanduser().resolve() if args.saida else base / f"convertidos_{fmt}"
    register_heif_opener(thumbnails=False)
    converted = skipped = failed = 0
    for index, file in enumerate(files, 1):
        target = output / file.relative_to(base).with_suffix(f".{fmt}")
        try:
            convert(file, target, fmt, args.qualidade)
            converted += 1
            print(f"[{index}/{len(files)}] OK: {target}", flush=True)
        except FileExistsError:
            skipped += 1
            print(f"[{index}/{len(files)}] Já existe, preservado: {target}", flush=True)
        except Exception as error:
            failed += 1
            print(f"[{index}/{len(files)}] ERRO em {file}: {error}", file=sys.stderr, flush=True)
    print(f"\nConvertidos: {converted} | Já existentes: {skipped} | Erros: {failed}")
    print("Originais preservados.")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nConversão interrompida. Originais preservados.", file=sys.stderr)
        sys.exit(130)
