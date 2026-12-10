- **`settings_load_check.py`: would this bridge unit start? (#3015)** Runs the
  entry point's settings load with the environment systemd would give a unit
  (`Environment=` plus `EnvironmentFile=`) and starts nothing. Exit 1 means the
  bridge would exit at start; the output lists setting names and error types,
  never values. Run it after editing a bridge `.env` or unit environment;
  self-update runs it before restarting.
