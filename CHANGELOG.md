# Histórico de alterações

Resumo da série 17. A primeira publicação deste repositório contém o código da 17.2. As entradas anteriores descrevem a evolução funcional.

## 17.4

- RAM usada e total, cache do sistema e opção de encerrar pelo X sem manter o monitor na bandeja.
- Prévia de até oito processos em segundo plano e comandos na bandeja. O modo individual continua disponível.
- Quatro gatilhos opcionais para processos e cache de arquivos. O cache agendado exige permissão existente e confirmação por sessão.
- Observação protegida após registro recente de tela azul `0x133`. Medição de DPC, interrupções e memória do núcleo no esquema 6.
- Pausa progressiva em buscas sem candidatos e comparação da RAM disponível cerca de um minuto após as ações. O relatório continua lendo logs anteriores.

## 17.3

- Indicadores de RAM mínima, média e máxima, arquivo de paginação e memória comprometida.
- Prévia de alívio individual, automação opcional para aplicativos minimizados e operação manual de cache de arquivos.
- Bloqueio por disco, paginação, medições insuficientes ou Memory Cleaner ativo. Os comandos também aparecem na bandeja.
- Esquema 5 com variação observada de memória e relatório do minuto seguinte.

## 17.2

- Proteção por latência de disco independente da pressão de memória.
- Marcação de lentidão na bandeja e no painel, com análise do intervalo próximo.
- Comparação dos primeiros e últimos 30 minutos em sessões de uma hora ou mais.
- Menos trabalho visual na bandeja e contadores de disco e recursos abertos no esquema 4.
- Distribuição em pasta com `_internal`. Ao trocar de instalação, [revise o caminho no login](docs/uso.md#início-com-o-windows).

## 17.1

- Proteção que considera RAM, memória comprometida e margem até o limite.
- Diagnósticos com limites de custo e limpeza dos caches do monitor sob pressão.
- Controle opcional da compressão de memória do Windows com confirmação e reversão.

## 17.0

- Base de monitoramento e registros locais usada para a evolução das políticas de memória e diagnóstico.
