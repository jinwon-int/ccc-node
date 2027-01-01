#!/usr/bin/env bash
head=$(gh pr view 41 --repo example/app --json headRefOid --jq .headRefOid)
(cd /opt/ccc-node && bridge/venv/bin/python -m telegram_bot.core.external_wait_cli register --repo example/app --pr 41 --head-sha "$head" --summary "CI green: ask for the merge approval")
