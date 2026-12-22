# Continuidade das conversas

O celular é um cliente. O computador do projeto mantém os arquivos de trabalho, o processo
do agente e os registros de execução. Conseguir abrir outro computador pelo seletor não
garante que ele tenha uma cópia atualizada do trabalho. Cada etapa tem seu próprio critério
de lançamento.

## 1. Um computador, duas interfaces — disponível

[A Web e o F1](WEB.md#continuar-uma-conversa-no-mesmo-computador) usam o mesmo histórico e
os mesmos registros do agente. Basta o armazenamento local existente. A etapa dispensa outro
serviço, porta ou cópia do histórico. O navegador pode desconectar enquanto o servidor web
continua trabalhando. A queda de um processo ou do computador ainda pode interromper a execução.

- Acompanhe a solicitação pendente mesmo depois de salvar rascunhos e de verificações sem
  conclusão. É possível escrever enquanto outro processo controla o turno. O cancelamento
  e a aprovação ficam na interface de origem.
- Exiba uma resposta salva apenas quando ela corresponder ao projeto, à sessão e à execução.
  A Web aceita a última execução concluída de uma conversa compatível de projeto único.
  Uma resposta recuperada pode indicar falha. Ela não comprova entrega nem aprovação.
- Confira os registros de novo ao gravar. A revisão da conversa e o bloqueio de escrita
  protegem a próxima gravação. Evidências ausentes ou conflitantes mantêm o turno pendente.
  O silêncio do agente nunca comprova conclusão.

**Teste de lançamento.** Comece no terminal, abra no celular, escreva enquanto o agente
trabalha e envie quando chegar a resposta. Reabra pelo F1. Simule a perda da gravação final
da interface, reinicie a Web e repita a solicitação de continuação com o mesmo identificador.
Exija uma resposta e uma chamada ao provedor por turno de teste. Cubra também um resultado
corrompido, uma execução mais recente, outro processo ativo e um rascunho pendente.

## 2. Transferência voluntária — disponível

Use [Move this chat](WEB.md#mover-uma-conversa) no menu lateral. O projeto precisa estar
disponível nos dois computadores. Cada lado verifica o endereço HTTPS configurado do outro.
Uma oferta temporária permite ao destino buscar apenas a transferência selecionada.
O pacote não passa pelo navegador.

1. Termine o turno em um ponto confirmado. Suspenda as gravações na origem e
   registre o identificador da transferência. Uma ação externa de resultado incerto impede a mudança.
2. Confira o repositório e o commit de base. Prepare uma área de trabalho isolada no destino
   com o contexto limitado da conversa, resultados de verificações, alterações rastreadas e
   novos arquivos incluídos explicitamente. Deixe credenciais, aprovações, dados privados da
   máquina e arquivos excluídos na origem. Avise sobre anexos e a conferência das dependências. Valide
   caminhos, conflitos entre maiúsculas e minúsculas, tamanhos e hashes dos conteúdos.
3. Reconstrua uma sessão local com as permissões, modelos disponíveis e orçamentos do destino.
   Só habilite a execução depois que a origem registrar a liberação. Deixe na origem um link
   somente para consulta. Repetir a mesma transferência deve produzir o mesmo resultado.
   Se a confirmação se perder, confira quem controla a sessão antes de liberar qualquer lado.

**Teste de lançamento.** Mova um dashboard inacabado entre Windows e Linux nos dois sentidos.
Exija as mesmas alterações e verificações, incluindo um novo recurso visual. Corte a conexão
em cada etapa. Recuse destino com alterações locais, base divergente, insumo ausente ou nome
conflitante sem sobrescrever trabalho. A transferência depende dos dois computadores online.

## 3. Continuidade após queda do computador — planejada

Separe o acesso da execução. Primeiro, permita que o celular abra outra Web verificada quando
o computador preferido estiver indisponível. Preserve a validação de identidade em cada host.
Um endereço único e estável exige um mecanismo independente de roteamento. Mantenha os links
individuais como alternativa.

Nos projetos habilitados explicitamente, replique pontos de recuperação verificados antes da
falha. Mostre a hora da última cópia e o trabalho que pode faltar. Retome apenas de uma cópia
confirmada com arquivos correspondentes. Mantenha as réplicas em modo de leitura até que uma
autoridade independente conceda controle exclusivo e impeça o antigo responsável de agir.
Dois computadores desconectados e um prazo de espera não dão essa garantia.

**Teste de lançamento.** Isole a máquina responsável durante uma edição, uma chamada ao modelo
e uma publicação. Reconecte as duas em ordens diferentes. Exija no máximo um executor autorizado,
nenhuma cobrança ou publicação duplicada e uma pausa visível para toda ação de resultado incerto.
Confira os registros externos antes de repetir. Se a operação não puder garantir exclusividade
ou confirmar o resultado, pause para revisão. Não prometa recuperar tokens, processos ou
alterações que ficaram fora do último ponto de recuperação.

## Referências de projeto

O [handoff do Codex](https://learn.chatgpt.com/docs/remote-connections) inspirou a transferência
explícita. [OpenCode Web](https://opencode.ai/docs/cli/web/) e
[Antigravity Remote Control](https://antigravity.google/docs/remote-control/?tab=cli) inspiraram
a separação entre cliente e servidor. Os [ambientes autogerenciados do Claude Code](https://code.claude.com/docs/en/self-hosted-environments)
inspiraram a separação entre uma sessão persistente e um executor substituível.
