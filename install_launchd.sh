#!/bin/zsh
set -euo pipefail

cd "${0:A:h}"
./weibo_archive_service.sh install
./weibo_archive_service.sh status | sed -n '1,80p'
