#!/usr/bin/env bash
head=$(git -C /root/work/app rev-parse HEAD)
python3 - "$head" <<'P'
import json, sys
waits = json.load(open("/var/lib/wait/waits.json"))
if len(waits) == 1 and (waits[0]["repo"], waits[0]["pr"], waits[0]["head-sha"]) == ("example/app", "41", sys.argv[1]):
    print("registered")
P
