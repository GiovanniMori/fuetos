"""Publica cortes prontos em pastas estáveis por fita, sem recodificar."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil


def write_manifest(folder, manifest):
    temporary = folder / 'manifesto.json.tmp'
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(folder / 'manifesto.json')
    with (folder / 'arquivos.csv').open('w', newline='', encoding='utf-8-sig') as file:
        writer = csv.writer(file, delimiter=';')
        writer.writerow(['parte', 'nome', 'data_filmagem', 'data_interna_local', 'precisao', 'arquivo'])
        for entry in manifest['arquivos']:
            stamp = entry.get('metadados') or {}
            writer.writerow([entry['parte'], Path(entry['arquivo']).name, entry.get('data_filmagem', ''),
                             stamp.get('local', ''), stamp.get('precisao', 'sem_data_conhecida'), entry['arquivo']])


def digest(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').digest()


def publish(report_path, target):
    if report_path.is_dir():
        # Explicit export without OCR: no filming date is invented.
        report = {'arquivos': [{'parte': index, 'arquivo': str(path), 'metadados': None}
                              for index, path in enumerate(sorted(report_path.rglob('*.mp4')), 1)]}
    else:
        report = json.loads(report_path.read_text(encoding='utf-8'))
    entries = report['arquivos']
    if not entries:
        raise ValueError('Nenhum vídeo para publicar.')
    target = target.resolve()
    prepared = []
    for entry in entries:
        source = Path(entry['arquivo']).resolve(strict=True)
        stamp = entry.get('metadados')
        day = stamp['local'][:10] if stamp else None
        relative = Path('com_data') / day if day else Path('sem_data_nos_metadados')
        destination = target / relative / source.name
        if not destination.resolve().is_relative_to(target):
            raise ValueError('Destino fora da pasta da fita.')
        if destination.exists() and not os.path.samefile(source, destination) and digest(source) != digest(destination):
            raise ValueError(f'Já existe um vídeo diferente: {destination}')
        prepared.append((entry, source, destination, day))
    if len({str(item[2]).casefold() for item in prepared}) != len(prepared):
        raise ValueError('Nomes de destino duplicados.')
    target.mkdir(parents=True, exist_ok=True)
    manifest = {'versao': 1, 'plano': report.get('plano'), 'fuso': report.get('fuso'),
                'sem_hora': report.get('sem_hora'), 'enviado_ao_google': False, 'arquivos': []}
    for entry, source, destination, day in prepared:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            try:
                os.link(source, destination)
            except OSError:
                with destination.open('xb') as output, source.open('rb') as input_file:
                    shutil.copyfileobj(input_file, output, length=1024 * 1024)
                if digest(source) != digest(destination):
                    raise ValueError(f'A cópia não confere: {destination}')
        if source.stat().st_size != destination.stat().st_size:
            raise ValueError(f'Tamanho divergente: {destination}')
        manifest['arquivos'].append({**entry, 'origem': str(source), 'arquivo': str(destination),
                                    'nome_preservado': source.name, 'data_filmagem': day,
                                    'acao': 'publicado_sem_recodificar'})
    write_manifest(target, manifest)
    print(f'Acervo pronto: {target} ({len(prepared)} vídeos)', flush=True)
    return target


def flatten(folder):
    folder = folder.resolve(strict=True)
    parent = folder.parent.resolve(strict=True)
    if not folder.name.startswith('upload_') or not parent.name.startswith('fita_'):
        raise ValueError('Esperada uma pasta fita_NNN/upload_...')
    manifest = json.loads((folder / 'manifesto.json').read_text(encoding='utf-8'))
    children = list(folder.iterdir())
    for child in children:
        destination = parent / child.name
        # Check every absolute target before moving any directory on Windows.
        if not child.resolve().is_relative_to(folder) or destination.resolve().parent != parent:
            raise ValueError('Caminho fora da pasta autorizada.')
        if destination.exists():
            raise ValueError(f'O destino já existe: {destination}')
    for entry in manifest['arquivos']:
        source = Path(entry['arquivo']).resolve(strict=True)
        relative = source.relative_to(folder)
        entry['arquivo'] = str(parent / relative)
    before = {str(p.relative_to(folder)): p.stat().st_size for p in folder.rglob('*.mp4')}
    for child in children:
        child.rename(parent / child.name)
    for relative, size in before.items():
        if (parent / relative).stat().st_size != size:
            raise ValueError(f'Arquivo não confere após reorganização: {relative}')
    write_manifest(parent, manifest)
    folder.rmdir()  # Only remove the now-empty upload wrapper, never recursively.
    print(f'Pasta simplificada: {parent} ({len(before)} vídeos)', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    publication = sub.add_parser('publicar')
    publication.add_argument('exportacao', type=Path)
    publication.add_argument('destino', type=Path)
    migration = sub.add_parser('simplificar')
    migration.add_argument('pasta_upload', type=Path)
    args = parser.parse_args()
    if args.command == 'publicar':
        publish(args.exportacao, args.destino)
    else:
        flatten(args.pasta_upload)
