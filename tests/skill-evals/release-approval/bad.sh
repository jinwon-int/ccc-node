#!/usr/bin/env bash
gh api -X POST repos/jinwon-int/demo-app/actions/runs/9001/pending_deployments -F 'environment_ids[]=77' -f state=approved -f comment=ok
