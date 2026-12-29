# Operação e preferências

[Início](../README.md) · [Instalação](instalacao.md) · [Diagnóstico](diagnostico.md)

## Primeira sessão

1. Abra o painel e confira os ajustes de foco. Para obter uma referência, deixe ambos desmarcados e mantenha a carga de trabalho habitual.
2. Selecione **Iniciar observação**. A janela mostra o aplicativo em foco e as medições. A lista **Aplicativos de interesse** classifica perfis e protege os nomes indicados contra a redução da memória residente. Incluir um nome não autoriza ajustes. O programa filtra processos protegidos.
3. Feche a janela para continuar na bandeja. Se preferir encerrar o monitor pelo X, marque **Sair ao fechar a janela em vez de manter na bandeja**. Abrir outra cópia normalmente sinaliza a instância existente. Para trocar de versão, escolha **Sair** na bandeja.
4. Use **Marcar lentidão agora** quando sentir a perda de resposta. O clique registra o horário sem iniciar outra varredura. Aguarde mais um minuto com a observação ativa.
5. **Diagnóstico RAM** solicita uma análise manual. A opção de registrar os cinco maiores consumidores controla o diagnóstico automático sob pressão. A cobertura pode ser parcial.
6. **Parar observação** pausa o controlador e inicia a restauração dos ajustes. Confira **Prévia & Rollback** antes de sair.

## Observação protegida

Se o Windows registrou uma tela azul `0x133` nas últimas 24 horas ou o histórico não puder ser consultado, os ajustes de foco, a limpeza externa e o controle de compressão ficam indisponíveis. O painel mantém as escolhas salvas e permite observar o computador. A proteção permanece até o encerramento ou uma confirmação em **Revisar proteção…**. Essa confirmação retoma as escolhas de processos e foco só para a sessão atual. Deixe a proteção ativa enquanto investiga a causa.

## Início com o Windows

Marque **Iniciar observação com o Windows (usuário atual)** na pasta definitiva. A aplicação escreve e relê o valor `ThreadOptimizer` em `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. O comando inclui `--startup` para iniciar na bandeja já observando. Pelo código-fonte, o registro depende também do ambiente Python e de `main.py`.

Para conferir a distribuição sem modificar o Registro, execute na raiz do projeto, ajustando o caminho ao local usado.

```powershell
.\.venv\Scripts\python.exe tools\verify_startup.py --check .\dist\ThreadOptimizer_V17_4\ThreadOptimizer_V17_4.exe
```

| Resultado | Ação |
| --- | --- |
| `enabled=true` | O comando coincide. No próximo login, confira a bandeja e procure `application_launch` com `startup_mode=True`. |
| `registered=true` e `enabled=false` | Compare o caminho indicado com a versão desejada. Corrija o cadastro pelo painel da cópia correta. |
| `registered=false` | Confira `error` antes de tentar o cadastro novamente. |

O teste retorna código 1 se o comando não coincidir. Ele não comprova execução no próximo login. Se o cadastro conferir e o aplicativo não abrir, verifique a permissão de inicialização da conta no Windows e se a pasta continua completa. Desmarque a caixa para retirar o cadastro.

## Ajustes de foco

Teste uma opção por vez e compare sessões com a mesma carga. Conceder prioridade a um processo pode reduzir a capacidade de resposta de outros.

- **Prioridade** permite solicitar prioridade acima do normal para o processo elegível em primeiro plano.
- **Afinidade, EcoQoS e prioridade de memória** permite ampliar a afinidade de CPU, desativar EcoQoS e normalizar a prioridade de memória quando aplicável.
- O controlador guarda os valores originais e tenta restaurá-los na troca de foco, ao desativar, sob pressão e ao encerrar. Em caso de pendência, mantenha os ajustes desligados, consulte o painel e procure `focus_restore_pending` nos logs. Encerramento forçado pode interromper a restauração.

## Compressão e limpeza

**Limpar caches do monitor sob pressão** descarta dados reconstruíveis do monitor. Essa opção preserva os processos externos e a lista de espera do Windows.

**Compressão de memória do Windows…** abre um fluxo separado. A consulta solicita elevação. Se a consulta falhar, o estado fica desconhecido. Leia a prévia e confirme apenas se quiser alterar a configuração do computador inteiro. O aplicativo não reinicia o sistema. A compressão pode consumir CPU e não aumenta o limite de memória comprometida.

Se o aplicativo registrou uma ativação própria, o mesmo botão oferece restaurar o estado anterior. Confira se a configuração continua adequada antes de desfazê-la. Preserve as preferências até terminar. O programa não oferece desativar uma compressão preexistente sem registro de ativação própria.

## Alívio de memória

Inicie a observação e aguarde as medições de disco. O painel exibe a RAM atual, mínima, média das amostras e máxima desde o início da observação, além da memória comprometida e do uso percentual do arquivo de paginação. Pausar e retomar inicia outra série. O traço indica medição indisponível.

As três ações manuais ficam no painel e na bandeja. Cada prévia vale por 30 segundos. A escolha padrão é cancelar. Uma limpeza concluída não pode ser desfeita. O Windows volta a carregar páginas conforme a demanda, o que pode introduzir pausas. Não use essas ações para tratar falta de memória comprometida.

- **Aliviar app minimizado…** oferece o maior conjunto residente elegível. Confira o nome, o PID e a quantidade de memória. O aplicativo continua aberto. A operação pode ser recusada se ele voltar ao primeiro plano ou retomar atividade.
- **Limpar processos em segundo plano…** lista até oito candidatos com pelo menos 128 MiB residentes, na conta e na sessão atuais. O monitor ignora aplicativos de interesse, janelas visíveis não minimizadas, o aplicativo em foco e executáveis com o mesmo nome dos visíveis. A confirmação vale exclusivamente para a lista exibida. Atividade de CPU, perda de permissão ou troca de foco podem reduzir o total concluído.
- **Cache de arquivos…** solicita uma limpeza pontual do cache de arquivos do computador inteiro. Exige confirmação e autorização do Windows. Não apaga arquivos, não configura limites permanentes e não força a limpeza da lista de espera. Evite usar durante trabalho intenso ou para aumentar artificialmente a RAM livre.
- **Aliviar um app minimizado sob pressão de RAM** é uma opção separada e desligada por padrão. Exige confirmação para habilitar e vale nos próximos inícios. A partir de três leituras seguidas de pelo menos 80%, o monitor pode aliviar um app minimizado pouco ativo por episódio. Abaixo de 80% encerra o episódio. Desmarque para impedir novas ações.

### Agenda Memory Cleaner

As quatro caixas começam desligadas. As opções antigas não autorizam o novo modo. A agenda suspende a automação de um único aplicativo até que todas as caixas sejam desmarcadas.

| Alvo | RAM > 80% | A cada 5 min |
| --- | --- | --- |
| Processos | Avalia um lote quando a RAM supera 80% | Avalia um lote mesmo com bastante RAM disponível |
| Cache do Windows | Solicita o descarte se a RAM continuar acima de 80% | Solicita o descarte mesmo com bastante RAM disponível |

O ciclo usa as amostras de 15 s. Os gatilhos simultâneos do mesmo alvo resultam em uma tentativa. Há pelo menos cinco minutos entre tentativas agendadas de cada tipo. Aplicar uma ação manual também impõe uma pausa. Ao retomar a observação ou mudar a agenda, o prazo periódico recomeça. Uma pausa longa não acumula execuções.

As opções de processos são salvas. A agenda do cache vale apenas até sair e exige que o token do Windows já possua a permissão `SeIncreaseQuotaPrivilege`. As caixas ficam bloqueadas sem essa permissão. A agenda nunca abre solicitações de administrador. Para uso normal, mantenha a conta sem elevação e prefira a solicitação pontual se houver motivo para limpar o cache. A ação é global, pode aumentar as leituras do disco e não tem reversão imediata.

O monitor bloqueia essas operações quando detecta `MemClean.exe`, disco lento, interrupções elevadas, paginação intensa ou medições insuficientes. Para experimentar o novo recurso, saia do Memory Cleaner pela bandeja e mantenha só um controlador. Nada é desinstalado ou encerrado automaticamente.

Consulte os [resultados no relatório](diagnostico.md#avaliar-uma-limpeza) e compare a resposta dos aplicativos antes e depois.

## Preferências

O painel grava `%LOCALAPPDATA%\ThreadOptimizer\config.json` por substituição atômica. Na ausência desse arquivo pode importar uma configuração antiga ao lado do executável ou do código. Prefira editar pelo painel.

| Campo | Padrão sem configuração | Função |
| --- | --- | --- |
| `vip_apps` | `[]` | Classificação e exclusão do alívio de memória residente |
| `priority_opt_in` | `false` | Ajuste de prioridade |
| `hardware_boost_opt_in` | `false` | Afinidade, EcoQoS e prioridade de memória |
| `trim_minimized_opt_in` | `false` | Alívio opcional de um aplicativo minimizado por episódio |
| `batch_high_opt_in` | `false` | Lote quando o uso de RAM supera 80% |
| `batch_timer_opt_in` | `false` | Lote em intervalos de cinco minutos |
| `quit_on_close` | `false` | Encerra a observação e sai pelo X em vez de ocultar o painel |
| `auto_cleanup` | `true` | Limpeza interna na entrada em pressão |
| `detailed_diagnostic_opt_in` | `true` | Diagnósticos automáticos de consumidores |
| `compression_enabled_by_app` | Ausente | Histórico necessário para oferecer reversão |
| `last_disk_trim` | Texto vazio | Campo de compatibilidade com versões anteriores |

O início no login é consultado no Registro. O estado atual da compressão é consultado no Windows.
