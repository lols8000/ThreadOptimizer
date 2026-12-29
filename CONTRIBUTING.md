# Desenvolvimento e validação

Comece pelo [ambiente Windows](docs/instalacao.md) e pela [arquitetura](docs/arquitetura.md). Execute na raiz com o ambiente virtual criado.

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements-dev.txt
& $py -m pip check
& $py -B -m unittest discover -s tests -v
```

Para repetir apenas os cenários de sessão longa, use `& $py -B -m unittest discover -s tests -p 'test_long_sessions.py' -v`. Os testes de compressão simulam as mudanças no PowerShell. Investigue separadamente falhas de inicialização desse processo e falhas nas asserções da política.

Os testes de [limpeza de memória](tests/test_memory_cleaner.py) simulam a redução de memória residente, o auxiliar de cache, o cancelamento e os bloqueios. Não esvazie o cache real para executar a suíte.

## Teste curto do pacote

Gere a distribuição conforme o [guia de compilação](docs/instalacao.md#gerar-a-pasta-do-aplicativo). Use uma cópia de teste em pasta nova. O modo de verificação usa uma trava própria e mantém ajustes de foco desligados. Ele ainda produz logs locais.

```powershell
$exe = (Resolve-Path .\dist\ThreadOptimizer_V17_4\ThreadOptimizer_V17_4.exe).Path
$p = Start-Process -FilePath $exe -WindowStyle Hidden -ArgumentList '--startup','--exit-after','34' -PassThru
if (-not $p.WaitForExit(60000)) { throw 'O aplicativo não encerrou no prazo' }
if ($p.ExitCode -ne 0) { throw "Falha no pacote ($($p.ExitCode))" }
Get-Content .\dist\ThreadOptimizer_V17_4\logs\thread_optimizer.log -Tail 30
```

Confira `application_launch`, `monitor_stopped` sem restauração pendente e `application_exit` na execução atual. Verifique a detecção de falhas recentes e duas amostras após o aquecimento. Mantenha o descarte de cache e a ação sobre programas de terceiros simulados na suíte. Para avaliar impacto durante o uso, faça a [comparação de sessões](docs/diagnostico.md).

## Critérios para alterações

- Separe a decisão de política das chamadas ao Windows. Cubra limites exatos, leituras ausentes, recuperação, suspensão e retomada.
- Para alterações de processo, teste reutilização de PID, acesso negado e restauração parcial. Preserve consentimento, prévia, reversão e log das alterações de sistema.
- Evite operações demoradas na interface. Meça o custo de CPU, memória privada, duração das amostras e identificadores em sessões comparáveis.
- Ao mudar o formato dos eventos, revise `SCHEMA_VERSION`, o analisador e a leitura das versões anteriores. Use dados sintéticos nos testes.
- No cadastro de login, `tools\verify_startup.py --check CAMINHO` apenas consulta o Registro. `--roundtrip` escreve numa chave temporária de teste e `--enable CAMINHO` altera o login real. Não execute as opções de escrita em validações de rotina.
- Atualize a documentação e o [histórico](CHANGELOG.md). Ao mudar a versão, alinhe [version.py](core/version.py), o arquivo `.spec`, as exceções do `.gitignore` e os exemplos de caminhos.

Antes de enviar, confira `git diff --cached --check` e `git diff --cached --stat`. Exclua [dados da máquina](SECURITY.md). Descreva as mudanças, como reproduzir o problema, o resultado dos testes e o que ainda exige validação real.
