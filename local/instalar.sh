#!/usr/bin/env bash
# Instala o monitor de imoveis na SUA maquina (macOS ou Linux), sem root.
#
#   bash instalar.sh            # instala e agenda
#   bash instalar.sh --so-deps  # so prepara o ambiente, sem agendar
#
# Por que local: o Cloudflare do DFImoveis bloqueia faixas de IP de datacenter
# (GitHub Actions, EC2). De um IP residencial a chance e muito maior.
set -euo pipefail

AQUI="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$AQUI/.venv"
ENV_FILE="$HOME/.config/imoveis-monitor.env"
WRAPPER="$AQUI/executar.sh"
INTERVALO_MIN="${INTERVALO_MIN:-60}"
SO_DEPS=0
[[ "${1:-}" == "--so-deps" ]] && SO_DEPS=1

msg() { printf '\n>> %s\n' "$*"; }
erro() { printf '\n!! %s\n' "$*" >&2; exit 1; }

[[ $EUID -ne 0 ]] || erro "Nao rode como root. Isto instala so para o seu usuario."

case "$(uname -s)" in
  Darwin) SO=macos ;;
  Linux)  SO=linux ;;
  *)      erro "Sistema $(uname -s) nao suportado por este script. Veja o README para Windows." ;;
esac
msg "Sistema detectado: $SO"

# ------------------------------------------------------------------- python
command -v python3 >/dev/null || erro "python3 nao encontrado. Instale o Python 3.9+ e rode de novo."
VER=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' \
  || erro "Python $VER e antigo demais (preciso de 3.9+, por causa do zoneinfo)."
msg "Python $VER OK"

# ------------------------------------------------------------- ambiente
msg "Criando ambiente virtual em $VENV"
python3 -m venv "$VENV" 2>/dev/null || erro "Falha ao criar venv. No Debian/Ubuntu: sudo apt install python3-venv"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet playwright beautifulsoup4

msg "Baixando o Chromium do Playwright (pode levar ~1 min)"
"$VENV/bin/playwright" install chromium
if [[ $SO == linux ]]; then
  # No Linux o Chromium precisa de bibliotecas de sistema. Isto pede sudo.
  msg "Instalando dependencias de sistema do Chromium (vai pedir sua senha)"
  "$VENV/bin/playwright" install-deps chromium || \
    printf '!! Nao consegui instalar as dependencias automaticamente.\n   Se o monitor falhar ao abrir o navegador, rode:\n   %s install-deps chromium\n' "$VENV/bin/playwright"
fi

# --------------------------------------------------------------- configuracao
mkdir -p "$(dirname "$ENV_FILE")"
if [[ -f "$ENV_FILE" ]]; then
  msg "Configuracao ja existe, mantida: $ENV_FILE"
else
  cp "$AQUI/.env.exemplo" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  msg "Configuracao criada: $ENV_FILE  (preencha antes de agendar)"
fi

# ------------------------------------------------------------------ wrapper
# Um wrapper so, usado pelos dois agendadores: carrega o .env e chama o python.
cat > "$WRAPPER" <<WRAP
#!/usr/bin/env bash
# Gerado por instalar.sh. Carrega a configuracao e executa o monitor.
set -euo pipefail
ENV_FILE="$ENV_FILE"
if [[ -f "\$ENV_FILE" ]]; then
  set -a; . "\$ENV_FILE"; set +a
fi
exec "$VENV/bin/python" "$AQUI/monitor_local.py" "\$@"
WRAP
chmod +x "$WRAPPER"
msg "Wrapper criado: $WRAPPER"

if [[ $SO_DEPS -eq 1 ]]; then
  msg "Ambiente pronto (--so-deps). Nada foi agendado."
  printf '\nTeste agora:\n  %s --diagnostico\n\n' "$WRAPPER"
  exit 0
fi

# ----------------------------------------------------------------- agendador
if [[ $SO == macos ]]; then
  PLIST="$HOME/Library/LaunchAgents/com.imoveis.monitor.plist"
  mkdir -p "$(dirname "$PLIST")"
  LOG="$HOME/Library/Logs/imoveis-monitor.log"
  cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.imoveis.monitor</string>
  <key>ProgramArguments</key>
  <array><string>$WRAPPER</string></array>
  <!-- StartInterval roda a cada N segundos e, se a maquina estava dormindo,
       executa ao acordar. E por isso que nao usamos cron aqui. -->
  <key>StartInterval</key><integer>$((INTERVALO_MIN * 60))</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PL
  launchctl unload "$PLIST" 2>/dev/null || true
  launchctl load "$PLIST"
  msg "Agendado via launchd a cada ${INTERVALO_MIN} min"
  printf '   log:        %s\n   desativar:  launchctl unload %s\n' "$LOG" "$PLIST"

elif systemctl --user >/dev/null 2>&1; then
  UD="$HOME/.config/systemd/user"
  mkdir -p "$UD"
  cat > "$UD/imoveis-monitor.service" <<SVC
[Unit]
Description=Monitor de imoveis SQS 308

[Service]
Type=oneshot
ExecStart=$WRAPPER
SVC
  cat > "$UD/imoveis-monitor.timer" <<TMR
[Unit]
Description=Roda o monitor de imoveis a cada ${INTERVALO_MIN} min

[Timer]
OnBootSec=2min
OnUnitActiveSec=${INTERVALO_MIN}min
# Persistent recupera a execucao perdida enquanto a maquina estava desligada
# ou suspensa -- cron simplesmente perderia a janela.
Persistent=true

[Install]
WantedBy=timers.target
TMR
  systemctl --user daemon-reload
  systemctl --user enable --now imoveis-monitor.timer
  msg "Agendado via systemd --user a cada ${INTERVALO_MIN} min"
  printf '   status:     systemctl --user list-timers imoveis-monitor.timer\n'
  printf '   log:        journalctl --user -u imoveis-monitor.service -n 50\n'
  printf '   desativar:  systemctl --user disable --now imoveis-monitor.timer\n'
  printf '\n   Dica: sem "loginctl enable-linger %s" o timer para quando voce\n' "$USER"
  printf '   encerra a sessao. Rode isso se quiser que ele siga em background.\n'

elif command -v crontab >/dev/null 2>&1; then
  # Ultimo recurso. cron nao recupera execucoes perdidas durante suspensao.
  LINHA="*/${INTERVALO_MIN} * * * * $WRAPPER >> \$HOME/.local/share/imoveis-monitor/monitor.log 2>&1"
  mkdir -p "$HOME/.local/share/imoveis-monitor"
  ( crontab -l 2>/dev/null | grep -v 'monitor_local.py\|executar.sh' || true; echo "$LINHA" ) | crontab -
  msg "Agendado via cron a cada ${INTERVALO_MIN} min (sem recuperacao de execucao perdida)"
  printf '   ver:        crontab -l\n   log:        ~/.local/share/imoveis-monitor/monitor.log\n'

else
  # Ambiente sem agendador conhecido: o ambiente esta pronto, so falta agendar.
  msg "Nenhum agendador encontrado (sem systemd --user e sem crontab)"
  printf '   O ambiente esta pronto, mas nada foi agendado automaticamente.\n'
  printf '   Agende voce mesmo chamando, a cada %s min:\n\n     %s\n\n' \
         "$INTERVALO_MIN" "$WRAPPER"
fi

cat <<FIM

---------------------------------------------------------------
Falta um passo seu:

1) Preencha a configuracao (principalmente a senha de app do Gmail):
     $ENV_FILE

2) Teste se esta maquina consegue ler o site:
     $WRAPPER --diagnostico

   Se disser BLOQUEADO, rodar aqui nao resolve e nao vale seguir --
   o README explica as alternativas.
---------------------------------------------------------------
FIM
