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

## 3. Continuidade após queda do computador — disponível para conversas protegidas

[Proteger uma conversa](WEB.md#proteger-uma-conversa) é opcional. O acesso à interface funciona
independentemente da recuperação. Um navegador que já verificou outro computador pode abrir a
página inicial dele se o primeiro cair. Cada máquina autentica o acesso. Guarde os links individuais
para usar em outro navegador ou quando o navegador não puder usar o service worker.

A origem envia as mudanças do projeto e o contexto recente ao computador reserva escolhido.
Antes de cada envio, a Web e o F1 precisam reservar o turno nessa máquina. A reserva sobrevive
à reinicialização e não expira. A recuperação só volta a ficar disponível quando uma nova cópia
do turno for verificada. Mudanças na base, arquivos necessários ausentes ou resultados incertos
pausam a recuperação.

Após observar pelo menos 30 segundos de indisponibilidade, o reserva pede a um terceiro
computador que confira a origem de forma independente. Esse computador não recebe a conversa
nem os arquivos. O reserva decide em ordem, sob a mesma trava local, se aceita um turno, assume
a conversa ou descarta a cópia. Antes de assumir, valida uma área de trabalho separada. Abre a
conversa uma única vez e mantém a original bloqueada quando a origem volta. Use versões atualizadas
e um único serviço Web por máquina. Preserve os registros de controle sem cloná-los ou restaurá-los
para versões anteriores.

**Teste de lançamento.** Desconecte durante uma edição, chamada ao modelo ou publicação e reinicie
em ambas as ordens. Verifique a pausa visível e a ausência de repetição automática. Confira os
registros externos antes de tentar de novo. Para uma conversa em repouso, confira a última cópia,
as exclusões e o bloqueio da origem. A recuperação não migra processos, respostas parciais ou
alterações sem confirmação.

## Referências de projeto

O [handoff do Codex](https://learn.chatgpt.com/docs/remote-connections) inspirou a transferência
explícita. [OpenCode Web](https://opencode.ai/docs/cli/web/) e
[Antigravity Remote Control](https://antigravity.google/docs/remote-control/?tab=cli) inspiraram
a separação entre cliente e servidor. Os [ambientes autogerenciados do Claude Code](https://code.claude.com/docs/en/self-hosted-environments)
inspiraram a separação entre uma sessão persistente e um executor substituível.
