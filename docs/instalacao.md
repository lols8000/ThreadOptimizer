# Instalação e distribuição

[Início](../README.md) · [Operação](uso.md) · [Diagnóstico](diagnostico.md)

## Ambiente

Use Windows de 64 bits com sessão gráfica. O programa integra a bandeja, o Registro e os contadores de desempenho do Windows. Os comandos usam PowerShell na raiz do projeto. A referência de desenvolvimento é CPython 3.14.5 com Tcl/Tk. Para abrir pelo código, siga o [início rápido](../README.md#início-rápido).

Se `py` estiver indisponível e `python --version` indicar 3.14, use `python -m venv .venv`. As chamadas diretas ao interpretador do ambiente dispensam a ativação e alterações na política de execução. Para verificar a instalação, execute os comandos abaixo.

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -c "import tkinter, customtkinter, psutil, pystray, win32api, PIL"
```

Se faltar `_tkinter`, inclua Tcl/Tk na instalação do Python e recrie o ambiente. Para erros de importação, verifique se instalou as dependências no mesmo interpretador que executa `main.py`.

## Gerar a pasta do aplicativo

Com o ambiente criado, instale também as ferramentas de empacotamento. O arquivo [de desenvolvimento](../requirements-dev.txt) inclui as dependências de execução.

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements-dev.txt
if ($LASTEXITCODE) { throw 'Falha ao instalar as dependências' }
& $py -B -m unittest discover -s tests
if ($LASTEXITCODE) { throw 'Falha na suíte' }
if (Test-Path .\dist\ThreadOptimizer_V17_2) { throw 'Use uma nova pasta de saída para preservar os logs' }
& $py -B -m PyInstaller --distpath dist --workpath build\V17_2 ThreadOptimizer_V17_2.spec
```

O resultado fica em `dist\ThreadOptimizer_V17_2\`. Copie **a pasta inteira**, com `ThreadOptimizer_V17_2.exe` e `_internal`. Para distribuir, use uma compilação nova, antes da primeira execução, sem logs ou preferências. Execute o aplicativo na pasta definitiva antes de marcar o início com o Windows.

## Atualizar ou voltar

1. Em **Prévia & Rollback**, confira se há ajustes pendentes. Se quiser desfazer a compressão ativada pelo aplicativo, use o mesmo botão antes de remover as preferências.
2. Desmarque a inicialização automática da versão em uso e escolha **Sair** na bandeja. Preserve a pasta anterior e seus logs.
3. Inicie a nova cópia em outra pasta. Confirme a versão no painel, confira os ajustes salvos e inicie a observação.
4. Se necessário, marque novamente o início no login e siga a [verificação do cadastro](uso.md#início-com-o-windows).
5. Para voltar, repita o procedimento trocando a pasta nova pela anterior. As versões podem compartilhar preferências por usuário. Antes de atualizar, guarde uma cópia privada do [arquivo de configuração](uso.md#preferências).

## Remover

Desfaça os ajustes desejados e o registro de login enquanto o aplicativo ainda estiver disponível. Pare a observação, confira as pendências e saia pela bandeja. Remova apenas a cópia que instalou. Revise separadamente os logs e `%LOCALAPPDATA%\ThreadOptimizer` se desejar apagar os dados. Excluir arquivos não reverte uma configuração global do Windows.
