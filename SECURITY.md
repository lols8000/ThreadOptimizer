# Segurança e privacidade

## Dados locais

O ThreadOptimizer grava telemetria local em texto. Logs e relatórios podem revelar horários, nomes de executáveis, caminhos de usuário, identificadores de processos, consumo de recursos e falhas. As preferências podem conter a lista de aplicativos de interesse. O diagnóstico usa identificadores abreviados, o que não garante anonimato.

- Para reduzir detalhes coletados, desmarque **Registrar os 5 maiores consumidores sob pressão**. Isso preserva as métricas gerais e o diagnóstico manual.
- Guarde os logs em uma pasta com acesso restrito. Consulte [locais e retenção](docs/diagnostico.md). Cópias manuais e relatórios exportados ficam fora da rotação.
- Para relatar uma falha comum, prefira versão, intervalo relativo, passos, métricas agregadas e mensagens sanitizadas. Substitua nomes por exemplos fictícios. Não envie logs brutos, arquivos de configuração, despejos de memória ou capturas com dados pessoais.
- Antes de compartilhar uma compilação, confira se a pasta é nova e está sem dados de execução. As exclusões do Git não removem informações de arquivos compactados.

## Permissões e reversão

Use uma conta comum para observar. O início no login afeta o usuário atual. A consulta e as operações de compressão usam elevação e podem envolver uma configuração global. Confira a origem do executável antes de confirmar qualquer solicitação. Siga o [guia de reversão](docs/uso.md#compressão-e-limpeza) antes de remover preferências.

O [alívio de memória](docs/uso.md#alívio-de-memória) exige consentimento separado. A limpeza do cache de arquivos é global. O pedido manual usa uma autorização pontual do Windows PowerShell. A agenda exige consentimento a cada sessão e um token que já possua o privilégio de quota. Nunca habilite elevação automática no login para contornar essa exigência. O alívio de um aplicativo não exige elevação. As duas operações são transitórias e não têm desfazer imediato. Revogue a opção automática no painel para impedir novas ações. O evento `memory_relief` omite nome, caminho e PID do alvo.

Na abertura, o aplicativo consulta somente a presença de um evento 41 com código `0x133` nas últimas 24 h. Os despejos de memória ficam fora do aplicativo. A detecção suspende limpezas e ajustes de foco até a revisão.

## Relatar uma vulnerabilidade

Se a opção de relato privado estiver habilitada na aba **Security** do repositório, use esse canal. Caso contrário, solicite ao responsável um canal privado sem expor detalhes de exploração em uma issue pública. Inclua a versão afetada, as condições necessárias, o impacto e uma reprodução mínima com dados fictícios.
