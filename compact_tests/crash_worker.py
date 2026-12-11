"""Crash recovery worker: run one compaction and kill itself at a hook."""
import os
import sys

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/src")

from compact import open_project

PATH = os.environ["CRASH_PATH"]
CRASH_POINT = os.environ.get("CRASH_POINT", "")
CRASH_INDEX = int(os.environ.get("CRASH_INDEX", "20"))


def main():
    project = open_project(PATH)

    def hook(point, index):
        if point == CRASH_POINT:
            if point == "sector" and index != CRASH_INDEX:
                return
            # hard kill, mimicking SIGKILL / power loss: no cleanup runs
            os._exit(137)

    project.compact(crash_hook=hook)
    project.close()


if __name__ == "__main__":
    main()
