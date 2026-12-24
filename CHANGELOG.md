# Histórico de alterações

Resumo da série 17. A primeira publicação deste repositório contém o código da 17.2. As entradas anteriores descrevem a evolução funcional.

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
