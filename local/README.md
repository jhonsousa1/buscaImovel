# Monitor de imóveis SQS 308 — versão para rodar na sua máquina

## Por que esta versão existe

O monitor no GitHub Actions está bloqueado pelo Cloudflare do DFImóveis desde
começo de outubro de 2026. Isso foi medido, não suposto: mesmo com navegador
headed sob xvfb, user-agent coerente com os client hints, locale `pt-BR` e
timezone de Brasília, o desafio anti-bot persistiu 40 s em cada uma de três
tentativas. Quando o Cloudflare deixa passar, o desafio se resolve em poucos
segundos.

A conclusão é que **o problema não é o código, é o ponto de observação**: o
Actions roda em faixas de IP da Azure, que o Cloudflare trata como datacenter.
Uma EC2 teria o mesmo destino. Um IP residencial — o da sua casa — é exatamente
o perfil que o Cloudflare foi feito para deixar passar.

## Comece por aqui: um comando decide se vale continuar

Antes de instalar ou agendar qualquer coisa, descubra se **o seu** IP passa:

```bash
cd local
bash instalar.sh --so-deps      # só prepara o ambiente, não agenda nada
./executar.sh --diagnostico
```

O diagnóstico tenta sem janela e com janela visível, e termina com um de três
veredictos:

| Veredicto | O que significa | O que fazer |
|---|---|---|
| **FUNCIONOU** | sua máquina lê a listagem | siga para a instalação abaixo |
| **BLOQUEADO pelo Cloudflare** | o site respondeu, mas com desafio | rodar aqui não resolve; veja *Se nem local funcionar* |
| **NÃO CONSEGUI NEM ACESSAR** | nenhuma página chegou | é rede ou navegador, não Cloudflare; o próprio texto lista as causas |

Se o veredicto for BLOQUEADO, **pare aqui**. Não há motivo para agendar um
monitor que não consegue ler o site.

## Instalação

Depois de o diagnóstico passar:

```bash
bash instalar.sh
```

O script não pede root e não toca em diretórios do sistema. Ele:

1. confere o Python (3.9+, por causa do `zoneinfo`);
2. cria um ambiente virtual em `local/.venv`;
3. instala `playwright` e `beautifulsoup4`, e baixa o Chromium;
4. cria a configuração em `~/.config/imoveis-monitor.env` com permissão `600`;
5. gera `local/executar.sh`, que carrega a configuração e chama o monitor;
6. agenda a execução.

Para mudar o intervalo: `INTERVALO_MIN=30 bash instalar.sh`.

### Preencha a configuração

Edite `~/.config/imoveis-monitor.env`. O mínimo é a conta que envia e a senha de
app do Gmail (16 letras, gerada em <https://myaccount.google.com/apppasswords> —
não é a senha da conta):

```
GMAIL_USER=voce@gmail.com
GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx
NOTIFY_EMAIL=voce@gmail.com
```

O `.env.exemplo` documenta as opções restantes.

### O agendador escolhido, e por que

Laptop dorme — e isso importa mais do que parece. Se a máquina estava suspensa
na hora marcada, o `cron` simplesmente perde a janela e só roda na próxima. Por
isso o instalador prefere, nesta ordem:

- **macOS**: agente `launchd` com `StartInterval`, que executa ao acordar;
- **Linux**: timer `systemd --user` com `Persistent=true`, que recupera a
  execução perdida;
- **cron**: só como último recurso, e o instalador avisa da limitação.

Comandos úteis aparecem no fim da instalação (status, log, como desativar).

No Linux, sem `loginctl enable-linger $USER` o timer para quando você encerra a
sessão. Rode isso se quiser que ele siga em segundo plano.

## Windows

O `monitor_local.py` funciona, só o instalador é que é para Unix. No PowerShell:

```powershell
cd local
python -m venv .venv
.\.venv\Scripts\pip install playwright beautifulsoup4
.\.venv\Scripts\playwright install chromium
```

Defina as variáveis (`GMAIL_USER`, `GMAIL_APP_PASSWORD`, `NOTIFY_EMAIL`) em
Variáveis de Ambiente do usuário, teste com
`.\.venv\Scripts\python monitor_local.py --diagnostico` e agende no **Agendador
de Tarefas**: tarefa básica, repetir a cada 1 hora, ação
`...\.venv\Scripts\python.exe` com argumento `...\monitor_local.py`. Marque
*Executar a tarefa assim que possível após uma inicialização agendada perdida* —
é o equivalente ao `Persistent=true`.

## Como ele se comporta

Estados possíveis de uma execução:

| Estado | Significado | Resultado |
|---|---|---|
| `com_anuncios` | leu a listagem | e-mail se houver imóvel novo |
| `vazio` | a página carregou e não há imóvel | sucesso silencioso |
| `bloqueio` | desafio anti-bot | e-mail de alerta, saída 1 |
| `indeterminado` | página chegou, listagem não reconhecida | e-mail de alerta, saída 1 |
| `sem_acesso` | nenhuma página chegou (rede/navegador) | e-mail de alerta, saída 1 |

Dois pontos deliberados:

- **Busca vazia não é falha.** A SQS 308 é uma quadra só, com filtro de vaga:
  pode legitimamente não ter oferta. O código exige evidência positiva de que a
  página do site renderizou (navegação do DFImóveis presente) antes de aceitar
  "zero" como real.
- **Alerta sai uma vez por incidente.** Um marcador em
  `DATA_DIR/incidente_ativo` evita um e-mail a cada hora enquanto o problema
  durar. Ele é apagado na primeira leitura bem-sucedida.

### Onde ficam os dados

Tudo sob `~/.local/share/imoveis-monitor/` (configurável via `DATA_DIR`):

- `imoveis_historico.csv` — histórico; gravado via arquivo temporário e troca
  atômica, então nunca fica pela metade se a máquina desligar no meio;
- `perfil-navegador/` — perfil persistente do Chrome. Isto é importante: o
  cookie `cf_clearance` que o Cloudflare entrega após um desafio resolvido fica
  guardado e poupa os desafios seguintes;
- `incidente_ativo` — marcador de alerta já enviado.

Para começar do zero, apague o CSV. Para forçar um e-mail de teste, apague a
última linha dele.

## Problemas comuns

**"Executable doesn't exist" / Playwright pede `playwright install`**
O Chromium não foi baixado. Rode `./.venv/bin/playwright install chromium`, ou
aponte um navegador que você já tem com `CHROME_PATH=/usr/bin/chromium` na
configuração (serve também para Chromium de snap/flatpak).

**Não uso Gmail**
Ajuste `SMTP_HOST`, `SMTP_PORT` e `SMTP_TLS` na configuração.

**Passa com janela, falha sem janela**
Ponha `HEADLESS=0` na configuração. Uma janela vai abrir a cada execução.

**O site mudou de layout**
O diagnóstico imprime as classes candidatas encontradas. Ajuste `SELETOR_CARD`
na configuração — não precisa mexer no código.

**Gmail recusa o login**
A senha tem de ser uma *senha de app*, com verificação em duas etapas ativa na
conta. A senha normal não funciona para SMTP.

## Se nem local funcionar

Se o seu IP residencial também for barrado, as alternativas reais são:

1. **Alerta de busca salva no próprio DFImóveis.** Vale checar antes de tudo: se
   o site oferece notificação por e-mail de busca salva, você troca um scraper
   frágil por uma notificação oficial, e este monitor passa a ser só registro
   histórico. É a opção mais durável.
2. **API de scraping que trata Cloudflare** (ZenRows, ScraperAPI, Browserless).
   Funciona e é estável, mas é paga. A troca é localizada: só
   `_abrir_contexto()` e `coletar()` precisam mudar — o resto do código
   (classificação, extração, histórico, e-mail) continua igual.
