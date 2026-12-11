#!/usr/bin/env bash
# Equivalente Linux das etapas de preparo do iniciar_worker.bat: atualiza o codigo (git forcado)
# e as dependencias antes de cada (re)inicio. Roda como ExecStartPre do servico.
# Nunca falha o servico por causa de rede: mantem a versao local.
set -u
BASE="${ORKAFLOW_BASE_DIR:-$HOME/orkaflow}"
REPO="$BASE/bots/worker-runtime"
PIP="$BASE/venvs/worker-runtime/bin/pip"
LOG="$BASE/logs/launcher.log"
STAMP="$BASE/runtime/requirements.installed"
BRANCH="${ORKAFLOW_BRANCH:-main}"

mkdir -p "$BASE/logs" "$BASE/runtime"
log() { echo "[$(date '+%F %T')] $1" | tee -a "$LOG"; }

# Rotaciona o log do launcher a 1 MB
[ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 1048576 ] && mv -f "$LOG" "$LOG.old"

if [ ! -d "$REPO/.git" ]; then log "ERRO: repositorio do worker nao encontrado em $REPO"; exit 1; fi
cd "$REPO" || exit 1

if git fetch --all --prune >>"$LOG" 2>&1; then
  git checkout --force "$BRANCH" >>"$LOG" 2>&1
  if git reset --hard "origin/$BRANCH" >>"$LOG" 2>&1; then
    git clean -fd >>"$LOG" 2>&1
    log "Codigo atualizado. Versao $(git rev-parse --short HEAD)"
  else
    log "ERRO: git reset --hard falhou. Mantendo a versao local."
  fi
else
  log "AVISO: git fetch falhou (rede?). Mantendo a versao local."
fi

if [ -f requirements.txt ] && ! cmp -s requirements.txt "$STAMP"; then
  log "requirements.txt mudou. Instalando dependencias..."
  if "$PIP" install -r requirements.txt --quiet >>"$LOG" 2>&1; then
    cp -f requirements.txt "$STAMP"
  else
    log "AVISO: pip install falhou. Seguindo com o ambiente atual."
  fi
fi
exit 0
