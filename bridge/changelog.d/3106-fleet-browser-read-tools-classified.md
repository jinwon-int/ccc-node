- **fleet-browser read tools are classified (#3106).** The two guard-native
  readers `web_read_static` and `web_read_rendered` (GET only, no profile,
  cookies, or login) join the allowed fleet-browser tool list, and the routing
  prompt says they are the fallback after Firecrawl failed on a URL, not a
  first read. Session-material tools stay disallowed.
