# Fuetos

Ferramenta local para organizar capturas de fitas de câmera: juntar gravações
interrompidas, separar cenas, reconhecer datas na imagem e preparar os vídeos
para um acervo de família ou envio manual ao Google Fotos.

Desenvolvido e testado no Windows com Python 3.12 e FFmpeg. A interface usa Tkinter.
Os scripts de linha de comando também estão disponíveis; a interface, os atalhos
e alguns utilitários mantêm integrações específicas do Windows.

## Recursos

- União de partes da mesma fita em MKV, sem recompressão e sem sobrescrever arquivos.
- Correção de DTS em capturas H.264 do OBS com mudanças na reordenação de quadros.
- Validação da união por duração, contagem e hashes dos pacotes por faixa, além
  dos tempos de apresentação e do sincronismo entre áudio e vídeo.
- Detecção de intervalos pretos/azuis e mudanças de cena.
- OCR local das datas e horários exibidos pela câmera, com metadados nos MP4s.
- Agrupamento opcional dos trechos sem data usando CLIP local.
- Remoção opcional e validada de sobras finais e intervalos internos longos.
- Conversão auxiliar de HEIC/HEIF para JPG ou PNG.

## Requisitos

Instale Git, [uv](https://docs.astral.sh/uv/) e
[FFmpeg](https://ffmpeg.org/download.html). `uv`, `ffmpeg` e `ffprobe` precisam
estar no PATH. No Windows, a instalação padrão de uv em `%USERPROFILE%\.local\bin`
também é reconhecida pelo atalho.

O uv obtém o Python e instala as dependências declaradas em cada script na
primeira execução. A leitura de datas usa RapidOCR/ONNX; o agrupamento usa
Pillow, ONNX Runtime e tokenizers. Os modelos necessários podem ser baixados
na primeira utilização e ficam no cache local.

## Recuperar e abrir o projeto

```powershell
git clone https://github.com/GiovanniMori/fuetos.git
cd fuetos
uv run --no-project --python 3.12 fitas_gui.py
```

No Windows, também é possível abrir `Abrir Fitas.vbs` com dois cliques.
Selecione uma captura finalizada no OBS, informe a identificação da fita e
confira a pasta de saída antes de iniciar.

### Juntar gravações interrompidas

Na interface, clique em **Juntar gravações da mesma fita…**, adicione as partes
e confira a ordem com **Subir/Descer**. Salve em um **novo arquivo `.mkv`**.
Opcionalmente, deixe marcada a continuação automática para processar a fita
com as opções da tela principal.

Pelo terminal, a ordem dos argumentos define a reprodução:

```powershell
uv run --no-project --python 3.12 juntar_fitas.py "D:\Capturas\parte_1.mkv" "D:\Capturas\parte_2.mkv" --saida "D:\Capturas\fita_001_unida.mkv"
```

Use partes da mesma fita, finalizadas e com configurações compatíveis de áudio
e vídeo. A união preserva todas as faixas de áudio/vídeo e os arquivos de entrada.
Ela requer espaço para uma nova cópia completa e não recupera momentos que a
câmera deixou de gravar. Se a validação falhar, o resultado não é publicado.

### Analisar e separar uma fita

```powershell
# Análise sem exportar os cortes
uv run --no-project --python 3.12 cortar_fita.py analisar "D:\Capturas\fita_001.mkv" --cenas

# Fluxo completo: cenas, datas e assuntos nos trechos sem data
uv run --no-project --python 3.12 cortar_fita.py cortar "D:\Capturas\fita_001.mkv" --cenas --datas --fita fita_001 --assuntos
```

Consulte `--help` em cada script para opções e comandos adicionais.
[LEIA-ME.txt](LEIA-ME.txt) contém a documentação detalhada e notas históricas da
instalação original; seus caminhos e números de fitas são exemplos locais.

## Arquivos principais

| Arquivo | Função |
| --- | --- |
| `fitas_gui.py` | Interface Windows e execução das etapas em segundo plano |
| `juntar_fitas.py` | União sem recompressão e validação de integridade/timestamps |
| `cortar_fita.py` | Análise visual, plano de cortes e exportação |
| `organizar_datas.py` | OCR e organização das datas da câmera |
| `agrupar_assuntos.py`, `clip_local.py` | Classificação local por assunto |
| `organizar_acervo.py` | Publicação dos cortes na pasta final |
| `enxugar_captura.py`, `compactar_intervalos.py` | Compactação validada das capturas |
| `preparar_google_fotos.py` | Metadados para exportações anteriores |
| `revisar_datas_cache.py` | Revisão do cache de datas |
| `converter_heic.py` | Conversão de fotos; veja [LEIA-ME-HEIC.txt](LEIA-ME-HEIC.txt) |

## Dados, limites e comportamento

- O processamento de imagens e vídeos é local. Não há upload automático.
  A instalação de dependências e o primeiro download de modelos exigem internet.
- A união é sem recompressão. Os cortes exportados são recodificados em H.264/AAC.
- OCR e classificação por assunto são heurísticos; revise resultados importantes.
  Datas desconhecidas não recebem uma data de filmagem inventada.
- A opção de remover sobras/intervalos **pode substituir a captura selecionada**
  após validação. Guarde um backup independente antes de usar essa opção.
- A interface lembra preferências em `%LOCALAPPDATA%\Fuetos\interface.json`;
  logs ficam em `%LOCALAPPDATA%\Fuetos\logs`.
- Para compatibilidade com o acervo original, a interface detecta algumas pastas
  históricas em `E:\videos` quando existem; sem elas, usa caminhos próximos da
  captura. Confira a identificação da fita e a pasta de saída em cada execução.
- O utilitário de migração pessoal `reunir_originais.py`, seus backups, mídias e
  relatórios privados não fazem parte deste repositório.

## Testes

Com FFmpeg e uv no PATH, execute na pasta do projeto:

```powershell
uv run --no-project --python 3.12 --with "numpy>=2,<3" --with "Pillow>=11.3,<14" --with "tzdata>=2025" python -m unittest discover -v
```

Os testes usam arquivos temporários e vídeos sintéticos. O teste de integração
da interface requer uma sessão gráfica do Windows com Tkinter disponível.
Nenhum vídeo pessoal é necessário para executar a suíte.

## Licença

[MIT](LICENSE). Dependências, FFmpeg e modelos baixados mantêm suas próprias licenças.
