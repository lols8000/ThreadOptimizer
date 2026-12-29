# Diagnóstico de lentidão

[Início](../README.md) · [Operação](uso.md) · [Limites da proteção](arquitetura.md)

## Coletar uma sessão útil

Use a mesma carga de trabalho em duas sessões. Na primeira, mantenha os ajustes de foco desligados. Na segunda, varie apenas uma opção. Registre a versão, a duração e a atividade em curso. Marque cada episódio pelo painel ou pela bandeja e aguarde pelo menos um minuto antes de parar a observação. Se o sistema ficar completamente travado, o horário do clique pode representar a recuperação.

Use **Abrir logs** para achar o arquivo ativo `thread_optimizer.log` e suas cópias numeradas. A ordem de procura depende do modo de execução.

| Instalação | Pasta habitual |
| --- | --- |
| Pacote 17.4 no local de compilação | `dist\ThreadOptimizer_V17_4\logs` |
| Pacote 17.3 anterior | `dist\ThreadOptimizer_V17_3\logs` |
| Pacote 17.2 anterior | `dist\ThreadOptimizer_V17_2\logs` |
| Pacote 17.1 ao lado do executável antigo | `dist\logs` |
| Código-fonte | `logs` na raiz |
| Sem permissão no local principal | `%LOCALAPPDATA%\ThreadOptimizer\logs` |

A rotação mantém o arquivo atual e até sete cópias de aproximadamente 1 MiB cada. Guarde uma cópia privada da pasta antes de perder o período desejado. A fila pode descartar mensagens sob sobrecarga.

## Analisar pelo PowerShell

Com o ambiente do [início rápido](../README.md#início-rápido), informe a pasta, incluindo as rotações. Para execução pelos fontes, troque o valor de `$logs` por `'.\logs'`.

```powershell
$py = '.\.venv\Scripts\python.exe'
$logs = '.\dist\ThreadOptimizer_V17_4\logs'
& $py -B tools\analyze_memory.py $logs | Set-Content -Encoding utf8 .\relatorio.json
$r = Get-Content -Raw .\relatorio.json | ConvertFrom-Json
$r | Select-Object first,last,files,samples,invalid_lines
$r.slowdown_markers | ConvertTo-Json -Depth 8
$r.session_trends | ConvertTo-Json -Depth 8
```

Os filtros são inclusivos e seguem a hora escrita no arquivo. Substitua o intervalo ilustrativo pelas datas da sua sessão.

```powershell
& $py -B tools\analyze_memory.py $logs --since '2026-01-15 09:00:00,000' --until '2026-01-15 11:00:00,000'
```

## Ler o resultado

1. Confira `first`, `last`, `samples` e `invalid_lines`. Verifique lacunas em `steady.actual_interval_seconds`. O monitor busca amostrar a cada 15 s. Picos breves e pausas do sistema podem escapar.
2. Consulte `slowdown_markers`. As últimas 20 marcações correlacionam amostras da mesma sessão entre −120 e +60 segundos. Confira `observing` e `samples` antes de interpretar zeros.
3. Em `session_trends`, compare as medianas dos 30 minutos iniciais e finais de sessões com pelo menos uma hora. Procure crescimento repetido de memória privada, identificadores abertos e uso de CPU do monitor.
4. Em `disk`, compare `ge_50ms`, `ge_250ms`, `observed_disk_pressure` e `worst`. São contagens de amostras ou detalhes do maior pico. Um pico isolado não indica defeito físico.
5. Confira `commit_ge_90_ram_lt_85`. Mesmo com RAM abaixo de 85%, o sistema pode estar próximo do limite de memória comprometida. Verifique `commit_available_mib` e os consumidores nas varreduras completas.
6. Leia `truncated` e `access_denied_per_scan` antes de comparar `leaders_completed_scans`. A lista é parcial e selecionada por consumo. O primeiro colocado pode apenas refletir a carga esperada.
7. Campos `observed_` descrevem registros reais. `policy_replay` simula a política atual nas amostras disponíveis. Uma simulação não comprova melhora ou ações realizadas.

## Eventos e medidas

| Registro | O que verificar |
| --- | --- |
| `application_launch` e `application_exit` | Versão, modo de entrada e limites da sessão por `session_id` |
| `runtime_sample` | CPU, RAM, memória comprometida, paginação e custo de coleta |
| `memory_pressure_transition` e `disk_pressure_transition` | Quando e por que o controlador restringiu trabalho opcional |
| `memory_cleanup` | Entradas descartadas dos caches internos |
| `memory_pressure_diagnostic` | Consumo por processo, limites e falhas da varredura |
| `monitor_stopped` | `pending_restore` indica ajustes ainda acompanhados no encerramento |

`disk_peak_ms` é a maior média de leitura ou escrita observada desde a amostra anterior. `system_read_latency_ms` e `system_write_latency_ms` refletem a última leitura do volume do Windows. Verifique `paging_age_seconds` e `disk_queue_avg`. `null` significa indisponível. `process_private_mib`, `process_rss_mib`, `process_handles` e `process_threads` descrevem o próprio monitor.

## Tela azul e interrupções

`watchdog_history` informa se o Windows registrou o [código de parada 0x133](https://learn.microsoft.com/en-us/windows-hardware/drivers/debugger/bug-check-0x133-dpc-watchdog-violation) nas últimas 24 horas. O valor `None` indica que a consulta falhou. Preserve os arquivos originais em `%SystemRoot%\Minidump` para análise privada e confira os eventos de sistema próximos da falha.

`dpc_percent` e `interrupt_percent` indicam o tempo agregado de CPU em chamadas de procedimento adiadas e interrupções. Os campos `dpc_peak_percent` e `interrupt_peak_percent` mostram o maior valor medido desde a última amostra. A consulta ocorre a cada cinco segundos e pode perder picos breves. `interrupt_guard` indica a restrição temporária. A série começa na 17.4, sem atribuição a um driver. O analisador também resume `kernel_paged_mib` e `kernel_nonpaged_mib` quando disponíveis.

## Avaliar uma limpeza

O evento `memory_relief` identifica a ação (`trim`, `batch` ou `file_cache`), a origem (`automatic`) e o resultado. O relatório mostra as contagens por resultado e os últimos 20 eventos. Nas versões anteriores esse bloco pode vir vazio.

```powershell
$r.memory_relief | ConvertTo-Json -Depth 8
```

- `applied` confirma a chamada aceita pelo Windows. `rss_decrease_mib` mede a redução da memória residente do processo quando disponível. `available_delta_mib` é a variação da RAM disponível no computador inteiro e pode ser negativa. As duas grandezas não devem ser somadas.
- Em lotes, confira `selected`, `trimmed`, `denied`, `unavailable` e `interrupted`. Um lote pode ter êxito parcial. `elapsed_ms` inclui a espera por inatividade e `trigger` distingue pressão (`high`) de relógio (`timer`).
- `memory_relief.available_change_1min_mib` compara a última leitura até 20 s antes com a última leitura entre 45 e 65 s depois da ação na mesma sessão. Inclui todas as ações aplicadas com dados suficientes. `lower_available_after_1min` conta variações negativas. Duas ações próximas podem compartilhar a mesma janela. Compare também disco e paginação.
- `following_minute` resume as amostras da mesma sessão no minuto seguinte. Observe `disk_peak_ms`, `page_reads_per_sec` e `ram_available_mib`. Se houver poucas amostras, repita a análise após mais tempo de observação. Uma variação simultânea não estabelece causalidade.
- `memclean` indica o outro utilitário em execução. `disk`, `paging`, `interrupts` e `no_counters` impedem uma ação em condições incertas. `no_target` indica ausência de candidato elegível. `changed` e `expired` invalidam a prévia.
- `permission` e `cancelled` indicam falta de permissão e cancelamento. `unknown` indica que o pedido já foi enviado e o resultado não foi confirmado. Aguarde antes de tentar outra vez.

Os campos `ram_min_percent`, `ram_mean_percent`, `ram_max_percent` e `ram_samples` acumulam as leituras da observação atual. A simulação `policy_replay` trata a proteção de memória e a limpeza interna. Ela não simula o estado das janelas nem ações externas.

## Se a lentidão persistir

- **Sem amostras** — confirme se a observação está ativa e se o relatório aponta para a pasta da versão em uso.
- **Pressão crítica** — salve o trabalho. Compare os maiores consumidores no Gerenciador de Tarefas e reduza a carga que puder interromper com segurança.
- **Disco lento com memória estável** — confira no Monitor de Recursos quais processos estavam lendo ou gravando. Compare com outra sessão antes de alterar o sistema.
- **Falha de restauração** — desative os ajustes, consulte **Prévia & Rollback** e registre o evento correspondente.
- **Reinício ou congelamento sem dados suficientes** — compare o horário com o Histórico de Confiabilidade e o Visualizador de Eventos do Windows. A ausência de registros durante a falha não exclui outras causas.

Compartilhe apenas [dados revisados e anonimizados](../SECURITY.md).
