#!/bin/zsh
set -euo pipefail

cd "${0:A:h}"
./weibo_archive_service.sh uninstall
