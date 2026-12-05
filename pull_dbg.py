"""Pull the board debug log into workspace debug-0cf5c2.log for this debug session.

    python pull_dbg.py
    python pull_dbg.py COM5

The board keeps dbg.ndjson across resets and rotates it to dbg.old.ndjson when
full. Both are pulled, oldest first. The same data is also on the web page
under Download > Debug log, which needs no USB connection.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "debug-0cf5c2.log"
REMOTES = ("dbg.old.ndjson", "dbg.ndjson")


def find_mpremote():
  found = shutil.which("mpremote")
  if found:
    return found
  sys.exit(
    "mpremote was not found.\n"
    "Activate .venv and install requirements: python -m pip install -r requirements.txt"
  )


def cat_remote(mpremote, port, name):
  # A missing file (no rotation yet) is not an error.
  try:
    return subprocess.check_output(
      [mpremote, "connect", port, "cat", ":" + name],
      stderr=subprocess.DEVNULL,
    )
  except subprocess.CalledProcessError:
    return b""


def main():
  parser = argparse.ArgumentParser(description="Pull the debug log from the board.")
  parser.add_argument("port", nargs="?", default="auto", help="Serial port (default: auto)")
  args = parser.parse_args()
  mpremote = find_mpremote()
  # mpremote interrupts the running controller to talk over the REPL.
  # Read the logs, then hard-reset so the web server comes back up.
  # If the port is busy, close Thonny first.
  data = b"".join(cat_remote(mpremote, args.port, name) for name in REMOTES)
  OUT.write_bytes(data)
  subprocess.check_call([mpremote, "connect", args.port, "reset"])
  print("Wrote %s (%d bytes); board reset so the controller restarts." % (OUT, len(data)))


if __name__ == "__main__":
  main()
