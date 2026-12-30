"""Keep only the active WeChat bridge release and one previous release."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

KEEP_RELEASES = 2


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def prune_old_releases(
    releases_dir: Path,
    current_link: Path,
    *,
    keep: int = KEEP_RELEASES,
) -> list[Path]:
    if keep < 1:
        raise ValueError("keep must be at least 1")
    if not releases_dir.is_dir():
        return []
    active = _resolved(current_link) if current_link.exists() or current_link.is_symlink() else None
    releases = [path for path in releases_dir.iterdir() if path.is_dir() and not path.is_symlink()]
    if not releases:
        return []

    def sort_key(path: Path) -> tuple[float, str]:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (mtime, path.name)

    newest_first = sorted(releases, key=sort_key, reverse=True)
    retained: list[Path] = []
    if active is not None:
        for path in newest_first:
            if _resolved(path) == active:
                retained.append(path)
                break
    for path in newest_first:
        if len(retained) >= keep:
            break
        if path in retained:
            continue
        retained.append(path)

    retained_resolved = {_resolved(path) for path in retained}
    deleted: list[Path] = []
    for path in newest_first:
        resolved = _resolved(path)
        if resolved in retained_resolved:
            continue
        if active is not None and resolved == active:
            continue
        shutil.rmtree(path)
        deleted.append(path)
    return deleted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--releases-dir", required=True)
    parser.add_argument("--current-link", required=True)
    parser.add_argument("--keep", type=int, default=KEEP_RELEASES)
    args = parser.parse_args(argv)
    deleted = prune_old_releases(
        Path(args.releases_dir),
        Path(args.current_link),
        keep=args.keep,
    )
    print(f"pruned_releases={len(deleted)}")
    print(f"kept_releases={args.keep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
