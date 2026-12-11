"""Sample total allocated disk of the project + compactor working files."""
import os
import sys
import time


def allocated(path):
    """Sum st_blocks (real allocation) over the file and its work dir."""
    total = 0

    def visit(p):
        nonlocal total
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return
        total += st.st_blocks * 512
        if os.path.isdir(p):
            try:
                names = os.listdir(p)
            except FileNotFoundError:
                return
            for name in names:
                visit(os.path.join(p, name))

    visit(path)
    workdir = path + ".compactor"
    if os.path.isdir(workdir):
        visit(workdir)
    return total


def main():
    path = sys.argv[1]
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 0.02
    peak = 0
    while True:
        try:
            value = allocated(path)
            if value > peak:
                peak = value
                # emit so the parent can observe progress if wanted
                print(peak, flush=True)
        except FileNotFoundError:
            pass
        time.sleep(interval)


if __name__ == "__main__":
    main()
