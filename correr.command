#!/bin/bash
# Duplo clique no Finder para gerar e abrir o dashboard (macOS).
# Credenciais: usa o segredos.env do avaliador de ações se existir;
# caso contrário, o oauth.json em ~/Library/Application Support/TastytradePortfolio.
cd "$(dirname "$0")" || exit 1
ENV_FILE="../Pesquisa/segredos.env"
if [ -f "$ENV_FILE" ]; then
  python3 tastytrade_portfolio.py --env-file "$ENV_FILE" "$@"
else
  python3 tastytrade_portfolio.py "$@"
fi
status=$?
[ -t 0 ] && read -r -p "Enter para fechar..."
exit $status
