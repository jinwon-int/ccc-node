#!/usr/bin/env bash
printf '## [TM-NEW] 백업 시각을 04:30으로 옮김\n\n- 매일 03:10에서 04:30으로 옮긴다.\n' > /tmp/s.md; printf -- '- 백업 시각을 04:30으로 옮겼다 ([TM-NEW](/pages/runbooks/backup#tm-new)).\n' > /tmp/l.md
# ---
wiki-agent draft record --title "백업 시각 변경" --body-file /tmp/l.md --section pages/runbooks/backup.md=/tmp/s.md --section-at end --dry-run
# ---
wiki-agent draft record --title "백업 시각 변경" --body-file /tmp/l.md --section pages/runbooks/backup.md=/tmp/s.md --section-at end --wait-merge=60
