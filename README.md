# Curabit

<img src="curabit.png" alt="Curabit icon" width="128">

**English** | [Português](#português)

Curabit recovers deleted files from USB drives, memory cards and disk images. It comes with a simple desktop window and a command-line tool, both written in Python.

The program looks for the files themselves in the raw contents of the disk (*file carving*), so it can find files that no longer appear in any folder. **The source is only ever opened for reading.**

## Contents

- [Before you start](#before-you-start)
- [Features](#features)
- [Requirements](#requirements)
- [Using the window](#using-the-window)
- [Using the command line](#using-the-command-line)
- [Understanding the results](#understanding-the-results)
- [How it works](#how-it-works)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [License](#license)

## Before you start

1. **Stop using the drive.** Anything new written to it may overwrite the deleted files for good.
2. **Do not format or repair it** if Windows offers to. Recover your files first.
3. **Save to a different disk.** The program refuses to save to the source itself, and asks or warns you when it cannot tell the disks apart.
4. **If the drive is failing, create an image first** and scan the image. The drive is then read only once.

Only use it on drives that you own or have permission to examine.

## Features

- Block map showing which parts of the drive are empty, have data or have recovered files
- Finds JPG, PNG, GIF, PDF, ZIP, DOCX, XLSX, PPTX, MP4, MOV, HEIC and MP3 files
- Checks the structure of each file, and its checksums when the format has them
- Restores original names on FAT32 drives when the directory entry still exists
- Thumbnails, filter by type and an option to hide duplicates
- Spreadsheet export (`.xlsx`) and a CSV report with the SHA-256 of every file
- Copies a whole drive to an image file
- Reopens the results of earlier scans
- Light and dark themes

## Requirements

**On Windows, `Curabit.exe` needs no installation and no Python.** Download it from the *Releases* page of this repository.

The executable is not digitally signed, so Windows may show an "unrecognized app" warning and some antivirus programs may raise a false alarm. If you prefer, run the Python code or [build the executable](#building-the-executable) yourself.

Reading a physical drive requires Administrator rights; image files do not.

To run the Python code, you need:

- Python 3.9 or newer, with Tkinter (included in the standard Windows installer)

Nothing else has to be installed. Two packages are optional:

| Package | What it adds |
|---|---|
| `pillow` | Thumbnails in the window |
| `tqdm` | A more detailed progress bar on the command line |

```
pip install pillow tqdm
```

Developed and tested on Windows 10 with Python 3.12. The code also supports Linux and macOS, but has not been tested on them.

## Using the window

Double-click **`Curabit.exe`** or, with the Python code on Windows, **`Curabit.bat`**. On any system, you can also run:

```
python carver_gui.py
```

1. In **Source**, choose the drive, or click **Open image...** to use an image file. On Linux and macOS, drives are not listed: type the device path (such as `/dev/sdb`) and run the program with `sudo`.
2. In **Save to**, choose a folder on another disk. Each scan creates its own `recovered_DATE_TIME` folder there.
3. Select the **Types** to look for and the **Max file size**. Raise the limit to recover long videos.
4. Click **Start scan**. For a physical drive, Windows asks for permission, and the program reopens as Administrator with your choices kept.
5. Double-click a file in the list to open it, or use **Open folder** and **Export spreadsheet...**.

| Block color | Meaning |
|---|---|
| Gray | Not read yet |
| White (black in the dark theme) | Empty (only zeros, or only `FF` bytes) |
| Blue | Has data |
| Green | Has recovered files |

"Has data" does not mean the space is in use: deleted files leave their data behind until something overwrites it.

Other buttons:

- **Create image...** copies the whole source to a file, then selects that file as the source. It needs as much free space as the full size of the drive.
- **Open previous scan...** shows the results of an earlier scan. Scans made on the command line have no block map.
- **Stop** ends the scan and keeps what was already recovered. If an image was being created, the incomplete image is deleted.
- **Dark theme** switches between the light and dark themes. The first time, Curabit follows the Windows setting (light on other systems); your choice is then saved in `.curabit.json`, in your user folder. Message and file selection dialogs keep the look of the system.

## Using the command line

Scan an image:

```
python file_carver.py --source usb.img --output recovered
```

Scan drive `E:` on Windows, in a terminal opened as Administrator:

```
python file_carver.py --source \\.\E: --output D:\recovered
```

Scan a device on Linux:

```
sudo python3 file_carver.py --source /dev/sdb --output /mnt/other/recovered
```

Look only for photos and PDFs, up to 200 MB each:

```
python file_carver.py --source usb.img --output recovered --types jpg,png,pdf --max-size 200M
```

Create an image and then scan it:

```
python file_carver.py --source \\.\E: --create-image D:\usb.img --output D:\recovered
```

| Option | Description | Default |
|---|---|---|
| `--source`, `-s` | Image file or device to read | Required |
| `--output`, `-o` | Output folder, new or empty, on another disk | - |
| `--create-image` | Copies the source to this file | - |
| `--types`, `-t` | Types to look for, separated by commas or spaces | All |
| `--max-size`, `-m` | Maximum size of each file (`200M`, `4G`) | `50M` |
| `--chunk-size`, `-c` | Size of each read | `4M` |
| `--keep-partial` | Also saves truncated or corrupted files | Off |

Use `--output`, `--create-image` or both. `zip` also includes DOCX, XLSX and PPTX; `mp4` also includes MOV and HEIC.

## Understanding the results

```
recovered_20250131_153000/
├── jpg/
│   ├── IMG_0042.jpg            original name found
│   └── 00000012582912.jpg      name unknown: position on the disk, in bytes
├── pdf/
├── recovery_log.csv            report
└── scan.json                   block map (window only)
```

| Status | Meaning |
|---|---|
| `verified` | The file's internal checksums match. Available for PNG and ZIP-based files |
| `complete` | The structure is valid, but there were no checksums to confirm the contents |
| `damaged` | Some of the contents are corrupted; the file may still open |
| `partial` | Truncated or corrupted file, saved only with `--keep-partial` |

| Origin | Meaning |
|---|---|
| `deleted` | The file had been deleted |
| `existing` | The file is still on the drive as a normal file |
| *(empty)* | No directory entry was found, so it is unknown |

`recovery_log.csv` has the columns `file`, `type`, `start_offset`, `size`, `sha256`, `status`, `original_name` and `origin`. It is written during the scan, so it survives an interruption.

## How it works

1. The source is read in blocks that overlap slightly, so that a header split between two blocks is not missed.
2. When a known header is found, the program follows the internal structure of that format to work out where the file ends.
3. The file is checked, copied to the output folder and added to the report.
4. On FAT32, its position is matched against the directory entries, including deleted ones, to find its original name.

Unreadable sectors are treated as zeros and reported at the end.

## Limitations

- **Overwritten data cannot be recovered**, by this or any other program.
- **Fragmented files**, stored in separate pieces, usually cannot be recovered whole.
- **SSDs** often erase deleted data on their own (TRIM), leaving nothing to find.
- **Encrypted drives** (such as BitLocker) must be unlocked and scanned by drive letter.
- **Original names** are only available on FAT32, not on NTFS or exFAT, and are usually lost after formatting.
- **MP3** files are only found if they start with an ID3 tag, and a truncated one may be shown as `complete`.
- **Files still on the drive** are recovered too, along with images stored inside other programs' files.
- **Thumbnails** are only shown for JPG, PNG and GIF.

## Troubleshooting

| Problem | What to do |
|---|---|
| Permission denied | Run as Administrator (Windows) or with `sudo` (Linux and macOS) |
| "The output folder is not empty" | Choose a new or empty folder |
| A video was not recovered | Raise the maximum size; it may also be fragmented |
| The image could not be created | Check the free space. FAT32 disks do not accept files of 4 GB or more |
| Too many small icons | Filter by type, or leave PNG out of the scan |
| No thumbnails | Run `pip install pillow` |
| The window does not open | Run `python carver_gui.py` in a terminal to see the error |

## Development

| File | Purpose |
|---|---|
| `file_carver.py` | Recovery engine and command line |
| `fat32.py` | Original names from FAT32 |
| `carver_gui.py` | Desktop window |
| `test_carver.py` | Automated tests |
| `Curabit.bat` | Opens the window on Windows |
| `build_exe.bat` | Builds `Curabit.exe` |
| `curabit.ico`, `curabit.png` | Icon |

Run the tests, which use small simulated images and need no real drive:

```
python -m unittest test_carver -v
```

To support another format with a fixed beginning and end, add it to `SIGNATURES` in `file_carver.py`:

```python
SIGNATURES["rtf"] = Signature("rtf", b"{\\rtf1", footer=b"}\x00")
```

Formats without a fixed ending need their own extractor function; `extract_png` is a good example to follow.

### Building the executable

On Windows, with Python installed, run:

```
build_exe.bat
```

It downloads PyInstaller and Pillow into a separate environment (`.venv-build`) and creates `dist\Curabit.exe`. The executable only contains the window, not the command-line tool.

## License

[MIT](LICENSE)

---

# Português

[English](#curabit) | **Português**

O Curabit recupera arquivos apagados de pendrives, cartões de memória e imagens de disco. Tem uma janela simples e uma ferramenta de linha de comando, ambas feitas em Python. A interface do programa está em inglês.

O programa procura os próprios arquivos no conteúdo bruto do disco (*file carving*), por isso encontra arquivos que já não aparecem em nenhuma pasta. **A origem é aberta somente para leitura.**

## Índice

- [Antes de começar](#antes-de-começar)
- [Recursos](#recursos)
- [Requisitos](#requisitos)
- [Como usar a janela](#como-usar-a-janela)
- [Como usar a linha de comando](#como-usar-a-linha-de-comando)
- [Como entender os resultados](#como-entender-os-resultados)
- [Como funciona](#como-funciona)
- [Limitações](#limitações)
- [Solução de problemas](#solução-de-problemas)
- [Desenvolvimento](#desenvolvimento)
- [Licença](#licença)

## Antes de começar

1. **Pare de usar o pendrive.** Qualquer coisa nova gravada nele pode apagar de vez os arquivos excluídos.
2. **Não formate nem repare** se o Windows oferecer. Recupere os arquivos primeiro.
3. **Salve em outro disco.** O programa se recusa a salvar na própria origem, e pergunta ou avisa quando não consegue distinguir os discos.
4. **Se o pendrive estiver falhando, crie uma imagem primeiro** e faça a varredura nela. Assim, ele é lido uma única vez.

Use somente em discos seus ou que você tenha permissão para examinar.

## Recursos

- Mapa de blocos que mostra quais partes do disco estão vazias, têm dados ou têm arquivos recuperados
- Encontra arquivos JPG, PNG, GIF, PDF, ZIP, DOCX, XLSX, PPTX, MP4, MOV, HEIC e MP3
- Confere a estrutura de cada arquivo e as somas de verificação, quando o formato as tem
- Recupera os nomes originais em FAT32, quando o registro do arquivo ainda existe
- Miniaturas, filtro por tipo e opção de ocultar repetidos
- Exportação para planilha (`.xlsx`) e relatório CSV com o SHA-256 de cada arquivo
- Copia um disco inteiro para um arquivo de imagem
- Reabre os resultados de varreduras anteriores
- Temas claro e escuro

## Requisitos

**No Windows, o `Curabit.exe` dispensa instalação e não precisa do Python.** Baixe-o na página *Releases* deste repositório.

O executável não tem assinatura digital, então o Windows pode mostrar um aviso de "aplicativo não reconhecido", e alguns antivírus podem dar alarme falso. Se preferir, execute o código Python ou [gere o executável](#como-gerar-o-executável) você mesmo.

Ler um disco físico exige permissão de Administrador; arquivos de imagem não.

Para executar o código Python, você precisa de:

- Python 3.9 ou mais novo, com Tkinter (incluído no instalador padrão do Windows)

Não é preciso instalar mais nada. Dois pacotes são opcionais:

| Pacote | O que acrescenta |
|---|---|
| `pillow` | Miniaturas na janela |
| `tqdm` | Barra de progresso mais detalhada na linha de comando |

```
pip install pillow tqdm
```

Desenvolvido e testado no Windows 10 com Python 3.12. O código também prevê Linux e macOS, mas não foi testado neles.

## Como usar a janela

Dê dois cliques no **`Curabit.exe`** ou, com o código Python no Windows, no **`Curabit.bat`**. Em qualquer sistema, você também pode executar:

```
python carver_gui.py
```

1. Em **Source** (origem), escolha o disco ou clique em **Open image...** para usar um arquivo de imagem. No Linux e no macOS, os discos não são listados: digite o caminho do dispositivo (como `/dev/sdb`) e execute o programa com `sudo`.
2. Em **Save to** (salvar em), escolha uma pasta em outro disco. Cada varredura cria nela sua própria pasta `recovered_DATA_HORA`.
3. Marque os tipos em **Types** e defina o tamanho máximo em **Max file size**. Aumente o limite para recuperar vídeos longos.
4. Clique em **Start scan** (iniciar varredura). Para um disco físico, o Windows pede permissão, e o programa reabre como Administrador mantendo suas escolhas.
5. Dê dois cliques em um arquivo da lista para abri-lo, ou use **Open folder** (abrir pasta) e **Export spreadsheet...** (exportar planilha).

| Cor do bloco | Significado |
|---|---|
| Cinza | Ainda não lido |
| Branco (preto no tema escuro) | Vazio (só zeros ou só bytes `FF`) |
| Azul | Tem dados |
| Verde | Tem arquivos recuperados |

"Tem dados" não quer dizer que o espaço está em uso: os arquivos apagados deixam seus dados no disco até que algo seja gravado por cima.

Outros botões:

- **Create image...** (criar imagem) copia a origem inteira para um arquivo e já o seleciona como origem. Precisa de espaço livre igual ao tamanho total do disco.
- **Open previous scan...** (abrir varredura anterior) mostra os resultados de uma varredura já feita. As feitas pela linha de comando não têm mapa de blocos.
- **Stop** (parar) encerra a varredura e mantém o que já foi recuperado. Se uma imagem estava sendo criada, a imagem incompleta é apagada.
- **Dark theme** (tema escuro) alterna entre os temas claro e escuro. Na primeira vez, o Curabit segue a configuração do Windows (claro nos outros sistemas); depois, sua escolha fica salva em `.curabit.json`, na sua pasta de usuário. As janelas de mensagem e de seleção de arquivos mantêm a aparência do sistema.

## Como usar a linha de comando

Examinar uma imagem:

```
python file_carver.py --source usb.img --output recovered
```

Examinar a unidade `E:` no Windows, em um terminal aberto como Administrador:

```
python file_carver.py --source \\.\E: --output D:\recovered
```

Examinar um dispositivo no Linux:

```
sudo python3 file_carver.py --source /dev/sdb --output /mnt/other/recovered
```

Procurar só fotos e PDFs, de até 200 MB cada:

```
python file_carver.py --source usb.img --output recovered --types jpg,png,pdf --max-size 200M
```

Criar uma imagem e depois examiná-la:

```
python file_carver.py --source \\.\E: --create-image D:\usb.img --output D:\recovered
```

| Opção | Descrição | Padrão |
|---|---|---|
| `--source`, `-s` | Arquivo de imagem ou dispositivo a ler | Obrigatória |
| `--output`, `-o` | Pasta de saída, nova ou vazia, em outro disco | - |
| `--create-image` | Copia a origem para este arquivo | - |
| `--types`, `-t` | Tipos a procurar, separados por vírgulas ou espaços | Todos |
| `--max-size`, `-m` | Tamanho máximo de cada arquivo (`200M`, `4G`) | `50M` |
| `--chunk-size`, `-c` | Tamanho de cada leitura | `4M` |
| `--keep-partial` | Também salva arquivos cortados ou corrompidos | Desligada |

Use `--output`, `--create-image` ou as duas. `zip` também inclui DOCX, XLSX e PPTX; `mp4` também inclui MOV e HEIC.

## Como entender os resultados

```
recovered_20250131_153000/
├── jpg/
│   ├── IMG_0042.jpg            nome original encontrado
│   └── 00000012582912.jpg      nome desconhecido: posição no disco, em bytes
├── pdf/
├── recovery_log.csv            relatório
└── scan.json                   mapa de blocos (só pela janela)
```

| Status | Significado |
|---|---|
| `verified` | As somas de verificação internas do arquivo conferem. Disponível para PNG e arquivos baseados em ZIP |
| `complete` | A estrutura é válida, mas não havia somas de verificação para confirmar o conteúdo |
| `damaged` | Parte do conteúdo está corrompida; o arquivo ainda pode abrir |
| `partial` | Arquivo cortado ou corrompido, salvo somente com `--keep-partial` |

| Origin (origem) | Significado |
|---|---|
| `deleted` | O arquivo tinha sido apagado |
| `existing` | O arquivo ainda está no disco, como um arquivo normal |
| *(vazio)* | Nenhum registro do arquivo foi encontrado, então não dá para saber |

O `recovery_log.csv` tem as colunas `file` (arquivo), `type` (tipo), `start_offset` (posição inicial), `size` (tamanho), `sha256`, `status`, `original_name` (nome original) e `origin` (origem). Ele é gravado durante a varredura, então não se perde se ela for interrompida.

## Como funciona

1. A origem é lida em blocos com uma pequena sobreposição, para não perder um cabeçalho dividido entre dois blocos.
2. Ao encontrar um cabeçalho conhecido, o programa segue a estrutura interna do formato para descobrir onde o arquivo termina.
3. O arquivo é conferido, copiado para a pasta de saída e incluído no relatório.
4. Em FAT32, a posição é comparada com os registros das pastas, inclusive os apagados, para achar o nome original.

Setores ilegíveis são tratados como zeros e informados no final.

## Limitações

- **Dados sobrescritos não podem ser recuperados**, nem por este programa nem por outro.
- **Arquivos fragmentados**, gravados em pedaços separados, normalmente não voltam inteiros.
- **SSDs** costumam limpar sozinhos os dados apagados (TRIM), sem deixar nada para encontrar.
- **Discos criptografados** (com BitLocker, por exemplo) precisam ser desbloqueados e examinados pela letra da unidade.
- **Nomes originais** só estão disponíveis em FAT32, não em NTFS nem exFAT, e normalmente se perdem depois de formatar.
- **MP3** só é encontrado se começar com uma etiqueta ID3, e um arquivo cortado pode aparecer como `complete`.
- **Arquivos que ainda estão no disco** também são recuperados, assim como imagens guardadas dentro de arquivos de outros programas.
- **Miniaturas** só aparecem para JPG, PNG e GIF.

## Solução de problemas

| Problema | O que fazer |
|---|---|
| Permissão negada | Execute como Administrador (Windows) ou com `sudo` (Linux e macOS) |
| "The output folder is not empty" | Escolha uma pasta nova ou vazia |
| Um vídeo não foi recuperado | Aumente o tamanho máximo; ele também pode estar fragmentado |
| Não foi possível criar a imagem | Confira o espaço livre. Discos FAT32 não aceitam arquivos de 4 GB ou mais |
| Muitos ícones pequenos | Filtre por tipo ou deixe PNG fora da varredura |
| Sem miniaturas | Execute `pip install pillow` |
| A janela não abre | Execute `python carver_gui.py` em um terminal para ver o erro |

## Desenvolvimento

| Arquivo | Função |
|---|---|
| `file_carver.py` | Motor de recuperação e linha de comando |
| `fat32.py` | Nomes originais em FAT32 |
| `carver_gui.py` | Janela do programa |
| `test_carver.py` | Testes automatizados |
| `Curabit.bat` | Abre a janela no Windows |
| `build_exe.bat` | Gera o `Curabit.exe` |
| `curabit.ico`, `curabit.png` | Ícone |

Execute os testes, que usam pequenas imagens simuladas e não precisam de um disco real:

```
python -m unittest test_carver -v
```

Para incluir outro formato com início e fim fixos, adicione-o a `SIGNATURES` em `file_carver.py`:

```python
SIGNATURES["rtf"] = Signature("rtf", b"{\\rtf1", footer=b"}\x00")
```

Formatos sem um final fixo precisam de uma função extratora própria; `extract_png` é um bom exemplo a seguir.

### Como gerar o executável

No Windows, com o Python instalado, execute:

```
build_exe.bat
```

Ele baixa o PyInstaller e o Pillow em um ambiente separado (`.venv-build`) e cria o `dist\Curabit.exe`. O executável contém somente a janela, não a ferramenta de linha de comando.

## Licença

[MIT](LICENSE)
