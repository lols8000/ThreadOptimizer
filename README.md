# ThreadOptimizer

**Windows · versão 17.3 · Python 3.14**

O ThreadOptimizer acompanha memória, paginação, CPU e latência de disco para investigar lentidão durante sessões longas. Quando detecta pressão, reduz o próprio trabalho e suspende os ajustes opcionais do aplicativo em foco.

Para descobrir o que acontece durante um travamento, inicie a observação, deixe o programa na bandeja e clique em **Marcar lentidão agora** quando o computador responder. O [analisador local](docs/diagnostico.md) cruza o horário com os dois minutos anteriores e o minuto seguinte.

## Início rápido

Este repositório distribui o código-fonte. Use o PowerShell no Windows com Git e Python 3.14 de 64 bits instalados, incluindo Tcl/Tk e o inicializador `py`.

```powershell
git clone https://github.com/lols8000/ThreadOptimizer.git
Set-Location ThreadOptimizer
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

1. Confira as preferências anteriores, se houver. Para a primeira medição, deixe os dois ajustes de foco desmarcados.
2. Clique em **Iniciar observação**. Fechar a janela mantém o programa na bandeja. Use **Sair** para encerrar.
3. Use **Abrir logs** para localizar os dados. Para comparar o início e o fim de uma sessão, colete pelo menos uma hora.

## O que pode mudar no computador

| Recurso | Primeira execução sem preferências |
| --- | --- |
| Observação e diagnóstico | Abertura manual aguarda o início. Sob pressão, o diagnóstico automático registra até cinco consumidores. |
| Limpeza de caches internos | Ligada, limitada aos dados reconstruíveis do monitor. |
| Alívio de memória residente | [Manual com prévia ou automático opcional](docs/uso.md#alívio-de-memória). Automação desligada por padrão. |
| Cache de arquivos do Windows | Somente manual com prévia e autorização de administrador. |
| Prioridade, afinidade, EcoQoS e prioridade de memória | Desligados. Quando habilitados, o controlador tenta restaurar os valores ao trocar de foco, pausar ou sair. |
| Inicialização com o Windows | Exige cadastro pelo usuário e vale para a conta atual. |
| Compressão de memória do Windows | Alteração global, com autorização de administrador e confirmação separada. |

Com `MemClean.exe` ativo, a versão 17.3 suspende as duas operações externas de limpeza para evitar sobreposição. A observação continua. O aplicativo não encerra programas para liberar RAM, não ajusta a GPU e não faz overclock. Os registros ajudam a investigar causas possíveis. Uma amostra isolada não explica um congelamento.

## Documentação

| Para quem quer | Guia |
| --- | --- |
| Instalar, gerar o executável, atualizar ou remover | [Instalação e distribuição](docs/instalacao.md) |
| Configurar a bandeja, o login e os ajustes reversíveis | [Operação e preferências](docs/uso.md) |
| Ler os logs, interpretar sessões e resolver problemas | [Diagnóstico de lentidão](docs/diagnostico.md) |
| Entender os módulos, limites e decisões | [Arquitetura](docs/arquitetura.md) |
| Reproduzir testes e revisar alterações | [Guia de contribuição](CONTRIBUTING.md) |
| Compartilhar evidências com segurança | [Segurança e privacidade](SECURITY.md) |
| Conferir mudanças da série 17 | [Histórico](CHANGELOG.md) |
