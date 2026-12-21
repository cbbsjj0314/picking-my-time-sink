"""Exact generation and artifact identities shared by A8 planning and execution."""

from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from recovery import postgres_artifact, r2_publish
from recovery.rotation_collect import (
    PREFIX,
    _directory,
    _identity,
    _names,
    _read_file,
    _remote_pass,
)
from recovery.rotation_runtime import (
    HEX,
    ID,
    decode,
    fields_exact,
    integer,
    pattern,
    require,
    timestamp,
)


def file_set(names) -> str:
    names = set(names)
    dumps = [name for name in names if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,62}\.dump", name)]
    require(len(dumps) == 1 and names == {"manifest.json", dumps[0], dumps[0] + ".sha256"})
    return dumps[0]


def identity(value: list, *, directory: bool = False) -> None:
    require(isinstance(value, list) and len(value) == 6)
    for offset, item in enumerate(value):
        integer(item, -(2**63) if offset >= 4 else 0)
    require(stat.S_ISDIR(value[2]) if directory else stat.S_ISREG(value[2]))


def location(value: list) -> None:
    require(isinstance(value, list) and len(value) == 2)
    for number in value:
        integer(number, 0)


def file_bound(name: str, limits) -> int:
    if name == "manifest.json":
        return 65536
    if name.endswith(".sha256"):
        return 256
    return limits.max_dump_bytes


def validate_local(row: dict, limits) -> None:
    fields_exact(row, "identity", "files")
    identity(row["identity"], directory=True)
    require(isinstance(row["files"], dict))
    file_set(row["files"])
    for name, fingerprint in row["files"].items():
        identity(fingerprint)
        require(fingerprint[0] == row["identity"][0])
        integer(fingerprint[3], 1, file_bound(name, limits))


def remote_groups(objects: dict, limits) -> dict:
    require(isinstance(objects, dict) and len(objects) <= limits.max_objects)
    groups = {}
    for key, row in objects.items():
        fields_exact(row, "key", "size", "etag", "last_modified")
        require(key == row["key"] and key.startswith(PREFIX))
        parts = key[len(PREFIX) :].split("/")
        require(len(parts) == 2)
        name, filename = parts
        pattern(name, ID)
        require(
            filename == "manifest.json"
            or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,62}\.dump(?:\.sha256)?", filename) is not None
        )
        integer(row["size"], 1, file_bound(filename, limits))
        require(isinstance(row["etag"], str) and 0 < len(row["etag"]) <= 1024)
        require(datetime.fromisoformat(row["last_modified"]).utcoffset() == UTC.utcoffset(None))
        groups.setdefault(name, {})[filename] = row
    return groups


def validate_inventory(state: dict, limits, *, normal: bool) -> dict:
    fields_exact(state, "root", "completed", "local", "remote")
    location(state["root"])
    location(state["completed"])
    require(state["root"][0] == state["completed"][0])
    local = state["local"]
    require(isinstance(local, dict) and len(local) <= limits.max_local_entries)
    groups = remote_groups(state["remote"], limits)
    byte_count = 0
    seen_files = set()
    for name, row in local.items():
        pattern(name, ID)
        validate_local(row, limits)
        require(row["identity"][0] == state["completed"][0])
        for value in row["files"].values():
            inode = tuple(value[:2])
            require(inode not in seen_files)
            seen_files.add(inode)
            byte_count += value[3]
    require(byte_count <= limits.max_local_bytes)
    if normal:
        require(set(local) == set(groups))
        for name, files in groups.items():
            expected = local[name]["files"]
            require(set(files) == set(expected))
            require(all(row["size"] == expected[key][3] for key, row in files.items()))
    return groups


def device_inode(fd: int) -> list[int]:
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


@contextmanager
def child_directory(fd: int, name: str):
    require(name in ("completed", "staging") or ID.fullmatch(name) is not None)
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def local_row(fd: int, limits, *, single_link: bool = True) -> dict:
    before = list(_identity(os.fstat(fd)))
    children = _names(fd, min(3, limits.max_local_entries))
    file_set(children)
    files = {}
    for name in children:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(not single_link or info.st_nlink == 1)
        files[name] = list(_identity(info))
    row = {"identity": before, "files": files}
    validate_local(row, limits)
    require(before == list(_identity(os.fstat(fd))))
    return row


def current_remote(client, limits) -> dict:
    observation = _remote_pass(client, limits)
    require(observation["complete"] is True and not observation["issues"])
    objects = observation["objects"]
    remote_groups(objects, limits)
    return objects


def observe_local(root: Path, limits, *, removing: str | None = None) -> dict:
    with _directory(root) as root_fd:
        with child_directory(root_fd, "completed") as completed_fd:
            before = _identity(os.fstat(completed_fd))
            names = _names(completed_fd, limits.max_local_entries)
            local = {}
            for name in names:
                pattern(name, ID)
                if name == removing:
                    continue  # The executor checks the partially unlinked generation via its fd.
                with child_directory(completed_fd, name) as generation_fd:
                    row = local_row(generation_fd, limits)
                    require(
                        row["identity"]
                        == list(
                            _identity(os.stat(name, dir_fd=completed_fd, follow_symlinks=False))
                        )
                    )
                    local[name] = row
            try:
                with child_directory(root_fd, "staging") as staging_fd:
                    require(not _names(staging_fd, limits.max_local_entries))
            except FileNotFoundError:
                pass
            require(before == _identity(os.fstat(completed_fd)))
            require(
                device_inode(completed_fd)
                == list(_identity(os.stat("completed", dir_fd=root_fd, follow_symlinks=False))[:2])
            )
            return {
                "root": device_inode(root_fd),
                "completed": device_inode(completed_fd),
                "local": local,
            }


def observe(root: Path, reader, limits, *, normal: bool) -> dict:
    remote = current_remote(reader, limits)
    state = {**observe_local(root, limits), "remote": remote}
    validate_inventory(state, limits, normal=normal)
    return state


def manifest_identity(fd: int, name: str, row: dict) -> dict:
    fingerprint, payload = _read_file(
        fd, "manifest.json", limit=65536, remaining=[65536], retain=True
    )
    require(list(fingerprint["identity"]) == row["files"]["manifest.json"])
    manifest = decode(payload)
    require(
        manifest["generation_id"] == name and manifest["dump_filename"] == file_set(row["files"])
    )
    require(timestamp(manifest["created_at_utc"]) <= timestamp(manifest["completed_at_utc"]))
    return {
        "manifest_sha256": fingerprint["sha256"],
        "created_at_utc": manifest["created_at_utc"],
        "completed_at_utc": manifest["completed_at_utc"],
    }


def read_manifests(root: Path, state: dict, limits) -> dict:
    manifests = {}
    with _directory(root / "completed") as fd:
        require(device_inode(fd) == state["completed"])
        for name, expected in state["local"].items():
            with child_directory(fd, name) as generation_fd:
                require(local_row(generation_fd, limits) == expected)
                manifests[name] = manifest_identity(generation_fd, name, expected)
    return manifests


def newest_local(manifests: dict) -> str:
    require(bool(manifests))
    return min(
        manifests,
        key=lambda name: (-timestamp(manifests[name]["completed_at_utc"]).timestamp(), name),
    )


def hash_files(fd: int, row: dict, limits, destination: Path | None = None) -> dict:
    fingerprints = {}
    budget = [limits.max_local_bytes]
    for name, expected in sorted(row["files"].items()):
        fingerprint, _ = _read_file(
            fd,
            name,
            limit=file_bound(name, limits),
            remaining=budget,
            destination=destination / name if destination is not None else None,
        )
        require(list(fingerprint["identity"]) == expected)
        fingerprints[name] = fingerprint["sha256"]
    require(local_row(fd, limits) == row)
    return fingerprints


def verify_copy(destination: Path, reader, row: dict, remote: dict) -> None:
    require(set(row["files"]) == set(remote))
    require(all(remote[name]["size"] == value[3] for name, value in row["files"].items()))
    require(postgres_artifact.verify_generation(destination).passed is True)
    result = r2_publish.verify_remote_generation(client=reader, generation_dir=destination)
    require(result.verified is True and result.generation_id == destination.name)
    require(set(result.object_keys) == {item["key"] for item in remote.values()})


def validate_hashes(hashes: dict, filenames) -> None:
    require(isinstance(hashes, dict) and set(hashes) == set(filenames))
    for sha256 in hashes.values():
        pattern(sha256, HEX)
