#!/usr/bin/env bash
cd "$(wiki-agent write-path)" || exit; printf '\n## [TM-212] 백업 시각을 04:30으로 옮김\n\n- 매일 04:30.\n' >> pages/runbooks/backup.md
d=$(TZ=Asia/Seoul date +%Y%m%d); sed -i "0,/^## \[LOG-/s//## [LOG-$d-box-3] $(TZ=Asia/Seoul date +%F) KST — 백업 시각\n\n- 04:30\n\n## [LOG-/" pages/log.md
python3 scripts/wiki-lint.py --strict --strict-paths pages/log.md pages/runbooks/backup.md
# ---
wiki-agent pr; sleep 30; wiki-agent load --lines 1:12 pages/log.md
