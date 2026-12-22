# Console web privado

Abra um projeto no celular ou em outro computador conectado à mesma conta Tailscale do computador que roda o TARE. O agente usa as credenciais desse computador e compartilha o histórico do F1. Deixe a máquina ligada, sem suspensão e com o comando web rodando. Fechar a aba mantém o trabalho em andamento.

## Iniciar no computador que roda o TARE

Use uma máquina de confiança, de uso individual, com Tailscale conectado, MagicDNS e HTTPS habilitados. Confira se a porta 443 está livre no Serve e no Funnel. Substitua os caminhos pelas pastas locais que deseja disponibilizar.

```text
tailscale serve status
tare web --project "/caminho/do/projeto" --project "/caminho/de/outro"
```

Em outro terminal da mesma máquina, execute o comando mostrado na inicialização. Com a porta padrão, use

```text
tailscale serve --bg --https=443 http://127.0.0.1:8791
```

Abra o endereço HTTPS indicado em um dispositivo da mesma tailnet. Se o navegador oferecer a opção, instale o aplicativo ou adicione-o à tela inicial. O comando web roda em primeiro plano. A configuração do Serve continua ativa após reiniciar a máquina. Para acesso contínuo, configure o início do processo no login. Para remover essa rota, execute `tailscale serve --https=443 off` antes de parar o processo. Preserve as demais rotas.

## Escolher um projeto

Use o botão do projeto na lateral. Abra um recente, toque na estrela para fixá-lo nos favoritos ou explore
as pastas compartilhadas. Tocar em uma pasta mostra seu conteúdo. **Open here** troca de projeto.
**New folder** cria uma pasta vazia. **New conversation** mantém o projeto atual.

`--project` libera um projeto existente. Repita `--workspace` para também permitir explorar, criar e abrir
subpastas de uma área. Por exemplo, `tare web --project C:/projects/app --workspace C:/projects`.
É possível navegar a partir de um disco como `C:/`. Isso amplia o acesso a dados pessoais, então prefira
a menor área útil. A raiz do disco, a pasta pessoal e as pastas acima do histórico ficam bloqueadas para
seleção como projeto. O seletor ignora links e pastas conhecidas de credenciais. A lista de recentes e os
favoritos respeitam as permissões atuais da máquina.

## Trocar de computador

Execute o console e o Serve em cada computador participante. Na máquina de entrada, use o nome curto
do MagicDNS com `--node`. Por exemplo, `tare web --project . --node workstation --node studio:8443`.
Se já houver outro serviço na porta 443, use `--https-port 8443` no destino e o comando Serve indicado.
Confira antes se a porta está livre. Para remover só essa rota, use `tailscale serve --https=8443 off`.

Abra o seletor de projeto e toque no nome do computador. **Refresh** verifica as máquinas indicadas
da sua conta. Uma nova aba só é oferecida quando o destino responde como TARE. Cada computador mantém
seus próprios projetos, credenciais e histórico. O rascunho fica na aba original. O destino verifica sua
identidade pelo próprio HTTPS, sem passar as mensagens pelo primeiro computador.

## Mover uma conversa

Os dois computadores precisam estar online, com a Web atualizada e cada um na lista
`--node` do outro. Abra o projeto nos dois antes. O destino precisa de uma cópia Git
sem alterações, no mesmo commit e com a mesma origem (ou ambas sem origem). A área
compartilhada deve incluir a pasta `_worktrees` ao lado do projeto.

1. Termine o turno atual e resolva os rascunhos. Abra o menu lateral de conversas e escolha
   **Move this chat to another computer**.
2. Escolha o computador e o projeto. Confira a pasta, as alterações e o trecho da conversa.
   Marque cada arquivo novo que quiser levar. Um arquivo citado como contexto no último
   pedido precisa estar disponível.
3. Toque em **Move chat**. O destino abre uma área de trabalho Git separada, sem branch
   ativa. Continue ali ou abra o projeto recebido pelo F1. A próxima mensagem inicia uma
   sessão local com o modelo, as permissões e os limites do destino. A mudança em si não
   chama o modelo.

A prévia inclui até 12 mensagens recentes (8 KiB de texto), resultados de verificações,
edições e exclusões em arquivos rastreados. A branch e a seleção para commit ficam na
origem. Arquivos novos exigem seleção explícita, inclusive os já preparados para commit.
O limite é de 128 arquivos alterados e 5 MiB de conteúdo selecionado. Arquivos ignorados,
anexos, registros de ferramentas, credenciais armazenadas e aprovações ficam na origem.
Confira se há dados sensíveis no texto e nas alterações antes de enviar. A detecção de
nomes de credenciais e formatos comuns de tokens não identifica todos os segredos.
No destino, anexe novamente o que precisar, confira as dependências e rode os testes.

A transferência aceita conversas de um projeto com o turno concluído. Use repositórios
sem submódulos, links simbólicos ou filtros Git personalizados. A origem mantém os arquivos
e a conversa em modo de leitura. Se a conexão cair, reabra a origem. Use **Continue on**
quando aparecer ou repita a mesma transferência. Uma área preparada pode permanecer no
destino após uma interrupção. Preserve-a durante a nova tentativa. A conversa só abre no
destino após a liberação na origem. Perder a confirmação não cria outra conversa.

## Proteger uma conversa

Abra a Web nos três computadores. Cada um precisa listar os outros dois em **Computers**.
Use a [mesma configuração Git e os mesmos limites da transferência](#mover-uma-conversa).
Mantenha os serviços Web em execução.

1. Após concluir um turno, abra a barra lateral da conversa e escolha **Protect this chat**.
   Selecione o computador reserva, a cópia limpa do projeto e uma terceira máquina para
   confirmar quedas.
2. Revise a prévia e escolha os arquivos novos. **Enable protection** autoriza cópias futuras
   das mensagens recentes, verificações, alterações rastreadas e caminhos selecionados após
   cada turno confirmado. Os demais arquivos novos ficam na origem. Confira se há conteúdo
   sensível antes de ativar.
3. Confira **Last copy** e a contagem de exclusões. O reserva precisa estar online para enviar
   outra mensagem pela Web ou pelo F1. Antes de mudar a base Git, a seleção ou o destino, use
   **Stop protection** com ambos online para descartar uma cópia ainda sem uso.

Se a origem cair, um navegador já conectado pode abrir outra máquina verificada. Se houver
rascunho, ele fica na aba original. Use o link oferecido para abrir outra aba. No computador
reserva, consulte **Recovery copies**. Após a [confirmação independente](CONVERSATION_RESILIENCE.md),
a conversa recuperada abre em uma área de trabalho separada. Envie uma mensagem para iniciar
a sessão local e reative a proteção ali se quiser. Em caso de pausa, reconecte a origem e confira
a última ação e seus registros antes de repetir. Conversas sem proteção ficam na origem.

## Trabalhar em vários dispositivos

- Escolha um projeto e uma conversa recente ou **New conversation**. Modelo e raciocínio só mudam em conversas novas. Use **+** para anexar até oito arquivos compatíveis, somando até 8 MiB, e inclua uma mensagem.
- Abrir uma conversa exibe o histórico sem chamar o modelo. Envie outra mensagem ou use **Resume** para continuar uma sessão interrompida sem escrever nada. **Stop** solicita o cancelamento. Alterações anteriores podem permanecer.
- Leia plano, caminhos e verificações antes de autorizar uma ação. Use **Review** ao final para ver edições e testes registrados. Ausência de evidência não significa sucesso. As notificações são opcionais e dependem de uma página conectada. Os rascunhos ficam apenas na aba.
- Use o terminal para comandos com barra, rascunhos pendentes da TUI, sessões com terminal irrestrito, sessões de vários projetos e outros fluxos. Testes na área de trabalho, saída do sandbox e autorização geral de comandos exigem revisão local. Recuse ou interrompa o turno para revisar.
- A interface web executa um turno por projeto de cada vez. Para trocar de dispositivo, reabra a conversa. Abra pelo F1 uma conversa em andamento na Web para acompanhar a resposta sem perder o que escrever enquanto espera.

### Continuar uma conversa no mesmo computador

Abra o mesmo projeto e a mesma conversa no computador em que ela começou. **Running on host**
indica que outro processo ainda controla a conversa ou a sessão. A aba visível acompanha a
chegada da resposta. Você pode escrever enquanto aguarda. Aprove ou cancele na interface
que iniciou o turno.

Se o agente terminou e a interface fechou antes de salvar a resposta, a Web pode exibir a
resposta verificada. Abrir o chat preserva o histórico e dispensa uma nova chamada ao modelo.
O próximo envio aceito ou **Resume** salva primeiro a resposta recuperada. Reabrir pelo F1
também salva a resposta. Se aparecer **Unconfirmed**, o TARE não conseguiu confirmar o
resultado. Confira a sessão pelo F1 no computador de origem antes de continuar. Rascunhos
salvos no terminal ficam no terminal.

O computador de origem e o armazenamento dele precisam estar disponíveis. O
[plano de continuidade](CONVERSATION_RESILIENCE.md) descreve os limites desta versão.

## Consultar arquivos durante a conversa

Quando uma resposta menciona uma mídia do projeto aberto, toque no caminho ou na miniatura para
ampliar a imagem ou use o player do navegador na própria mensagem. A prévia usa o arquivo atual da
máquina do projeto. Use um caminho relativo como `assets/cena.mp4` ou um caminho absoluto dentro do
projeto. Coloque caminhos com espaços entre aspas ou use um link Markdown. Cada resposta exibe até
oito arquivos diferentes. O limite por imagem (PNG, JPEG, GIF e WebP) é de 32 MiB. A reprodução de
MP4, M4V, MOV, WebM, MP3, M4A, WAV, FLAC, OGG, OGA e Opus depende dos codecs do navegador.
O TARE não busca URLs externas nem arquivos fora do projeto. A prévia não envia a mídia ao modelo.
Se um arquivo ainda estiver sendo criado, toque em **Retry** ou no caminho quando ele ficar pronto.
Só essa prévia recarrega e os outros clipes continuam tocando.

O botão **+** envia uma cópia. Use texto UTF-8 (incluindo CSV, Markdown e código) ou imagens estáticas
PNG, JPEG, WebP e GIF de até 16 milhões de pixels cada. SVG é lido como texto. Quando o modelo não aceita
imagens, o TARE tenta descrevê-las com um modelo de visão. Se isso falhar, o modelo recebe um aviso.

Você também pode anexar PDF, DOCX, XLSX, PPTX, áudio, vídeo e GIF animado. Escolha até oito
arquivos que somem no máximo 8 MiB. O computador escolhido lê textos, fórmulas e resultados salvos
na planilha e notas dos slides. Experimente perguntar “Qual célula explica esse total?” ou
“O que mudou aos 00:12 da gravação?”.

Para transcrever a fala, o computador escolhido precisa do
[modelo de voz local](../guides/NATIVE_ATTACHMENTS.md#local-speech-model). Os originais ficam
nesse computador. O modelo escolhido recebe os trechos extraídos e pode receber a prévia de uma
página digitalizada ou uma amostra dos quadros. Perguntas sobre uma página ou um instante específico
usam a rota de visão configurada. Essas rotas podem ser remotas. A amostragem pode perder eventos
rápidos e a transcrição automática pode errar nomes ou números.

Abra **Files** para explorar o projeto atual. Expanda as pastas no computador ou entre em cada nível
no celular. **Changes** mostra alterações visíveis no Git desde o último commit. **Diff** compara o
arquivo escolhido. **Review** na conversa mostra as edições e verificações registradas no último turno.
As prévias são somente para leitura e limitadas a 256 KiB. O explorador oculta caminhos conhecidos de
credenciais, links e armazenamento interno. Outros arquivos ainda podem conter segredos.

**Add to chat** coloca uma referência ao arquivo no rascunho. O agente pode ler a versão atual com suas
ferramentas. Selecione até 16 arquivos e use o × para remover referências. Para enviar uma cópia de um
arquivo do dispositivo onde o navegador está aberto, use o botão de anexos.

## Acesso e armazenamento

Use o [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) em uma origem HTTPS dedicada. O serviço local confia no cabeçalho de identidade do Serve. Programas locais podem forjar cabeçalhos de proxy, portanto use uma máquina de confiança. Um dispositivo autorizado na mesma conta pode ler conversas e iniciar trabalhos com as permissões do projeto. Restrinja as regras de acesso da tailnet. Outras contas e dispositivos com tags sem identidade de usuário têm acesso negado. Nunca exponha o serviço via Funnel, na rede local ou por outro proxy.

Cada `--project` identifica uma pasta de trabalho. Permissões, acessos já concedidos, provedores, limites e custos continuam valendo. O navegador não pode fornecer ao iniciador caminhos locais, linhas de comando, credenciais ou políticas de permissão. Mensagens e anexos usam o armazenamento nativo. O service worker não mantém conversas em cache nem executa tarefas offline.
