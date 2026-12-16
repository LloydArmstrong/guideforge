"""Which commit this copy of GuideForge was built from, so the editor can say what is running.

The Docker image carries no .git, so the build runs `python -m app.version <git dir>` once and keeps
the answer in app/VERSION. A checkout run straight from the repo reads its own .git instead.
"""
import sys
from pathlib import Path

HERE = Path(__file__).parent


def commit(git):
    """Short id of the commit checked out in the .git directory `git`, or None if it cannot be read."""
    try:
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: "):  # on a branch; otherwise HEAD is the commit itself (detached)
            ref = head[5:]
            loose = git / ref
            if loose.exists():
                head = loose.read_text().strip()
            else:  # after git gc, refs live in packed-refs: "<sha> <ref>"
                head = next(line.split()[0] for line in (git / "packed-refs").read_text().splitlines()
                            if line.endswith(" " + ref))
        return head[:7]
    except (OSError, StopIteration):
        return None


def _read():
    built = HERE / "VERSION"
    if built.exists():
        return built.read_text().strip()
    return commit(HERE.parent / ".git") or "unknown"


VERSION = _read()

if __name__ == "__main__":
    print(commit(Path(sys.argv[1])) or "unknown")
