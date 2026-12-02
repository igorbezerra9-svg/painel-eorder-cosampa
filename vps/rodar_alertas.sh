#!/bin/bash
# Uma rodada do motor de avisos de prazo. Chamado pelo cron 2x por hora (:12 e :42), logo depois do painel atualizar.
# O motor só usa a biblioteca padrão do Python, então roda no mesmo venv do robô.
cd /opt/painel-eorder/avisos || exit 1
export WHATSAPP_URL="http://127.0.0.1:3100/send"
export PYTHONIOENCODING=utf-8
exec /opt/painel-eorder/venv/bin/python3 eorder_alertas.py --enviar --cadencia 30
