"""Installed isolated managed remote CLI helper; not a public command family."""
from pathlib import Path
import sys


def main():
    if sys.argv[1:]:
        print("brain: remote helper accepts private stdin only", file=sys.stderr)
        return 2
    distribution = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(distribution / "cli"), str(distribution / "src/brain-core/scripts")]
    from _distribution import verify_distribution
    verify_distribution(distribution)
    from _remote_cli_worker import main as execute
    return execute()


if __name__ == "__main__":
    raise SystemExit(main())
