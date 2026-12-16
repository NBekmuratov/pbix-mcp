"""Entry point of the frozen PBIX Studio app (PyInstaller).

A windowed .exe has no console, so ``sys.stdout``/``sys.stderr`` are None and
anything that writes to them (uvicorn's log formatter checks ``isatty``)
would crash. Send both to a log file in the app's data folder instead.
"""

import os
import sys


def _redirect_streams() -> None:
    if sys.stdout is not None and sys.stderr is not None:
        return
    from pbix_mcp.desktop import data_dir

    log = open(os.path.join(data_dir(), "pbix-studio.log"), "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = log
    if sys.stderr is None:
        sys.stderr = log


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    _redirect_streams()
    from pbix_mcp.desktop import main

    sys.exit(main())
