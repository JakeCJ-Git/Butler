"""Back up the family's data (butler.db and vault/) while the butler runs, check it, and put it back."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import zlib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .admin import _ensure_utf8_streams, resolve_db_path

# restic's own example policy (--keep-daily 7 --keep-weekly 5), and like restic the two rules add up
# https://restic.readthedocs.io/en/stable/060_forget.html
KEEP_DAILY = 7
KEEP_WEEKLY = 5

_NAME = re.compile(r"butler-(\d{8})-(\d{6})\.tar\.gz")
_DAMAGED = (tarfile.TarError, OSError, EOFError, zlib.error, sqlite3.Error)


def make_backup(data_dir: str | Path, out_dir: str | Path, now: datetime) -> Path:
    data_dir, out_dir = Path(data_dir), Path(out_dir)
    db = data_dir / "butler.db"
    if not db.is_file():
        raise FileNotFoundError(f"没有数据库：{db}")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        snapshot = Path(tmp) / "butler.db"
        # SQLite's backup API reads a consistent copy, write-ahead log included, while others write
        # https://sqlite.org/backup.html
        source, copy = sqlite3.connect(db), sqlite3.connect(snapshot)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()
        out_dir.mkdir(parents=True, exist_ok=True)
        handle, part_name = tempfile.mkstemp(dir=out_dir, suffix=".part")  # readable by its owner only
        os.close(handle)
        part = Path(part_name)
        try:
            with tarfile.open(part, "w:gz") as tar:
                tar.add(snapshot, "butler.db")
                for path in sorted((data_dir / "vault").rglob("*")):
                    if path.is_file() and not path.is_symlink():
                        try:
                            tar.add(path, path.relative_to(data_dir).as_posix())
                        except FileNotFoundError:  # a half-written file renamed meanwhile; the check names what lacks
                            pass
            archive = out_dir / f"butler-{now:%Y%m%d-%H%M%S}.tar.gz"
            os.replace(part, archive)
        finally:
            part.unlink(missing_ok=True)
    return archive


def _unpack(archive: Path, into: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        wanted = [m for m in tar.getmembers() if m.name == "butler.db" or m.name.startswith("vault/")]
        # the data filter refuses paths and links that lead outside
        tar.extractall(into, members=wanted, filter="data")


def _problems(folder: Path) -> list[str]:
    db = folder / "butler.db"
    if not db.is_file():
        return ["备份里没有数据库 butler.db。"]
    conn = sqlite3.connect(db)
    try:
        found = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
        if found != ["ok"]:
            return [f"数据库坏了：{'；'.join(found[:5])}"]
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vault_documents'").fetchone():
            return []
        out = []
        for doc_id, stored, sha256 in conn.execute("SELECT doc_id, stored_name, sha256 FROM vault_documents WHERE deleted = 0"):
            paper = folder / "vault" / Path(stored).name
            if not paper.is_file():
                out.append(f"文件不见了：{doc_id}")
            elif hashlib.sha256(paper.read_bytes()).hexdigest() != sha256:
                out.append(f"文件内容变了：{doc_id}")
        return out
    finally:
        conn.close()


def check_backup(archive: str | Path) -> list[str]:
    """Problems found; empty when the backup is good."""
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _unpack(Path(archive), Path(tmp))
            return _problems(Path(tmp))
    except _DAMAGED as exc:
        return [f"备份打不开或已损坏（{type(exc).__name__}）。"]


def restore_backup(archive: str | Path, data_dir: str | Path) -> None:
    data_dir = Path(data_dir)
    # an old write-ahead log left there would be replayed into the restored database
    for name in ("butler.db", "butler.db-wal"):
        if (data_dir / name).exists():
            raise FileExistsError(f"这里已经有数据了，不会覆盖：{data_dir / name}")
    data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=data_dir, ignore_cleanup_errors=True) as tmp:
        staged = Path(tmp)
        _unpack(Path(archive), staged)
        if not (staged / "butler.db").is_file():
            raise FileNotFoundError("备份里没有数据库 butler.db。")
        for path in sorted((staged / "vault").rglob("*")):
            if path.is_file():
                target = data_dir / path.relative_to(staged)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(path, target)
        os.replace(staged / "butler.db", data_dir / "butler.db")  # last: without it nothing counts as restored


def _backups(out_dir: Path) -> list[tuple[str, Path]]:
    """Newest first. Other files in the folder are none of ours."""
    found = [(m[1] + m[2], path) for path in out_dir.glob("butler-*.tar.gz") if (m := _NAME.fullmatch(path.name))]
    return sorted(found, reverse=True)


def prune_backups(out_dir: str | Path, keep_daily: int = KEEP_DAILY, keep_weekly: int = KEEP_WEEKLY) -> list[Path]:
    backups = _backups(Path(out_dir))
    keep: set[Path] = set()
    for count, period in ((keep_daily, lambda day: day), (keep_weekly, lambda day: day.isocalendar()[:2])):
        seen: set[object] = set()
        for stamp, path in backups:
            key = period(datetime.strptime(stamp[:8], "%Y%m%d").date())
            if key not in seen and len(seen) < count:
                seen.add(key)
                keep.add(path)
    gone = [path for _, path in backups if path not in keep]
    for path in gone:
        path.unlink()
    return gone


_USAGE = (
    "用法：\n"
    "  python -m butler.backup make [--data 数据文件夹] [--out 备份文件夹]    做一份备份并检查\n"
    "  python -m butler.backup check [备份文件] [--out 备份文件夹]           检查备份（不写文件名就查最新的）\n"
    "  python -m butler.backup restore <备份文件> <空的数据文件夹>           从备份恢复"
)


def _option(args: list[str], name: str) -> str:
    if name not in args:
        return ""
    at = args.index(name)
    if at + 1 >= len(args):
        raise ValueError(f"参数 {name} 后面需要填写文件夹。")
    value = args[at + 1]
    del args[at : at + 2]
    return value


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_utf8_streams()
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        data_dir = Path(_option(args, "--data") or resolve_db_path().parent)
        out_dir = Path(_option(args, "--out") or os.environ.get("BUTLER_BACKUP_DIR") or data_dir / "backups")
        command = args[0] if args else ""
        if command == "make" and len(args) == 1:
            archive = make_backup(data_dir, out_dir, datetime.now(ZoneInfo("Asia/Kuala_Lumpur")))
            print(f"备份做好了：{archive}")
            problems = check_backup(archive)
            if not problems:  # a bad new backup must not push out a good old one
                for old in prune_backups(out_dir):
                    print(f"删掉旧备份：{old.name}")
        elif command == "check" and len(args) <= 2:
            newest = _backups(out_dir)
            if len(args) == 1 and not newest:
                print(f"这里还没有备份：{out_dir}")
                return 1
            archive = Path(args[1]) if len(args) == 2 else newest[0][1]
            problems = check_backup(archive)
        elif command == "restore" and len(args) == 3:
            archive = Path(args[1])
            restore_backup(archive, args[2])
            print(f"已经恢复到：{args[2]}")
            problems = check_backup(archive)
        else:
            print(_USAGE)
            return 2
    except FileExistsError as exc:
        print(str(exc))
        return 1
    except (ValueError, *_DAMAGED) as exc:
        print(f"没有办成：{exc}")
        return 1
    if problems:
        print(f"这份备份有问题：{archive.name}")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"检查通过：{archive.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
