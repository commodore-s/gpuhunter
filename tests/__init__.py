"""Offline tests - no browser, no network. Run from the project folder:

    .venv\\Scripts\\python.exe -m unittest discover -s tests -t . -v      (Windows)
    .venv/bin/python -m unittest discover -s tests -t . -v                (Linux, macOS)

Live store checks are deliberately not here (sites change daily); use
`python monitor.py --once` with a scratch GPUHUNTER_DATA / CONFIG_FILE for those.
"""
