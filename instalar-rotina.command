#!/bin/bash
# Duplo clique: gera o dashboard nos dias úteis às 10:30 (macOS, launchd).
# Para desligar: desinstalar-rotina.command
# Outra hora: HORA=9 MINUTO=45 ./instalar-rotina.command
cd "$(dirname "$0")" || exit 1
export LABEL="pt.optionsdiary.dashboard" DIR="$PWD" HORA="${HORA:-10}" MINUTO="${MINUTO:-30}"
export LOG="$HOME/Library/Logs/OptionsDiary.log"
export PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"

python3 - <<'PY' || { echo "Não consegui criar a rotina."; exit 1; }
import os, plistlib
e = os.environ
with open(e["PLIST"], "wb") as f:
    plistlib.dump({
        "Label": e["LABEL"],
        "ProgramArguments": ["/bin/bash", e["DIR"] + "/correr.command", "--no-open"],
        "EnvironmentVariables": {"PATH": e["PATH"], "PYTHONUNBUFFERED": "1"},
        "StartCalendarInterval": [{"Weekday": d, "Hour": int(e["HORA"]), "Minute": int(e["MINUTO"])} for d in range(1, 6)],
        "StandardOutPath": e["LOG"], "StandardErrorPath": e["LOG"],
    }, f)
PY

launchctl bootout "gui/$UID/$LABEL" 2>/dev/null
sleep 1
if ! launchctl bootstrap "gui/$UID" "$PLIST" && ! { sleep 3; launchctl bootstrap "gui/$UID" "$PLIST"; }; then
  echo "O macOS recusou a rotina. Ficheiro: $PLIST"; exit 1
fi

# Corre já uma vez da mesma forma que às 10:30: é a única maneira de saber se o
# macOS deixa a rotina ler a pasta do OneDrive.
echo "A testar a rotina (até 5 minutos). Se o macOS pedir acesso à pasta, aceita."
: > "$LOG"
launchctl kickstart "gui/$UID/$LABEL"
for _ in $(seq 60); do
  sleep 5
  if grep -q "Dashboard written to" "$LOG"; then
    printf 'Rotina ativa: dias úteis às %02d:%02d.\nRegisto: %s\n' "$((10#$HORA))" "$((10#$MINUTO))" "$LOG"
    [ -t 0 ] && read -r -p "Enter para fechar..."
    exit 0
  fi
  grep -qE "^Error:|Operation not permitted|No such file" "$LOG" && break
done
echo "A rotina ficou instalada, mas o teste não terminou bem. Últimas linhas:"
tail -n 15 "$LOG"
echo
echo "Se disser 'Operation not permitted': Definições do Sistema > Privacidade e Segurança >"
echo "Acesso total ao disco, e adiciona /bin/bash. Depois corre este ficheiro outra vez."
[ -t 0 ] && read -r -p "Enter para fechar..."
exit 1
