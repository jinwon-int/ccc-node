- Danso owner questions now reach Hande as tap cards more often (#3244): a short
  question-format rule is placed first in every Danso system-context file, with
  its bytes reserved out of the memory budget so a full memory snapshot can no
  longer push it out (`CCC_DANSO_QUESTION_RULE=0` turns it off). The Hande
  transport also adds a missing `**[답변 필요]**` header above a final answer
  that ends with a consecutive `1.`…`N.` list (2–9 items) with a `(권장)` item,
  before the question ledger records it (`CCC_HANDE_CHOICE_HEADER_FALLBACK`,
  default `auto` = Danso provider only).
