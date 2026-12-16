"""Fake runner for step mode tests. Run with sys.executable: fake_runner.py <prompt_file> [more args ignored].

The mode is the first word of the step title in the prompt file: ok, fail, ask, sleep.
  ok     write s<n>.txt in the working directory, exit 0
  fail   print boom-output, exit 3
  ask    write .asked in the working directory (the test hub answers needs-input to the next beat), exit 0
  sleep  sleep 60 s (the wrapper must kill it)
"""
import re
import sys
import time


def main():
    text = open(sys.argv[1], encoding="utf-8").read()
    found = re.search(r"Do only step S(\d+): (\S+)", text)
    n, mode = found.group(1), found.group(2)
    if mode == "ok":
        with open(f"s{n}.txt", "w", encoding="utf-8") as fh:
            fh.write("done\n")
        print(f"step {n} done")
        return 0
    if mode == "fail":
        print("boom-output " + "x" * 3000 + " END-OF-OUTPUT")
        return 3
    if mode == "ask":
        with open(".asked", "w", encoding="utf-8") as fh:
            fh.write("q\n")
        print("asked")
        return 0
    if mode == "sleep":
        time.sleep(60)
        return 0
    return 9


if __name__ == "__main__":
    sys.exit(main())
