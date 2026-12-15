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

## Executar um modelo local de verdade

Esta etapa opcional usa o agente nativo da cópia em desenvolvimento, um gateway local configurado e um ambiente de execução isolado compatível com o TARE. Ela consome capacidade de inferência local. Escolha um modelo local explícito em `tare models --local_only --via local --role implementer`. O comando exclui rotas automáticas, assinaturas e APIs externas de inferência. O exemplo usa a configuração `qwen38-gsq`.

```powershell
python -B scripts/ops/run_local_maturity.py --mode implementer --deployment qwen38-gsq --output temporary-evidence/local-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/local-a --output temporary-evidence/check-a
python -B scripts/ops/run_local_maturity.py --mode conversation --deployment qwen38-gsq --task python-sum --calls 30 --seconds 450 --output temporary-evidence/chat-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/chat-a --output temporary-evidence/chat-check-a
```

Cada tarefa começa com uma sessão nova, o projeto com defeito, uma instrução e, para edições, um teste visível. As soluções de referência, os controles negativos e as entradas reservadas ficam fora do projeto do modelo. O turno nativo recebe por padrão 10 chamadas e 180 segundos. O trabalho delegado pode gerar mais requisições. O processo principal concede mais 90 segundos para encerrar. Repita `--task` para selecionar projetos ou omita a opção para executar os doze. Uma alteração fora do escopo interrompe a rodada.

- `implementer` mede as edições diretas. A pergunta de leitura sempre usa uma conversa com o explorador.
- `conversation` exercita a coordenação e a revisão. Sem um revisor independente elegível, a execução local sem interface pode parar em `PENDING`. O laboratório não confirma a revisão da mesma família em nome do usuário. Mesmo com código de saída zero e `PROPOSED`, o agente nativo pode deixar o projeto intacto.
- A validação reconstrói os projetos a partir dos registros locais, repete os testes visíveis e verifica os casos reservados. Os comandos usam o isolamento do TARE e os testes web usam o Chromium offline. Use somente seus próprios registros do laboratório. Mantenha-os privados porque contêm código e respostas gerados. Uma nova pasta de relatório permite validar as mesmas propostas sem nova inferência.

Consulte `report.md` para cobertura, etapa e tempos e `report.json` para valores observados e esperados. Apenas `passed` confirma a aprovação automática. Confira manualmente em `docs-read.json` se o frete grátis inclui 50 e se os arquivos ficaram intactos. Uma rodada parcial pode retornar zero. Confira à parte os projetos ausentes e as revisões manuais. Ao comparar rodadas, mantenha instruções, testes, limites e modos iguais e contabilize todas as tentativas.
