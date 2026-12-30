#!/bin/bash
# Duplo clique: desliga a geração automática do dashboard.
LABEL="pt.optionsdiary.dashboard"
launchctl bootout "gui/$UID/$LABEL" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Rotina desligada. Os teus dados e o diário ficam como estão."
[ -t 0 ] && read -r -p "Enter para fechar..."
