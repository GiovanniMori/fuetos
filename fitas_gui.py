"""Interface Windows para o pipeline local de digitalização de fitas."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'Fuetos' / 'interface.json'


def command(video: str, output: str, tape: str, dates=True, scenes=True, subjects=True):
    source = Path(video)
    if not source.is_file():
        raise ValueError('Escolha um arquivo de vídeo existente.')
    if not output.strip():
        raise ValueError('Escolha onde salvar os cortes.')
    if not re.fullmatch(r'[\w-]+', tape, flags=re.ASCII):
        raise ValueError('Identifique a fita usando letras, números, _ ou - (ex.: fita_003).')
    uv = shutil.which('uv') or str(Path.home() / '.local/bin/uv.exe')
    if not Path(uv).is_file():
        raise ValueError('O uv não foi encontrado neste computador.')
    work = Path(source.anchor) / 'Fuetos_processamento' / tape
    args = [uv, 'run', '--no-project', '--python', '3.12',
            str(ROOT / 'cortar_fita.py'), 'cortar', str(source.resolve()),
            '--saida', str(work), '--fita', tape, '--preset', 'veryfast']
    if scenes:
        args.append('--cenas')
    if dates:
        args.append('--datas')
        if subjects:
            args.append('--assuntos')
    return args


def result_path(line: str):
    for marker, kind in [('Pronto! Vídeos em: ', 'videos'), ('Pastas por assunto: ', 'subjects')]:
        if marker in line:
            return kind, line.split(marker, 1)[1].strip()
    return None


class App(tk.Tk):
    def __init__(self, video=None):
        super().__init__()
        self.title('Fuetos · Organizar fitas')
        self.geometry('900x850')
        self.minsize(800, 800)
        self.configure(bg='#f4f2ec')
        self.events = queue.Queue()
        self.process = None
        self.running = False
        self.cancelled = False
        self.results = {}
        self.join_job = None
        try:
            saved = json.loads(STATE.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            saved = {}
        if not video and saved.get('video') and not Path(saved['video']).is_file():
            try:
                catalog = json.loads(Path('E:/videos/Originais/originais.json').read_text(encoding='utf-8'))
                pending = next((item for item in catalog['fitas']
                                if item['status_cortes'] == 'pendente' and Path(item['arquivo']).is_file()), None)
                if pending:
                    saved.update(video=pending['arquivo'], tape=pending['fita'],
                                 output=str(Path('E:/videos/ParaGoogleFotos') / pending['fita']))
            except (OSError, ValueError, KeyError):
                pass
        self.video = tk.StringVar(value=video or saved.get('video', ''))
        self.output = tk.StringVar(value=saved.get('output', ''))
        self.tape = tk.StringVar(value=saved.get('tape', 'fita_003'))
        self.dates = tk.BooleanVar(value=saved.get('dates', True))
        self.scenes = tk.BooleanVar(value=saved.get('scenes', True))
        self.subjects = tk.BooleanVar(value=saved.get('subjects', True))
        self.trim = tk.BooleanVar(value=saved.get('trim', True))
        self.warning = None
        self.status = tk.StringVar(value='Pronto para começar')
        self.detail = tk.StringVar(value='Escolha uma gravação finalizada no OBS.')
        style = ttk.Style(self)
        style.theme_use('clam')
        style.configure('.', font=('Segoe UI', 10), background='#f4f2ec', foreground='#222c28')
        style.configure('TEntry', fieldbackground='#ffffff', padding=8)
        style.configure('TButton', padding=(15, 9))
        style.configure('Go.TButton', background='#245d4c', foreground='white', font=('Segoe UI', 11, 'bold'))
        style.map('Go.TButton', background=[('active', '#194536'), ('disabled', '#a8b4ae')])
        style.configure('TProgressbar', background='#245d4c', troughcolor='#e1e4dd')
        shell = ttk.Frame(self, padding=28)
        shell.pack(fill='both', expand=True)
        ttk.Label(shell, text='FUETOS  /  ACERVO DE FAMÍLIA', font=('Segoe UI', 9, 'bold'), foreground='#617367').pack(anchor='w')
        ttk.Label(shell, text='Da fita para a família.', font=('Georgia', 26), padding=(0, 9, 0, 3)).pack(anchor='w')
        ttk.Label(shell, text='Cortes, datas e organização em uma só execução.').pack(anchor='w', pady=(0, 22))
        self.inputs = []
        self.row(shell, '01  Gravação do OBS', self.video, self.choose_video, 'Escolher vídeo…')
        join_button = ttk.Button(shell, text='Juntar gravações da mesma fita…', command=self.choose_parts)
        join_button.pack(anchor='w', pady=(0, 12))
        self.inputs.append(join_button)
        self.row(shell, '02  Identificação da fita', self.tape)
        self.row(shell, '03  Salvar resultados em', self.output, self.choose_output, 'Escolher pasta…')
        options = ttk.Frame(shell)
        options.pack(fill='x', pady=(9, 5))
        for text, variable in [('Separar mudanças de cena', self.scenes), ('Ler datas da câmera e gravar nos MP4s', self.dates)]:
            widget = ttk.Checkbutton(options, text=text, variable=variable, command=self.options_changed)
            widget.pack(anchor='w', pady=3)
            self.inputs.append(widget)
        self.subject_check = ttk.Checkbutton(options, text='Agrupar por assunto somente os trechos sem data (IA local)', variable=self.subjects)
        self.subject_check.pack(anchor='w', pady=3)
        self.inputs.append(self.subject_check)
        widget = ttk.Checkbutton(options, text='Remover sobras finais e intervalos vazios maiores que 1 minuto (sem perda)', variable=self.trim)
        widget.pack(anchor='w', pady=3)
        self.inputs.append(widget)
        ttk.Label(shell, text='Data sem horário: 12h. Sem data confirmada: permanece sem data de filmagem.',
                  foreground='#617367', font=('Segoe UI', 9)).pack(anchor='w', pady=(3, 15))
        actions = ttk.Frame(shell)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='Processar fita', style='Go.TButton', command=self.start)
        self.start_button.pack(side='left')
        self.cancel_button = ttk.Button(actions, text='Interromper', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='left', padx=8)
        self.open_button = ttk.Button(actions, text='Abrir vídeos', command=lambda: self.open_result('videos'), state='disabled')
        self.open_button.pack(side='right')
        self.subject_button = ttk.Button(actions, text='Assuntos', command=lambda: self.open_result('subjects'), state='disabled')
        self.subject_button.pack(side='right', padx=6)
        if Path('E:/videos/Originais').is_dir():
            ttk.Button(actions, text='Originais', command=lambda: os.startfile('E:/videos/Originais')).pack(side='right', padx=6)
        ttk.Separator(shell).pack(fill='x', pady=17)
        ttk.Label(shell, textvariable=self.status, font=('Segoe UI', 11, 'bold')).pack(anchor='w')
        ttk.Label(shell, textvariable=self.detail, wraplength=790, foreground='#617367').pack(anchor='w', pady=(4, 8))
        self.progress = ttk.Progressbar(shell, mode='determinate', value=0)
        self.progress.pack(fill='x', pady=(0, 10))
        self.log = tk.Text(shell, height=7, wrap='word', bg='#eaece6', fg='#34483d',
                           font=('Consolas', 9), relief='flat', padx=10, pady=8, state='disabled')
        self.log.pack(fill='both', expand=True)
        ttk.Label(shell, text='Processamento local · Captura única sem recodificar; margens de 10s nas bordas', font=('Segoe UI', 9), foreground='#617367').pack(anchor='w', pady=(10, 0))
        if video or (self.video.get() and (not self.output.get() or self.output.get().endswith('_cortes'))):
            self.default_output()
        self.options_changed()
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.after(150, self.poll)

    def row(self, parent, label, variable, action=None, button=None):
        ttk.Label(parent, text=label, font=('Segoe UI', 10, 'bold')).pack(anchor='w', pady=(0, 5))
        line = ttk.Frame(parent)
        line.pack(fill='x', pady=(0, 12))
        entry = ttk.Entry(line, textvariable=variable)
        entry.pack(side='left', fill='x', expand=True)
        self.inputs.append(entry)
        if action:
            widget = ttk.Button(line, text=button, command=action)
            widget.pack(side='right', padx=(8, 0))
            self.inputs.append(widget)

    def default_output(self):
        source = Path(self.video.get())
        parent = Path('E:/videos/ParaGoogleFotos') if Path('E:/videos').is_dir() else source.parent / 'ParaGoogleFotos'
        self.output.set(str(parent / self.tape.get()))

    def choose_video(self):
        chosen = filedialog.askopenfilename(title='Escolha a gravação finalizada',
                    initialdir=str(Path(self.video.get()).parent) if self.video.get() else str(Path.home() / 'Videos'),
                    filetypes=[('Vídeos', '*.mkv *.mp4 *.mov *.avi *.mts *.m2ts'), ('Todos os arquivos', '*.*')])
        if chosen:
            self.video.set(chosen)
            match = re.fullmatch(r'fita_(\d+)', Path(chosen).stem, flags=re.IGNORECASE)
            if match:
                self.tape.set(f'fita_{int(match[1]):03}')
            self.default_output()

    def choose_output(self):
        chosen = filedialog.askdirectory(title='Pasta para os resultados')
        if chosen:
            self.output.set(chosen)

    def choose_parts(self):
        if not self.running:
            JoinDialog(self)

    def start_join(self, parts, destination, auto_process):
        if self.running:
            return
        self.join_job = (destination, auto_process)
        self.begin([sys.executable, str(ROOT / 'juntar_fitas.py'), *parts, '--saida', destination])

    def options_changed(self):
        self.subject_check.configure(state='normal' if self.dates.get() and not self.running else 'disabled')

    def save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        data = {key: getattr(self, key).get() for key in ('video', 'output', 'tape', 'dates', 'scenes', 'subjects', 'trim')}
        temporary = STATE.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(STATE)

    def start(self):
        if self.running:
            return
        try:
            args = command(self.video.get(), self.output.get(), self.tape.get().strip(), self.dates.get(), self.scenes.get(), self.subjects.get())
            self.save()
        except (OSError, ValueError) as error:
            messagebox.showerror('Confira os campos', str(error))
            return
        self.join_job = None
        self.begin(args)

    def begin(self, args):
        self.running, self.cancelled = True, False
        self.warning = None
        self.results = {}
        self.status.set('Juntando as gravações' if self.join_job else 'Analisando a gravação')
        self.detail.set('O progresso de cada etapa aparece abaixo. Você pode minimizar esta janela.')
        for widget in self.inputs:
            widget.configure(state='disabled')
        self.start_button.configure(state='disabled')
        self.cancel_button.configure(state='normal')
        self.open_button.configure(state='disabled')
        self.subject_button.configure(state='disabled')
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')
        self.progress.configure(mode='indeterminate')
        self.progress.start(15)
        threading.Thread(target=self.worker, args=(args, self.output.get(), self.trim.get()), daemon=True).start()

    def worker(self, args, final_folder, trim=False):
        log_path = STATE.parent / 'logs' / (time.strftime('%Y%m%d_%H%M%S') + f'_{time.time_ns() % 1000000000:09}.log')
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ, PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8')
            with log_path.open('w', encoding='utf-8') as logfile:
                videos = None
                def invoke(argv):
                    nonlocal videos
                    self.process = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    if self.cancelled:
                        subprocess.run(['taskkill', '/PID', str(self.process.pid), '/T', '/F'], capture_output=True,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    with self.process.stdout as output:
                        for line in output:
                            logfile.write(line)
                            logfile.flush()
                            self.events.put(('line', line.strip()))
                            parsed = result_path(line)
                            if parsed and parsed[0] == 'videos':
                                videos = Path(parsed[1])
                    return self.process.wait()
                code = invoke(args)
                if self.join_job:
                    if code == 0 and not self.cancelled:
                        self.events.put(('joined', self.join_job[0]))
                elif code == 0 and not self.cancelled:
                    report = videos.parent / 'exportacao.json' if videos else None
                    if not videos or ('--datas' in args and not report.is_file()):
                        raise ValueError('Relatório de exportação não encontrado; os cortes foram preservados.')
                    self.events.put(('line', 'Organizando a pasta final da fita…'))
                    code = invoke([sys.executable, str(ROOT / 'organizar_acervo.py'), 'publicar',
                                   str(report if report.is_file() else videos), final_folder])
                    if code == 0:
                        self.events.put(('line', 'Pronto! Vídeos em: ' + str(Path(final_folder).resolve())))
                        if trim and '--datas' in args and not self.cancelled:
                            dated_plan = json.loads(report.read_text(encoding='utf-8'))['plano']
                            trimmed = invoke([sys.executable, str(ROOT / 'enxugar_captura.py'), dated_plan, '--substituir'])
                            if trimmed == 0 and not self.cancelled:
                                trimmed = invoke([sys.executable, str(ROOT / 'compactar_intervalos.py'), dated_plan, '--substituir'])
                            if trimmed:
                                self.events.put(('warning', 'Vídeos prontos; confira o log da captura única.'))
            self.process = None
            self.events.put(('done', code))
        except Exception as error:
            self.events.put(('line', f'Erro: {error}'))
            self.events.put(('done', -1))

    def poll(self):
        # Limit work per tick so ffmpeg's progress output cannot freeze the window.
        for _ in range(100):
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'done':
                self.finish(value)
                continue
            if kind == 'joined':
                self.video.set(value)
                match = re.fullmatch(r'fita_(\d+)', Path(value).stem, flags=re.IGNORECASE)
                if match:
                    self.tape.set(f'fita_{int(match[1]):03}')
                if not self.output.get():
                    self.default_output()
                try:
                    self.save()
                except OSError as error:
                    self.warning = f'Fita unida; não foi possível salvar as preferências: {error}'
                continue
            if kind == 'warning':
                self.warning = value
                continue
            if not value:
                continue
            parsed = result_path(value)
            if parsed:
                self.results[parsed[0]] = parsed[1]
            if self.join_job:
                self.status.set('Juntando as gravações')
            elif 'OCR ' in value or 'primeiros quadros' in value or 'saltos' in value:
                self.status.set('Lendo as datas da câmera')
            elif 'Exportando' in value or 'Reaproveitado' in value:
                self.status.set('Gerando os vídeos com metadados')
            elif 'CLIP' in value or 'assunto' in value.lower():
                self.status.set('Organizando os trechos sem data')
            elif 'recodificar' in value or 'pacotes' in value or 'intervalo(s)' in value:
                self.status.set('Removendo trechos vazios da captura única')
            if value.startswith(('frame=', 'fps=', 'stream_', 'bitrate=', 'total_size=',
                                 'out_time', 'dup_frames=', 'drop_frames=', 'speed=', 'progress=')):
                continue
            if not value.startswith(('frame=', 'size=')):
                self.detail.set(value[-220:])
            self.log.configure(state='normal')
            self.log.insert('end', value + '\n')
            if int(self.log.index('end-1c').split('.')[0]) > 350:
                self.log.delete('1.0', '100.0')
            self.log.see('end')
            self.log.configure(state='disabled')
        self.after(150, self.poll)

    def finish(self, code):
        join_job, self.join_job = self.join_job, None
        self.running = False
        self.progress.stop()
        self.progress.configure(mode='determinate', value=100 if code == 0 else 0)
        for widget in self.inputs:
            widget.configure(state='normal')
        self.options_changed()
        self.start_button.configure(state='normal')
        self.cancel_button.configure(state='disabled')
        for key, widget in [('videos', self.open_button), ('subjects', self.subject_button)]:
            widget.configure(state='normal' if Path(self.results.get(key, '__missing__')).is_dir() else 'disabled')
        self.status.set('Fita pronta!' if code == 0 else ('Processamento interrompido' if self.cancelled else 'Não foi possível concluir'))
        if code == 0 and self.warning:
            self.status.set(self.warning)
        self.detail.set('Clique em Abrir vídeos para acessar os cortes finais.' if code == 0 else 'Veja os detalhes abaixo. O log completo está em ' + str(STATE.parent / 'logs'))
        if join_job and code == 0 and not self.cancelled:
            self.status.set('Gravações unidas!')
            self.detail.set('A fita unida está selecionada. Clique em Processar fita para continuar.')
            if join_job[1]:
                self.after(100, self.start)

    def cancel(self):
        if not self.running:
            return
        if not messagebox.askyesno('Interromper processamento?', 'Os cortes já concluídos serão mantidos. O vídeo original será preservado. Interromper agora?'):
            return
        self.cancelled = True
        self.cancel_button.configure(state='disabled')
        def stop():
            process = self.process
            # This process and all ffmpeg/OCR descendants belong to this job only.
            if process is not None and process.poll() is None:
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                               capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        threading.Thread(target=stop, daemon=True).start()

    def open_result(self, key):
        folder = self.results.get(key)
        if folder and Path(folder).is_dir():
            os.startfile(folder)

    def close(self):
        if self.running:
            messagebox.showinfo('Processamento em andamento', 'Minimize para continuar processando. Para encerrar, clique em Interromper primeiro.')
            return
        try:
            self.save()
        except OSError:
            pass
        self.destroy()


class JoinDialog(tk.Toplevel):
    """Seleção e ordem explícitas antes de iniciar o trabalho em segundo plano."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.parts = []
        self.title('Juntar gravações da mesma fita')
        self.geometry('760x520')
        self.minsize(640, 450)
        self.transient(app)
        self.grab_set()
        shell = ttk.Frame(self, padding=20)
        shell.pack(fill='both', expand=True)
        ttk.Label(shell, text='Uma fita, várias gravações', font=('Segoe UI', 15, 'bold')).pack(anchor='w')
        ttk.Label(shell, text='Pare a gravação no OBS antes de juntar. Confira a ordem de reprodução.',
                  wraplength=680).pack(anchor='w', pady=(6, 12))
        line = ttk.Frame(shell)
        line.pack(fill='both', expand=True)
        scrollbar = ttk.Scrollbar(line, orient='vertical')
        scrollbar.pack(side='right', fill='y')
        self.listbox = tk.Listbox(line, font=('Segoe UI', 10), activestyle='dotbox',
                                 exportselection=False, yscrollcommand=scrollbar.set)
        self.listbox.pack(fill='both', expand=True)
        scrollbar.configure(command=self.listbox.yview)
        controls = ttk.Frame(shell)
        controls.pack(fill='x', pady=10)
        for text, action in [('Adicionar…', self.add), ('Subir', lambda: self.move(-1)),
                             ('Descer', lambda: self.move(1)), ('Remover', self.remove)]:
            ttk.Button(controls, text=text, command=action).pack(side='left', padx=(0, 6))
        self.auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(shell, text='Processar a fita automaticamente após juntar (opções da tela principal)',
                        variable=self.auto).pack(anchor='w', pady=(2, 8))
        ttk.Label(shell, text='Cria um novo MKV sem recompressão. Os trechos originais são preservados.\n'
                  'Use somente partes da mesma fita e com as mesmas configurações de captura.',
                  wraplength=680, foreground='#617367').pack(anchor='w', pady=(0, 12))
        actions = ttk.Frame(shell)
        actions.pack(fill='x')
        ttk.Button(actions, text='Salvar fita unida…', style='Go.TButton', command=self.submit).pack(side='left')
        ttk.Button(actions, text='Cancelar', command=self.destroy).pack(side='right')

    def refresh(self, selected=None):
        self.listbox.delete(0, 'end')
        for index, part in enumerate(self.parts, 1):
            self.listbox.insert('end', f'{index:02}  {Path(part).name}  —  {Path(part).parent}')
        if selected is not None:
            self.listbox.selection_set(selected)
            self.listbox.see(selected)

    def add(self):
        chosen = filedialog.askopenfilenames(parent=self, title='Escolha as partes da mesma fita',
            initialdir=str(Path(self.parts[-1]).parent) if self.parts else str(Path.home() / 'Videos'),
            filetypes=[('Vídeos', '*.mkv *.mp4 *.mov *.avi *.mts *.m2ts'), ('Todos os arquivos', '*.*')])
        # Natural name order handles both OBS timestamps and parte_2 / parte_10.
        ordered = sorted(chosen, key=lambda p: tuple(
            (0, int(piece)) if piece.isdigit() else (1, piece.casefold())
            for piece in re.split(r'(\d+)', Path(p).name)))
        existing = {os.path.normcase(str(Path(p).resolve())) for p in self.parts}
        for part in ordered:
            key = os.path.normcase(str(Path(part).resolve()))
            if key not in existing:
                self.parts.append(part)
                existing.add(key)
        self.refresh()

    def move(self, delta):
        selection = self.listbox.curselection()
        if selection and 0 <= selection[0] + delta < len(self.parts):
            index = selection[0]
            self.parts[index], self.parts[index + delta] = self.parts[index + delta], self.parts[index]
            self.refresh(index + delta)

    def remove(self):
        selection = self.listbox.curselection()
        if selection:
            self.parts.pop(selection[0])
            self.refresh(min(selection[0], len(self.parts) - 1) if self.parts else None)

    def submit(self):
        if len(self.parts) < 2:
            messagebox.showerror('Escolha as partes', 'Adicione pelo menos duas gravações da mesma fita.', parent=self)
            return
        destination = filedialog.asksaveasfilename(parent=self, title='Salvar a fita unida',
            initialdir=str(Path(self.parts[0]).parent),
            initialfile=self.app.tape.get() + '_unida.mkv', defaultextension='.mkv',
            filetypes=[('Fita MKV sem recompressão', '*.mkv')])
        if not destination:
            return
        if Path(destination).exists():
            messagebox.showerror('Escolha outro nome', 'O destino já existe e será preservado.', parent=self)
            return
        if self.auto.get():
            try:
                command(self.parts[0], self.app.output.get(), self.app.tape.get().strip(),
                        self.app.dates.get(), self.app.scenes.get(), self.app.subjects.get())
            except (OSError, ValueError) as error:
                messagebox.showerror('Confira a tela principal', str(error) + '\nDesmarque o processamento automático para somente juntar.', parent=self)
                return
        parts, auto = list(self.parts), self.auto.get()
        self.destroy()
        self.app.start_join(parts, destination, auto)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('video', nargs='?')
    args = parser.parse_args()
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    App(args.video).mainloop()
