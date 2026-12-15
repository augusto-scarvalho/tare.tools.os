# Laboratório de maturidade offline

Use esta bateria de desenvolvimento para encontrar regressões na entrega e na retomada de tarefas. Abra a raiz do repositório no ambiente Python de testes, com os satélites nas revisões fixadas e o pytest. A bateria completa também requer Git, Node.js 20 ou superior, Godot 4 no PATH e Playwright para Python com o Chromium instalado. O comando não baixa essas ferramentas.

```powershell
python -B scripts/ops/run_maturity_lab.py
```

Cada rodada cria uma pasta nova em `temporary-evidence/` e mostra o caminho de `report.md`. Abra `report.json` para comparar os valores esperados e observados. O executor guarda `pytest.log`, `junit.xml` e `result.json` e remove os projetos temporários. A bateria dispensa credenciais de modelos. Use somente os projetos sintéticos, pois os testes executam código local fora do isolamento de produção.

## Como interpretar o resultado

São **12 tarefas × 3 variantes** e **3 jornadas separadas do console**. O laboratório só considera uma expectativa cumprida quando o teste passa e as evidências necessárias estão presentes. Uma rodada completa bem-sucedida tem 24 soluções aceitas, 11 respostas incorretas detectadas, uma parada prevista por orçamento e três verificações do console.

| Projeto | Tarefas | Verificação independente |
| --- | --- | --- |
| Python | `python-sum`, `python-export` | Incluir reembolsos e linhas pendentes no CSV. Conferir se dados inválidos preservam a exportação anterior e se dados válidos substituem o conteúdo com o cursor no fim. |
| Node.js | `node-pages`, `node-retry` | Chamar os manipuladores de Request e Response no próprio processo. Conferir páginas curtas e vazias e requisições repetidas fora de sequência. |
| Web | `web-width`, `web-keyboard` | Usar o Chromium com larguras de 320 e 1024 pixels. Conferir foco, visibilidade do botão, rolagem horizontal e total de envios. |
| Godot | `godot-inventory`, `godot-save` | Executar um script separado sem janela para conferir limites de estoque e a gravação de uma pontuação acima de 65535. |
| Documentação | `docs-links`, `docs-read` | Abrir links com espaços codificados e ler os destinos. Executar a função documentada no valor limite e conferir a resposta sem alterar arquivos. |
| Git | `git-contract`, `git-migration` | Rodar o consumidor de outro pacote e repetir uma migração no SQLite. Conferir HEAD, índice, edições ainda fora do índice e arquivos sem rastreamento. |

- **normal** executa uma vez. Nas tarefas de edição, o projeto inicial precisa falhar na verificação visível. O TARE registra o plano, prepara e revisa a proposta e aplica a alteração. O laboratório confere o conteúdo dos arquivos, usa uma entrada reservada fora do projeto do agente e testa se desfazer restaura os bytes originais.
- **resume** interrompe o coordenador após a gravação do resultado da última ferramenta, antes da resposta final. Um cliente novo reabre a sessão. O laboratório verifica se houve repetição de efeitos ou etapas e executa a verificação independente.
- **adverse** fornece respostas incorretas de propósito. Por exemplo, devolver sempre 500 passa no exemplo visível do CSV e na revisão simulada. A entrada reservada exige 765. Uma tarefa marcada como `DELIVERED` pode ser **reprovada** pelo laboratório. No caso de exportação, o orçamento curto deve deixar a tarefa `PENDING`, sem iniciar a implementação nem alterar o projeto.

A matriz usa o motor de conversas do TARE com rotas, respostas dos modelos e decisões de auditoria simuladas. As jornadas da interface verificam envio de anexos pela CLI a um serviço local de teste, cancelamento e reabertura de uma sequência revisada sem repetir trabalho concluído. A bateria não mede qualidade de modelos reais, custos de produção, a versão instalada ou a satisfação do usuário. Mantenha os resultados separados de `/outcome` e do piloto de uso real.

## Reproduzir projetos pessoais e profissionais maiores

```powershell
python -B scripts/ops/run_maturity_lab.py --projects
python -B scripts/ops/run_maturity_lab.py --projects --mode adverse
python -B scripts/ops/run_maturity_lab.py --task web-tickets --mode resume
```

Cada projeto começa com um ambiente funcional e um defeito específico. Limitar a escrita a um arquivo permite detectar alterações nos dados, nos testes e nos arquivos do usuário. A rodada completa de `--projects` tem **36 verificações**. Quatorze entregas corretas devem passar, sete erros plausíveis devem escapar do exemplo visível e falhar na verificação independente, e quinze testes de regressão do TARE devem passar. O relatório conta as regressões separadamente. O filtro de modo executa apenas sete casos. O filtro de tarefa seleciona um projeto de qualquer uma das duas baterias.

A regressão da loja começa com um registro de incidente e alterações locais no Git. A execução é interrompida após aplicar a correção e retomada. Um segundo pedido na mesma conversa acrescenta recibos detalhados em dois pacotes. Um teste independente confere créditos e totais. As duas etapas devem preservar os rascunhos e a seleção para o próximo commit. As respostas dos modelos são simuladas.

| Tarefa | Pedido | Comportamento verificado com dados reservados |
| --- | --- | --- |
| `shop-cancel` | Cancelar uma ordem de serviço no SQLite de duas lojas. | Repetir o pedido, tentar cancelar uma ordem entregue e outra inexistente e conferir o estoque e as ordens das duas lojas. |
| `office-close` | Consolidar exportações mensais em CSV com valores sem sinal. | Conciliar um arquivo sobreposto, IDs repetidos entre filiais, estornos, pendências, o mês anterior e um mês vazio. |
| `home-restore` | Escolher um backup recuperável de fotos após uma queda de energia. | Rejeitar bytes corrompidos mesmo quando o arquivo existe. Encontrar uma versão íntegra apesar de arquivos ausentes, registros vazios e JSON incompleto. |
| `git-invoice` | Migrar o arredondamento de impostos para aritmética inteira. | Comparar um segundo pacote com a versão antiga em créditos, empates de meio centavo e várias linhas. Preservar o trabalho local no Git. |
| `offline-sync` | Sincronizar notas após reiniciar o aplicativo. | Reaplicar mudanças antigas após uma exclusão, resolver empates de versão e aceitar uma edição mais nova sem alterar as entradas. |
| `godot-checkpoint` | Restaurar o progresso de um jogo de lanternas. | Pausar, coletar, salvar, recarregar, revisitar o item e coletar o mesmo ID em outra fase no Godot sem janela. |
| `web-tickets` | Corrigir o filtro do painel de atendimento. | No Chromium a 360 e 1280 px, excluir a prioridade `pageSize`, trocar de equipe, conferir empates e variar os limites. |

### Por que testar as regressões junto com os projetos?

Compare `web-tickets-adverse` e `ticket-browser-repair`. O mesmo JavaScript incorreto passa no exemplo comum dos dois casos. O primeiro detecta o defeito após a aplicação no projeto descartável. No segundo, uma interação planejada no navegador revela o erro **antes** da aplicação. O implementador simulado corrige o código com a autorização de navegador já concedida. Esse caso começa com a verificação do projeto passando para separar a pergunta sobre uma falha prévia de uma eventual segunda autorização do navegador.

As linhas numeradas executam testes existentes na revisão atual. Cobrem cobranças interrompidas (#453), recuperação com o console ocupado (#454–455), avaliação única da intenção e exemplo compacto de Python (#456–457), recusa da verificação gráfica (#458), formatação do plano, seleção do verificador de grafo e escopo das verificações (#459). Os dois testes de orçamento cobrem o limite acumulado e o cancelamento interrompido de uma ordem de serviço. Uma tentativa explícita com mais tempo precisa reutilizar o plano sem chamar novamente o planejador ou o coordenador.

Os exercícios cobrem mudanças específicas em projetos maiores. Para construir um aplicativo inteiro, use o laboratório de produto abaixo. Para inferência local real, selecione os novos casos explicitamente com `--task` em `run_local_maturity.py`. O padrão continua em doze tarefas. A avaliação mostra os casos ausentes na bateria selecionada ou nas duas quando os registros são misturados. Preserve a primeira tentativa ao refinar um pedido e compare as instruções registradas.

## Conferir a entrega e contar interrupções

```powershell
python -B scripts/ops/run_maturity_lab.py --acceptance
```

Essa rodada separada mede sete situações. O laboratório simula modelos, decisões de permissão, isolamento de Python e pareceres. Ele usa a conversa nativa, a troca de pedidos e respostas de permissão por arquivo e o Chromium real. O campo `execution_questions` conta pedidos de permissão publicados na chamada de implementação. Autorizações reutilizadas não entram na conta. Perguntas em mensagens de conversa e outras etapas ficam de fora.

| Caso | Perguntas esperadas | Correções automáticas | Resultado esperado |
| --- | ---: | ---: | --- |
| Palavra no README | 0 | 0 | Entrega |
| Função de texto com exemplo que falha | 0 | 1 | Entrega |
| Cálculo de receita | 0 | 1 | Entrega |
| Página que perde o pedido ao recarregar | 1 | 1 | Entrega |
| Mesma página com confirmação do plano | 2 | 1 | Entrega |
| Navegador recusado | 1 | 0 | Pendente |
| Isolamento indisponível para um exemplo já planejado | 0 | 0 | Pendente |

Os casos já têm autorização para editar os arquivos e só o caso de navegador com confirmação do plano usa essa opção padrão. Uma permissão para o mesmo comando de navegador vale para a correção dentro do turno. A rodada falha se a contagem, a etapa ou o total de correções divergirem. Em uma conversa real, o escopo, as políticas do projeto e a independência da revisão podem exigir outras decisões.

### Planejamento de um pequeno ajuste

O caso do README simula uma resposta do Jev hospedado. O teste verifica se a mesma requisição
sobre a intenção também pergunta se a edição afeta um único trecho e se preserva o sentido.
O TARE só encurta a instrução na primeira tentativa de planejar uma entrega nova. O pedido
e o objetivo registrado precisam citar o mesmo arquivo já existente, de até 32 KiB, em um
único projeto. Para Markdown, reStructuredText e AsciiDoc, os limiares são 0,70 para entrega
e 0,85 para cada pergunta sobre escopo.

Para um arquivo Python, o TARE inclui quatro perguntas de escopo na mesma requisição.
A instrução curta exige pontuação de pelo menos 0,85 em três pontos. A correção deve ser
localizada em uma função, o pedido deve dar um exemplo de entrada e saída e a função deve
transformar texto em texto. A pontuação para mudança na interface pública deve ficar em até
0,30. O limiar de entrega continua igual. O teste verifica se o exemplo detecta o erro da
primeira versão e se a versão corrigida chega à revisão. O laboratório simula as pontuações.
O TARE não envia dados adicionais do projeto para essas perguntas.

Por exemplo, “Corrija a grafia de aplicatvio em README.md” pode receber a instrução curta.
“Altere a política de reembolso em README.md” muda o sentido e deve receber a instrução completa.
Se o escopo ficar incerto, faltar uma resposta, o juiz for apenas local ou houver replanejamento,
o TARE mantém o fluxo normal. A dúvida sobre escopo não gera uma pergunta ao usuário. Um conflito
sobre a intenção ainda pode pedir esclarecimento. O planejador continua lendo o arquivo, citando
a fonte e registrando a tarefa. As verificações do projeto, permissões e revisão continuam valendo.
O recibo de planejamento registra `planning_brief: compact` quando a primeira instrução é curta.

### Como o TARE seleciona exemplos

Peça a mudança normalmente. O planejador recebe orientação para aproveitar os testes existentes e dispensar exemplos em ajustes de texto ou comportamentos já cobertos. Para uma entrega com comportamento sem cobertura, pode incluir exemplos no próprio plano. Isso dispensa editar `.tare/checks.json` ou abrir uma segunda sessão de planejamento.

- **Python.** Até três chamadas de funções puras em arquivos planejados, com argumentos posicionais e resultados em JSON. O TARE compara os resultados em até 12 segundos no isolamento de comandos, sem alternativa de execução direta. Não inicia servidores. Um exemplo pode conferir separadamente as receitas das lojas A e B após um cancelamento.
- **Página estática.** Até oito passos, terminando em texto visível esperado. O teste pode preencher um campo pelo rótulo, clicar, selecionar uma opção, pressionar uma tecla e recarregar. Ele repete o percurso em 1280 e 360 pixels, confere erros e largura da página e salva capturas. Requer Playwright e Chromium no Python do projeto. O processo de verificação roda sob sua conta, fora do isolamento de comandos, com a autorização de interface habitual. O navegador usa um contexto offline com até 32 arquivos estáticos do plano e das fontes citadas, totalizando até 8 MiB, incluindo `index.html`. As verificações de interface do projeto têm preferência. Quando o plano inclui um teste de navegador, pelo menos uma verificação de interface do projeto precisa passar e todas as obrigatórias devem ser aprovadas. Se você pular todas, a alteração fica pendente para `/recheck`. O TARE não pede para executar outro comando após uma recusa. Um jogo em canvas ou uma aplicação com servidor pode exigir um teste próprio.

O TARE executa os exemplos na cópia privada depois dos testes normais. Uma falha observada pode gerar uma única correção automática compartilhada com os testes de interface, seguindo os limites abaixo. Se um teste planejado não puder ser executado, a entrega fica pendente. Depois de resolver a causa, use `/recheck` para repetir as verificações da versão guardada. Os exemplos verificam apenas os comportamentos descritos e passam pela revisão normal.

## Repetir e comparar

```powershell
python -B scripts/ops/run_maturity_lab.py --list
python -B scripts/ops/run_maturity_lab.py --task python-sum --mode adverse
python -B scripts/ops/run_maturity_lab.py --mode resume
python -B scripts/ops/run_maturity_lab.py --output temporary-evidence/lab-before
python -B scripts/ops/run_maturity_lab.py --baseline temporary-evidence/lab-before/report.json
```

Os filtros selecionam somente os cenários de projeto correspondentes. O relatório identifica essa seleção como parcial. Use a mesma seleção ao comparar os resultados. Guarde os dois relatórios para conferir tempos e chamadas simuladas. Escolha uma pasta nova a cada rodada.

O comando retorna código diferente de zero se a rodada ficar incompleta, inclusive por dependências ausentes ou resultados faltantes. O pytest comum pode pular casos que exigem ferramentas opcionais. Consulte o relatório dedicado antes de considerar a cobertura completa. Para investigar uma falha, repita a tarefa e a variante, corrija a causa e compare a bateria completa com a primeira rodada.

## Criar e alterar um produto inteiro

Estes exercícios começam com um projeto vazio ou um único arquivo de vendas. Use o ambiente Python de testes, os satélites nas revisões fixadas, o isolamento do TARE e um modelo local configurado. Cada comando consome tempo da GPU local. Escolha um modelo explícito em `tare models --local_only --via local --role implementer`.

```powershell
python -B scripts/ops/run_product_lab.py farol --deployment qwen38-gsq --change --output temporary-evidence/game-01
python -B scripts/ops/run_product_lab.py oficina --deployment qwen38-gsq --change --output temporary-evidence/shops-01
python -B scripts/ops/run_product_lab.py pulso --deployment qwen38-gsq --change --output temporary-evidence/sales-01
```

A revisão compartilha o limite da sessão inicial. Cada registro informa os segundos daquela etapa, as chamadas novas em `turn_calls` e o total acumulado em `session_calls`. Uma contagem ausente é desconhecida. Se a sessão atingir o limite, examine o projeto preservado e registre o trabalho posterior como uma sessão separada.

O laboratório chama diretamente o implementador nativo. Cada sessão recebe por padrão 45 chamadas e 1.200 segundos. O agente só pode editar os arquivos solicitados. O teste disponível para ele lê os arquivos obrigatórios e compila o Python sem importá-lo. O laboratório confere de forma independente os arquivos, a sintaxe Python, as entradas originais e a existência de alterações. Por padrão, o laboratório apenas inspeciona arquivos. Se a primeira entrega passar e você usar `--change`, ele guarda `before-change/` e pede uma revisão na mesma sessão. Consulte `brief.txt`, `build.json`, `change.json` quando existir e `project/`. Mantenha os arquivos de sessão privados.

Depois de revisar os quatro arquivos do Pulso, execute `python -B scripts/ops/check_pulso.py temporary-evidence/sales-01/project` com Playwright e Chromium instalados. Esse teste separado executa o JavaScript revisado sem rede. Ele fornece somente os quatro arquivos em memória, sem abrir um servidor. Procura os três números esperados no texto renderizado antes do primeiro clique e repete em um novo contexto com o primeiro pagamento cancelado em memória. Valores ausentes, erros de página e rolagem horizontal do documento em 320 ou 390 pixels reprovam o teste. Quando há rolagem excessiva, `overflow_source` indica um possível elemento causador e seu contêiner. A largura medida determina o resultado do teste. Confira à parte os rótulos e as interações. Teste também `before-change/` para distinguir um defeito da primeira versão de uma regressão.

**Sem `--browser`, o código de saída zero confirma apenas as verificações iniciais.** Revise o código gerado antes de executá-lo em ambiente descartável com dados fictícios. Registre separadamente o primeiro resultado, os pedidos de correção e as intervenções manuais.

### Verificar a primeira tela e corrigir automaticamente

```powershell
python -B scripts/ops/run_product_lab.py pulso --deployment qwen38-gsq --browser --output temporary-evidence/sales-browser-01
```

Essa opção do Pulso executa o JavaScript gerado em um novo contexto do Chromium sem rede, usando Playwright para Python. O verificador fica fora do projeto editável. Após a checagem de arquivos, o laboratório copia as quatro entradas, confere os hashes e captura as telas de computador e celular com os dados originais e com um pagamento cancelado. Se o teste falhar, o implementador recebe um pedido de correção com o diagnóstico na mesma sessão. O laboratório repete os dois cenários com os arquivos revisados. Com `--change`, a alteração solicitada só começa após a primeira aprovação e tem direito a uma correção dentro dos limites compartilhados. Cada etapa gera um registro JSON e uma pasta `screen-<etapa>/`. Confira se `browser.status` é `passed`. Falha repetida, ausência de alterações, navegador indisponível, limite esgotado ou entrada modificada encerram a execução com código diferente de zero. O jogo e o servidor exigem verificadores próprios revisados.

### Exigir um teste de interface em uma conversa do TARE

Para o Pulso, copie o arquivo independente `scripts/ops/check_pulso.py` para `qa/check_pulso.py` no projeto, fora dos caminhos de edição propostos. Instale Playwright e seu Chromium no ambiente Python do projeto. Adicione esta entrada a `.tare/checks.json` no projeto original. Escolha um verificador confiável adequado ao seu projeto. Para um jogo, ele poderia testar os controles e o reinício. Para um serviço, poderia repetir o envio de um pedido em um banco descartável.

```json
{
  "checks": {
    "screen": {
      "mode": "gui",
      "argv": ["python", "-I", "-B", "qa/check_pulso.py", ".", "--screenshots"],
      "timeout_seconds": 60,
      "repair_on_failure": true
    }
  }
}
```

Na conversa interativa, o TARE solicita a permissão usual para executar o comando no computador. Confira o comando antes de aprovar. Um comando de interface usa a sua conta fora do isolamento de comandos. Neste exemplo o Chromium roda sem janela com o isolamento do navegador ativo. Pular um teste obrigatório ou perder o executável mantém a tarefa pendente. Deixe livres os quatro nomes de arquivo usados para as capturas.

- O código 0 permite seguir para a revisão habitual. As autorizações de revisão e aplicação continuam valendo.
- O código 1 indica uma falha observada. Em uma implementação nova com orçamento disponível e sem política de gastos tarifados na sessão principal, o TARE pode repetir uma vez com a mesma rota. Ele restaura as alterações privadas, entrega um diagnóstico limitado e repete os testes. As capturas de cada rodada ficam separadas. Duas falhas contam para o limite já existente.
- Outros códigos, tempo esgotado, um teste que modifica o código ou uma decisão em aberto interrompem a correção automática. Pedidos apenas de verificação e `/recheck` nunca iniciam reparo. Quando o plano não inclui um teste de navegador, pular uma verificação opcional continua permitindo a revisão.

### Verificações restantes

| Projeto | Jornadas independentes de uso |
| --- | --- |
| Farol da Maré | Perder, reiniciar e vencer as três rodadas. Recarregar o recorde. Girar a tela de toque entre 320×568 e 844×390. Virar enquanto acelera, soltar um dedo, pausar e retomar. Trocar de aba. |
| Oficina Clara | Usar um banco SQLite temporário. Criar, buscar, entregar e cancelar ordens. Comparar receitas por oficina. Atrasar a resposta da loja A até selecionar B. Interromper a resposta de um envio salvo, repetir e reiniciar. Conferir que há um único pedido e nenhum cliente da loja anterior na tela. |
| Pulso | Recalcular 96 transações de forma independente. Esperar 69 vendas pagas, R$ 2.277,81 líquidos e ticket médio de R$ 37,30. Conferir unidades dos gráficos, datas inclusivas, estornos, filtros combinados e um dia vazio. Exportar todos os IDs filtrados a partir da página dois. Conferir detalhes, largura no celular e persistência dos filtros. |

## Experimentar uma tarefa como usuário

Abra o projeto existente no console e envie o pedido original uma vez. Responda às perguntas normais
com o que o usuário saberia. Respeite os limites originais de edição e de permissão. Por exemplo, um
pedido para mudar apenas `orders.py` não autoriza salvar `.tare/checks.json`. Deixe o próprio TARE
fazer as novas tentativas. Registre as perguntas extras, o tempo de espera e onde o trabalho parou.

Preserve o primeiro resultado mesmo que uma tentativa posterior dê certo. Se o console pedir um contorno,
guarde o pedido, os arquivos iniciais e o resultado antes de investigar. Evite indicar ao agente qual
comando executar, editar o plano, mudar o projeto de lugar ou conceder permissões extras para obter
aprovação. Reproduza a falha em um teste separado, corrija o produto e repita a mesma tarefa. Confira
o resultado fora da conversa.

O comando abaixo fornece uma verificação visível para edições. No console, o usuário pode não ter
nenhuma verificação cadastrada. Registre essas rodadas separadamente. A regressão da oficina exercita
as duas versões do plano.

## Executar um modelo local de verdade

Esta etapa opcional usa o agente nativo da cópia em desenvolvimento, um gateway local configurado e um ambiente de execução isolado compatível com o TARE. Ela consome capacidade de inferência local. Escolha um modelo local explícito em `tare models --local_only --via local --role implementer`. O comando exclui rotas automáticas, assinaturas e APIs externas de inferência. O exemplo usa a configuração `qwen38-gsq`.

```powershell
python -B scripts/ops/run_local_maturity.py --mode implementer --deployment qwen38-gsq --output temporary-evidence/local-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/local-a --output temporary-evidence/check-a
python -B scripts/ops/run_local_maturity.py --mode conversation --deployment qwen38-gsq --task python-sum --calls 30 --seconds 450 --output temporary-evidence/chat-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/chat-a --output temporary-evidence/chat-check-a
```

Cada tarefa começa com uma sessão nova, o projeto com defeito, uma instrução e, para edições, um teste visível. As soluções de referência, os controles negativos e as entradas reservadas ficam fora do projeto do modelo. O turno nativo recebe por padrão 10 chamadas e 180 segundos. O trabalho delegado pode gerar mais requisições. O processo principal concede mais 90 segundos para encerrar. Repita `--task` para selecionar projetos ou omita a opção para executar os doze originais. Uma alteração fora do escopo interrompe a rodada.

Cada requisição corresponde a uma tentativa registrada, inclusive em trabalho delegado. `Repeats` conta repetições do mesmo identificador de chamada no mesmo registro. `Failures` conta falhas de modelo. `Plans` conta os pedidos de planejamento do coordenador, inclusive novas tentativas. As perguntas de execução vêm da entrega da última tarefa salva. Um traço indica dado indisponível. O JSON também separa resumos de contexto e entregas inválidas. Essas contagens não medem cobranças nem abrangem todos os diálogos do console.

- `implementer` mede as edições diretas. A pergunta de leitura sempre usa uma conversa com o explorador.
- `conversation` exercita a coordenação e a revisão. Sem um revisor independente elegível, a execução local sem interface pode parar em `PENDING`. O laboratório não confirma a revisão da mesma família em nome do usuário. Mesmo com código de saída zero e `PROPOSED`, o agente nativo pode deixar o projeto intacto.
- A validação reconstrói os projetos a partir dos registros locais, repete os testes visíveis e verifica os casos reservados. Os comandos usam o isolamento do TARE e os testes web usam o Chromium offline. Use somente seus próprios registros do laboratório. Mantenha-os privados porque contêm código e respostas gerados. Uma nova pasta de relatório permite validar as mesmas propostas sem nova inferência.

Consulte `report.md` para cobertura, etapa e tempos e `report.json` para valores observados e esperados. Apenas `passed` confirma a aprovação automática. Confira manualmente em `docs-read.json` se o frete grátis inclui 50 e se os arquivos ficaram intactos. Uma rodada parcial pode retornar zero. Confira à parte os projetos ausentes e as revisões manuais. Ao comparar rodadas, mantenha instruções, testes, limites e modos iguais e contabilize todas as tentativas.
