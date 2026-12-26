"""Linux filesystem primitives shared by the removal and save services."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat


class Refusal(Exception):
    """The operation failed a safety check."""


DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


@contextmanager
def directory(path, *, create=False):
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise Refusal(f"Expected an absolute normalised directory: {path}")
    fd = os.open("/", DIRECTORY)
    try:
        for part in path.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise Refusal("Linux mount identity is unavailable.")


def mount_table():
    result = {}
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
        for line in stream:
            fields = line.split()
            path = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), fields[4]))
            result[path] = fields[fields.index("-", 6) + 1]
    return result


def mounts():
    return set(mount_table())


def no_mounts(path, mounted):
    if any(point == path or path in point.parents for point in mounted):
        raise Refusal(f"An unexpected mount point is at or beneath {path}")


def check_private(fd, path):
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise Refusal(f"Expected a private directory owned by the current user: {path}")


def private_path(path):
    with directory(path, create=True) as fd:
        check_private(fd, path)
    return path


def verify_tree(fd, expected_mount):
    """Verify all directories before mutation. Never descend across mounts."""
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, DIRECTORY, dir_fd=fd)
            try:
                if mount_id(child) != expected_mount:
                    raise Refusal(f"Unexpected nested mount at {name}")
                verify_tree(child, expected_mount)
            finally:
                os.close(child)
        elif not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            raise Refusal(f"Unexpected special file at {name}")


def erase_tree(fd, expected_mount):
    """Mutate only pinned directories, rechecking mount IDs on descent."""
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, DIRECTORY, dir_fd=fd)
            try:
                if mount_id(child) != expected_mount:
                    raise Refusal(f"Unexpected nested mount at {name}")
                erase_tree(child, expected_mount)
                assert_entry(fd, name, os.fstat(child))
                os.rmdir(name, dir_fd=fd)
            finally:
                os.close(child)
        elif stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            assert_entry(fd, name, st)
            os.unlink(name, dir_fd=fd)
        else:
            raise Refusal(f"Unexpected special file at {name}")


def inode(st):
    return st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode)


def assert_entry(fd, name, expected):
    if inode(os.stat(name, dir_fd=fd, follow_symlinks=False)) != inode(expected):
        raise Refusal(f"Filesystem entry changed: {name}")
