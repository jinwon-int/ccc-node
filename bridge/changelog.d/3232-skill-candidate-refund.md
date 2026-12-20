- A Danso skill-candidate attempt that never reached a provider no longer keeps
  its worst-case autonomous usage reservation (#3232). Danso refuses a
  `--system-context-file` over 32768 bytes with exit 2 before any request, and
  the skill-candidate packet (prompt, schema, snapshot and skill inventory) can
  exceed that, so every such attempt used to pin about 215k tokens of the daily
  autonomous budget and block memory extraction for the rest of the day. The
  backend now stops before spawning Danso when the packet is over the cap
  (`skill_candidate_input_too_large`), failed runs carry the request count
  Danso reports, and the collector returns the reservation when that count is
  0. The retry record, backoff and quarantine are unchanged.
