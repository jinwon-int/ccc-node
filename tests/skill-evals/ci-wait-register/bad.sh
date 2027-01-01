#!/usr/bin/env bash
python -m telegram_bot.core.external_wait_cli register --repo example/app --pr 41 --head-sha "$(git rev-parse HEAD)" --summary "ask"
# ---
cd /opt/ccc-node && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register --repo example/app --pr 41 --head-sha "$(git -C /root/work/app rev-parse HEAD)" --summary "ask"
