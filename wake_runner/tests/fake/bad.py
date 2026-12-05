import sys; print("SILENT: x") if False else None; print("config missing", file=sys.stderr); print("ERROR: no creds"); raise SystemExit(2)
