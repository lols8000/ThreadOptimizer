# Arquitetura da versão 17.4

[Início](../README.md) · [Operação](uso.md) · [Diagnóstico](diagnostico.md)

## Fluxo de execução

```mermaid
flowchart TD
    A[main.py] --> B[Instância única e logs]
    B --> C[Painel e bandeja]
    C --> D[Controlador de foco]
    D --> E[Coletor de memória e disco]
    E --> F[Políticas de pressão]
    F -->|Restringir ou liberar| D
    D -->|Ajustes permitidos ou restauração| G[Processo elegível]
    E --> H[Fila local de logs]
    D --> H
    H --> I[Arquivos rotativos]
    I --> J[Analisador offline]
```

| Responsabilidade | Implementação |
| --- | --- |
| Entrada, instância primária e fim da sessão | [main.py](../main.py), [single_instance.py](../core/single_instance.py), [session_end.py](../core/session_end.py) |
| Painel, bandeja, preferências, confirmações | [gui.py](../gui.py) |
| Coordenação de foco e restauração | [monitor.py](../core/monitor.py), [optimizer.py](../core/optimizer.py), [process_graph.py](../core/process_graph.py) |
| Amostragem, contadores e diagnóstico | [auto_purge.py](../core/auto_purge.py), [windows_memory.py](../core/windows_memory.py) |
| Decisões de proteção | [memory_policy.py](../core/memory_policy.py), [disk_policy.py](../core/disk_policy.py) |
| Ações explícitas no Windows | [startup.py](../core/startup.py), [compression.py](../core/compression.py) |
| Formato, versão e leitura de registros | [observability.py](../core/observability.py), [version.py](../core/version.py), [analyze_memory.py](../tools/analyze_memory.py) |

A janela oculta reduz consultas visuais e evita percorrer a família do processo para exibição. O controlador continua acompanhando o foco. As políticas de memória e disco são independentes. Qualquer uma delas pode suspender novos ajustes, interromper consultas opcionais e solicitar restauração.

## Proteção de memória

O coletor busca amostrar a cada 15 s. Os critérios de cada coluna são alternativos. A margem corresponde à diferença entre o limite de memória comprometida e o total já comprometido.

| Indicador | Pressão por três leituras seguidas | Crítico em uma leitura |
| --- | ---: | ---: |
| RAM em uso | ≥ 85% | ≥ 95% |
| RAM disponível | ≤ 768 MiB | ≤ 384 MiB |
| Memória comprometida | ≥ 90% | ≥ 97% |
| Margem até o limite | ≤ 1.024 MiB | ≤ 512 MiB |

Uma lacuna superior a 40 s reinicia a sequência. Para sair, a RAM precisa ficar abaixo de 80%, o comprometimento abaixo de 85% quando disponível e as margens disponíveis acima dos limites de pressão. Essa diferença entre os critérios de entrada e saída reduz oscilações.

A limpeza opcional dos caches internos só é solicitada na entrada em pressão, com pelo menos 120 s entre solicitações. Os diagnósticos automáticos em pressão persistente usam intervalos de 60, 120, 240 e até 300 s. Cada varredura tem limite de 512 processos e orçamento de 350 ms verificado entre processos. Chamadas individuais podem demorar mais. A cobertura parcial é registrada.

## Proteção de disco

O coletor assíncrono consulta os contadores a cada 5 s e considera o maior valor válido entre as médias de leitura e escrita. Um valor ≥ 250 ms ou dois seguidos ≥ 50 ms ativam a proteção. Duas leituras seguidas abaixo de 25 ms encerram a restrição. A validade dos dados é de 20 s. Valores ausentes não são tratados como latência zero.

Durante a restrição de disco, a varredura automática é suspensa e o diagnóstico manual continua disponível. O resumo de 15 s pode conter um pico sem que a proteção tenha sido ativada.

## Proteção após falhas

[recovery.py](../core/recovery.py) consulta o canal System uma vez ao abrir. Filtra Kernel-Power 41 e código decimal 307 nas últimas 24 h. Erro na consulta mantém o modo protegido. O aplicativo não lê minidumps. O usuário pode retomar as preferências na sessão.

Os contadores de DPC e interrupções compartilham a consulta PDH de disco. Uma leitura agregada de pelo menos 5% em qualquer um deles estende por 30 s a suspensão dos ajustes de foco, das varreduras automáticas e da limpeza externa. Esse limite é uma decisão de prudência do aplicativo. Ele não representa o limite do watchdog do Windows. A proteção de disco e a de interrupções produzem eventos independentes.

## Limpeza externa opcional

A referência funcional é o [Memory Cleaner 3.00](https://www.koshyjohn.com/software/memclean/). A implementação do ThreadOptimizer usa as APIs documentadas do Windows e não depende do executável de terceiros.

- [memory_cleaner.py](../core/memory_cleaner.py) calcula estatísticas incrementais em espaço constante e usa o ciclo de 15 s já existente. A política de 80% para alívio opcional é independente da proteção geral de 85%. Acima de 40 s entre leituras, a sequência é reiniciada. A varredura é assíncrona e compartilha a trava do diagnóstico sem formar fila.
- [windows_cleanup.py](../core/windows_cleanup.py) avalia até 64 PIDs de janelas minimizadas com orçamento cooperativo de 200 ms. Exige o mesmo usuário, todas as janelas visíveis do processo minimizadas e pelo menos 128 MiB residentes. Exclui o primeiro plano, o monitor, processos críticos, executáveis do diretório do Windows e aplicativos de interesse. A automação compara dois registros separados por 10 a 40 s e admite até 100 ms de CPU no intervalo. A identidade é validada pelo PID e instante de criação no mesmo identificador usado por [EmptyWorkingSet](https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-emptyworkingset).
- No modo de lote, a prévia filtra até 512 imagens em até 200 ms de orçamento cooperativo. O lote seleciona até oito processos com pelo menos 128 MiB, aguarda 250 ms na thread de trabalho e admite até 10 ms de CPU desde a seleção. Revalida o processo antes de cada chamada e interrompe novas tentativas ao atingir um segundo. Cada chamada do Windows pode ultrapassar o orçamento. O modo individual usa espera progressiva de 30 a 240 s quando não encontra candidatos.
- A agenda usa tempo monotônico e um intervalo mínimo de 300 s por ação. Alterar as opções invalida a autorização em curso. O aquecimento e as amostras que demoraram pelo menos um segundo não disparam limpeza automática.
- Na ação manual, [file_cache.py](../core/file_cache.py) limita a elevação a um processo pontual. Após a confirmação, o auxiliar aguarda um sinal do monitor, que repete as verificações. Sem esse sinal, expira sem limpar. [SetSystemFileCacheSize](https://learn.microsoft.com/en-us/windows/win32/api/memoryapi/nf-memoryapi-setsystemfilecachesize) usa os dois valores de descarte e flags zero. Na agenda, o monitor só utiliza o privilégio de quota já presente, em um token temporário da thread. A rotina encerra a representação em um bloco de finalização. A autorização de cache não é gravada em disco.
- As duas operações exigem dados com até 10 s, latências de leitura e escrita abaixo de 25 ms, menos de 50 leituras de paginação por segundo, ausência de proteção de disco e nenhum pico de 50 ms ou mais nos últimos 15 s. Também são bloqueadas quando `MemClean.exe` aparece na verificação. Esses limites operacionais podem ser avaliados pelos logs.
- O [conjunto residente](https://learn.microsoft.com/en-us/windows/win32/memory/working-set) pode voltar a crescer assim que o programa voltar a usar as páginas. Não há restauração instantânea da residência anterior.

## Reversibilidade e limites

O controlador confere PID e instante de criação para reduzir o risco de atuar em outro processo após a reutilização do PID. Ele registra os valores que conseguiu alterar. Uma restauração pendente bloqueia novos ajustes. São permitidas três tentativas regulares e uma final ao encerrar o controlador. Falta de permissão e término abrupto podem impedir a confirmação.

O esquema de telemetria é o **6**. Uma fila de 256 registros separa o produtor da gravação. Com pelo menos 16 registros na fila, mensagens de 512 caracteres ou mais podem ser comprimidas em memória se houver economia. O arquivo continua em texto. Se a fila lotar, o produtor pode descartar eventos para evitar bloquear o painel. Essa compressão é independente do recurso de memória do Windows.
