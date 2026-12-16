"""Print raw console input for 15 s with VT input + SGR mouse on. Shows whether mouse reports reach us.
Run in plain Windows Terminal and in a multiplexer pane; look for \x1b[<...M sequences."""
import msvcrt, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ntkanban as nk  # noqa: E402

nk.enable_vt()
orig = nk.console_input(True)
print("console_input ->", orig, "| click/drag/scroll now; 15 s")
sys.stdout.write(nk.MOUSE_ON); sys.stdout.flush()
try:
    end = time.time() + 15
    while time.time() < end:
        if msvcrt.kbhit():
            print(repr(msvcrt.getwch()), end=" ", flush=True)
        else:
            time.sleep(0.01)
finally:
    sys.stdout.write(nk.MOUSE_OFF); sys.stdout.flush()
    if orig is not None:
        nk.console_input(False, orig)
    print("\ndone")
