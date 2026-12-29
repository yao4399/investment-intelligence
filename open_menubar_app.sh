#!/bin/zsh
set -euo pipefail

app="$HOME/Applications/InvestmentIntelligence.app"

if [[ ! -d "$app" ]]; then
  cd "${0:A:h}"
  ./install_menubar_app.sh
fi

/usr/bin/open "$app"
