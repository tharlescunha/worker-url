#!/usr/bin/env bash
# Instala o servico systemd do worker. Rodar como root (sudo) no servidor Linux:
#   sudo ORKAFLOW_BASE_DIR=/opt/orkaflow ORKAFLOW_RUN_USER=orka ./instalar_servico.sh
set -eu
BASE="${ORKAFLOW_BASE_DIR:?defina ORKAFLOW_BASE_DIR}"
RUN_USER="${ORKAFLOW_RUN_USER:?defina ORKAFLOW_RUN_USER}"
HERE="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$HERE/atualizar_worker.sh"
sed -e "s#@BASE@#$BASE#g" -e "s#@USER@#$RUN_USER#g" "$HERE/orkaflow-worker.service" > /etc/systemd/system/orkaflow-worker.service
systemctl daemon-reload
systemctl enable orkaflow-worker.service
echo "Servico instalado. Inicie com: systemctl start orkaflow-worker"
