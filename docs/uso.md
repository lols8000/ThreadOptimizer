# Operação e preferências

[Início](../README.md) · [Instalação](instalacao.md) · [Diagnóstico](diagnostico.md)

## Primeira sessão

1. Abra o painel e confira os ajustes de foco. Para obter uma referência, deixe ambos desmarcados e mantenha a carga de trabalho habitual.
2. Selecione **Iniciar observação**. A janela mostra o aplicativo em foco e as medições. A lista **Aplicativos de interesse** classifica perfis. Incluir um nome não autoriza ajustes. O programa filtra processos protegidos.
3. Feche a janela para continuar na bandeja. Abrir outra cópia normalmente sinaliza a instância existente. Para trocar de versão, escolha **Sair** na bandeja.
4. Use **Marcar lentidão agora** quando sentir a perda de resposta. O clique registra o horário sem iniciar outra varredura. Aguarde mais um minuto com a observação ativa.
5. **Diagnóstico RAM** solicita uma análise manual. A opção de registrar os cinco maiores consumidores controla o diagnóstico automático sob pressão. A cobertura pode ser parcial.
6. **Parar observação** pausa o controlador e inicia a restauração dos ajustes. Confira **Prévia & Rollback** antes de sair.

## Início com o Windows

Marque **Iniciar observação com o Windows (usuário atual)** na pasta definitiva. A aplicação escreve e relê o valor `ThreadOptimizer` em `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. O comando inclui `--startup` para iniciar na bandeja já observando. Pelo código-fonte, o registro depende também do ambiente Python e de `main.py`.

Para conferir a distribuição sem modificar o Registro, execute na raiz do projeto, ajustando o caminho ao local usado.

```powershell
.\.venv\Scripts\python.exe tools\verify_startup.py --check .\dist\ThreadOptimizer_V17_2\ThreadOptimizer_V17_2.exe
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

**Limpar caches do monitor sob pressão** descarta dados reconstruíveis do monitor. A aplicação preserva os processos externos e a lista de espera do Windows.

**Compressão de memória do Windows…** abre um fluxo separado. A consulta solicita elevação. Se a consulta falhar, o estado fica desconhecido. Leia a prévia e confirme apenas se quiser alterar a configuração do computador inteiro. O aplicativo não reinicia o sistema. A compressão pode consumir CPU e não aumenta o limite de memória comprometida.

Se o aplicativo registrou uma ativação própria, o mesmo botão oferece restaurar o estado anterior. Confira se a configuração continua adequada antes de desfazê-la. Preserve as preferências até terminar. O programa não oferece desativar uma compressão preexistente sem registro de ativação própria.

## Preferências

O painel grava `%LOCALAPPDATA%\ThreadOptimizer\config.json` por substituição atômica. Na ausência desse arquivo pode importar uma configuração antiga ao lado do executável ou do código. Prefira editar pelo painel.

| Campo | Padrão sem configuração | Função |
| --- | --- | --- |
| `vip_apps` | `[]` | Nomes de aplicativos para classificação |
| `priority_opt_in` | `false` | Ajuste de prioridade |
| `hardware_boost_opt_in` | `false` | Afinidade, EcoQoS e prioridade de memória |
| `auto_cleanup` | `true` | Limpeza interna na entrada em pressão |
| `detailed_diagnostic_opt_in` | `true` | Diagnósticos automáticos de consumidores |
| `compression_enabled_by_app` | Ausente | Histórico necessário para oferecer reversão |
| `last_disk_trim` | Texto vazio | Campo de compatibilidade com versões anteriores |

O início no login é consultado no Registro. O estado atual da compressão é consultado no Windows.
