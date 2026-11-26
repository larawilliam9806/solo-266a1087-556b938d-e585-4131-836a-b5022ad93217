"""Layer merging and directory export engine.

The engine only depends on the Python standard library so that it can be used
from the CLI and tests without FastAPI installed.

Model
-----
Every regular tar member creates a fresh immutable :class:`Node` (its bytes
stay inside the original layer tar and are read lazily through a
:class:`Blob`).  A hard link binds its path to the *same* Node that is
currently bound to its link target.  Replacing a path with a new regular file
therefore creates a new Node while older hard links keep pointing at the Node
they were created against -- this is exactly the "hard link keeps the content
from creation time" rule.

White-out files (``.wh.<name>``) and ``.wh..wh..opq`` markers only remove
entries originating from *lower* layers.  Entries contributed by the layer
currently being processed always survive, regardless of tar member order.
"""

from __future__ import annotations

import io
import os
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Sequence, Tuple

WHITEOUT_PREFIX = ".wh."
OPAQUE_BASENAME = ".wh..wh..opq"

# GNU tar white-out entry type (tarfile exposes no named constant for it).
# Rollback layers emit real white-out typed members so that unpackers remove
# the target before subsequent members are applied.
WHITEOUT_TYPE = b"w"

# PAX / SCHILY xattr variants used by some tools to mark opaque directories.
OPAQUE_XATTR_KEYS = (
    "SCHILY.xattr.user.overlay.opaque",
    "user.overlay.opaque",
)

DEFAULT_DIR_MODE = 0o755
DEFAULT_FILE_MODE = 0o644


class ExtractionError(Exception):
    """Base class for domain errors."""


class InvalidLayer(ExtractionError):
    """An uploaded layer is not a readable tar archive."""


class DirectoryNotFound(ExtractionError):
    """Requested directory does not exist in the merged rootfs."""

    def __init__(self, path: str):
        self.path = path
        super().__init__(f"directory not found in merged image: {path or '/'}")


class NotADirectory(ExtractionError):
    """Requested path exists but is not a directory."""

    def __init__(self, path: str):
        self.path = path
        super().__init__(f"path is not a directory: {path or '/'}")


# ---------------------------------------------------------------------------
# Path helpers (virtual, root relative POSIX paths)
# ---------------------------------------------------------------------------

def normalize_path(name: Optional[str]) -> str:
    """Normalize a tar member / request path to a root-relative POSIX path.

    Leading ``/`` and ``./`` are dropped, ``.`` segments removed and ``..``
    segments pop the previous component (never escaping the virtual root).
    Backslashes are *not* separators: in tar names they are valid filename
    characters on Linux.
    """
    if not name:
        return ""
    text = str(name)
    parts: List[str] = []
    for seg in text.split("/"):
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            if parts:
                parts.pop()
            # leading '..' is simply dropped -- everything is virtual
            continue
        parts.append(seg)
    return "/".join(parts)


def parent_path(path: str) -> str:
    if "/" in path:
        return path.rsplit("/", 1)[0]
    return ""


def base_name(path: str) -> str:
    if "/" in path:
        return path.rsplit("/", 1)[1]
    return path


def join_path(parent: str, name: str) -> str:
    if not parent:
        return name
    if not name:
        return parent
    return f"{parent}/{name}"


def is_within(path: str, directory: str) -> bool:
    if not directory:
        return True
    return path == directory or path.startswith(directory + "/")


# ---------------------------------------------------------------------------
# Blob access
# ---------------------------------------------------------------------------

class _LimitedReader:
    """Binary reader exposing at most ``limit`` bytes of another file object."""

    def __init__(self, raw: BinaryIO, limit: int, close_raw: bool = True):
        self._raw = raw
        self._remaining = max(0, int(limit))
        self._close_raw = close_raw

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self._remaining
        size = min(size, self._remaining)
        chunk = self._raw.read(size)
        if not chunk:
            self._remaining = 0
            return b""
        self._remaining -= len(chunk)
        return chunk

    def close(self) -> None:
        if self._close_raw:
            try:
                self._raw.close()
            except Exception:
                pass

    def readable(self) -> bool:  # pragma: no cover - tarfile capability check
        return True


@dataclass
class Blob:
    """Reference to immutable regular-file bytes.

    Exactly one source is used:

    * ``data`` for in-memory bytes,
    * ``layer_path`` + ``offset`` for zero-copy lazy reads out of an
      uncompressed layer tar,
    * ``spool_path`` for bytes spooled out of a compressed layer.
    """

    size: int
    data: Optional[bytes] = None
    layer_path: Optional[str] = None
    offset: Optional[int] = None
    spool_path: Optional[str] = None

    def open_reader(self) -> BinaryIO:
        if self.data is not None:
            return io.BytesIO(self.data)
        if self.spool_path is not None:
            raw = open(self.spool_path, "rb")
            return _LimitedReader(raw, self.size)
        raw = open(self.layer_path or "", "rb")
        if self.offset:
            raw.seek(self.offset)
        return _LimitedReader(raw, self.size)

    def read_bytes(self) -> bytes:
        reader = self.open_reader()
        try:
            chunks: List[bytes] = []
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            reader.close()


# ---------------------------------------------------------------------------
# Merged model
# ---------------------------------------------------------------------------

@dataclass
class Node:
    """An immutable file/inode version.

    Several :class:`Entry` paths may reference the same Node -- that is the
    hard-link cluster.

    ``origin`` identifies the tar member that first created the node's bytes
    as ``(layer_id, header_offset, data_offset, size, member_path)``, where
    ``layer_id`` defaults to the layer's position in the ordered stack.  It is
    stable across independent merges of the same ordered inputs, which lets
    the rollback logic decide whether a path in the *current* image still
    points at the very same inode it had in the *old* (truncated) image.
    """

    id: int
    blob: Blob
    size: int = 0
    mode: int = DEFAULT_FILE_MODE
    mtime: int = 0
    uid: int = 0
    gid: int = 0
    uname: str = ""
    gname: str = ""
    origin: Optional[tuple] = None


@dataclass
class Entry:
    path: str
    kind: str  # dir | file | symlink | char | block | fifo | hardlink-pending
    layer: int
    node: Optional[Node] = None
    via_hardlink: bool = False
    target: Optional[str] = None
    mode: int = DEFAULT_FILE_MODE
    mtime: int = 0
    uid: int = 0
    gid: int = 0
    uname: str = ""
    gname: str = ""
    devmajor: int = 0
    devminor: int = 0


@dataclass
class MergedLayers:
    entries: Dict[str, Entry] = field(default_factory=dict)
    nodes: List[Node] = field(default_factory=list)
    layer_count: int = 0
    temp_dirs: List[str] = field(default_factory=list)

    def new_node(self, blob: Blob, **meta) -> Node:
        node = Node(id=len(self.nodes), blob=blob, **meta)
        self.nodes.append(node)
        return node

    def close(self) -> None:
        import shutil

        for d in self.temp_dirs:
            shutil.rmtree(d, ignore_errors=True)
        self.temp_dirs.clear()


# ---------------------------------------------------------------------------
# Layer processing
# ---------------------------------------------------------------------------

_COMPRESSED_MAGIC = (
    b"\x1f\x8b",          # gzip
    b"BZh",               # bzip2
    b"\xfd7zXZ\x00",      # xz
    b"\x28\xb5\x2f\xfd",  # zstd
)


def _is_plain_tar(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            magic = fh.read(6)
    except OSError:
        return False
    return not any(magic.startswith(sig) for sig in _COMPRESSED_MAGIC)


def _spool_member_bytes(
    model: MergedLayers,
    ti: tarfile.TarInfo,
    tf: tarfile.TarFile,
) -> Blob:
    """Read a member out of a (possibly compressed) stream into a temp blob."""
    import tempfile

    if not model.temp_dirs:
        model.temp_dirs.append(tempfile.mkdtemp(prefix="layer-blobs-"))
    fd, spool = tempfile.mkstemp(prefix="blob-", dir=model.temp_dirs[0])
    try:
        src = tf.extractfile(ti)
        with os.fdopen(fd, "wb") as dst:
            if src is not None:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
    except Exception:
        try:
            os.unlink(spool)
        except OSError:
            pass
        raise
    return Blob(size=ti.size, spool_path=spool)


def _blob_for_regular(
    model: MergedLayers,
    ti: tarfile.TarInfo,
    layer_path: Path,
    plain: bool,
    tf: tarfile.TarFile,
) -> Blob:
    if ti.size == 0:
        return Blob(size=0, data=b"")
    if plain and ti.offset_data:
        return Blob(
            size=ti.size,
            layer_path=str(layer_path),
            offset=ti.offset_data,
        )
    return _spool_member_bytes(model, ti, tf)


def _meta_kwargs(ti: tarfile.TarInfo, default_mode: int) -> dict:
    return dict(
        mode=(ti.mode & 0o7777) if ti.mode else default_mode,
        mtime=int(ti.mtime or 0),
        uid=int(ti.uid or 0),
        gid=int(ti.gid or 0),
        uname=ti.uname or "",
        gname=ti.gname or "",
    )


def _synthetic_dir(layer: int) -> Entry:
    return Entry(path="", kind="dir", layer=layer, mode=DEFAULT_DIR_MODE)


def _ensure_parent_dirs(model: MergedLayers, path: str, layer: int) -> None:
    parts = path.split("/")
    for i in range(1, len(parts)):
        d = "/".join(parts[:i])
        existing = model.entries.get(d)
        if existing is None:
            e = _synthetic_dir(layer)
            e.path = d
            model.entries[d] = e
        # If an existing non-directory sits here, real image layers would be
        # invalid; leave it untouched rather than destroying data.


def _apply_whiteout(model: MergedLayers, target: str, layer: int) -> None:
    """Remove lower-layer entries at ``target`` (recursively).

    Entries contributed by the current layer (``entry.layer == layer``) are
    protected: markers mask only *lower* content.
    """
    if not target:
        return
    for key in list(model.entries.keys()):
        if key == target or key.startswith(target + "/"):
            if model.entries[key].layer < layer:
                del model.entries[key]


def _apply_opaque(model: MergedLayers, directory: str, layer: int) -> None:
    """Hide every lower-layer entry below ``directory``."""
    if directory:
        prefix = directory + "/"
        for key in list(model.entries.keys()):
            if key.startswith(prefix) and model.entries[key].layer < layer:
                del model.entries[key]
        existing = model.entries.get(directory)
        if existing is None or existing.kind != "dir":
            e = _synthetic_dir(layer)
            e.path = directory
            model.entries[directory] = e
        else:
            # This layer owns/touches the directory.
            existing.layer = layer
    else:
        # Opaque root: wipe all lower entries.
        for key in list(model.entries.keys()):
            if model.entries[key].layer < layer:
                del model.entries[key]


def _has_opaque_xattr(ti: tarfile.TarInfo) -> bool:
    headers = getattr(ti, "pax_headers", None) or {}
    for key in OPAQUE_XATTR_KEYS:
        value = headers.get(key)
        if value is not None and str(value).strip().lower() in ("y", "1", "true"):
            return True
    return False


def _resolve_hardlink(
    model: MergedLayers,
    raw_target: Optional[str],
    member_path: str,
) -> Tuple[Optional[Node], Optional[str]]:
    candidates: List[str] = []
    root_relative = normalize_path(raw_target)
    if root_relative:
        candidates.append(root_relative)
    # Some tools may store the target relative to the member's directory.
    relative = normalize_path(join_path(parent_path(member_path), raw_target or ""))
    if relative and relative not in candidates:
        candidates.append(relative)

    for candidate in candidates:
        entry = model.entries.get(candidate)
        if entry is not None and entry.kind == "file" and entry.node is not None:
            return entry.node, candidate
    return None, (candidates[0] if candidates else None)


def _process_layer(
    model: MergedLayers,
    index: int,
    layer_path: Path,
    layer_id: Optional[object] = None,
) -> None:
    if not layer_path.exists():
        raise InvalidLayer(f"layer file missing: {layer_path}")

    # Stable identity of this layer across independent merges.  Defaulting to
    # the stack position means the same ordered inputs always produce the same
    # node origins even when the files live at different filesystem paths.
    if layer_id is None:
        layer_id = index

    plain = _is_plain_tar(layer_path)
    try:
        tf = tarfile.open(str(layer_path), mode="r:*")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise InvalidLayer(f"cannot open layer tar {layer_path.name}: {exc}") from exc

    with tf:
        try:
            iterator = iter(tf)
            for ti in iterator:
                path = normalize_path(ti.name)
                if not path:
                    continue

                base = base_name(path)

                # ---- Explicit white-out typed members (GNU 'w') ----------
                if getattr(ti, "type", None) == WHITEOUT_TYPE:
                    _ensure_parent_dirs(model, path, index)
                    if base == OPAQUE_BASENAME:
                        _apply_opaque(model, parent_path(path), index)
                    else:
                        deleted = base[len(WHITEOUT_PREFIX):] if base.startswith(
                            WHITEOUT_PREFIX
                        ) else base
                        _apply_whiteout(
                            model,
                            normalize_path(join_path(parent_path(path), deleted)),
                            index,
                        )
                    continue

                # ---- OCI / AUFS white-out markers -----------------------
                if base == OPAQUE_BASENAME:
                    _ensure_parent_dirs(model, path, index)
                    _apply_opaque(model, parent_path(path), index)
                    continue

                if base.startswith(WHITEOUT_PREFIX):
                    deleted_name = base[len(WHITEOUT_PREFIX):]
                    if deleted_name == OPAQUE_BASENAME:
                        _ensure_parent_dirs(model, path, index)
                        _apply_opaque(model, parent_path(path), index)
                        continue
                    target = normalize_path(
                        join_path(parent_path(path), deleted_name)
                    )
                    # The marker's parent directory exists in this layer.
                    _ensure_parent_dirs(model, path, index)
                    _apply_whiteout(model, target, index)
                    continue

                _ensure_parent_dirs(model, path, index)

                # ---- Directories ---------------------------------------
                if ti.isdir():
                    meta = _meta_kwargs(ti, DEFAULT_DIR_MODE)
                    model.entries[path] = Entry(
                        path=path,
                        kind="dir",
                        layer=index,
                        **meta,
                    )
                    if _has_opaque_xattr(ti):
                        _apply_opaque(model, path, index)
                    continue

                # ---- Regular files -------------------------------------
                if ti.isreg():
                    blob = _blob_for_regular(model, ti, layer_path, plain, tf)
                    meta = _meta_kwargs(ti, DEFAULT_FILE_MODE)
                    # Stable identity of the source member across separate
                    # merges of the same ordered layer files: stack position +
                    # in-tar offsets (+ name/size to guard collisions).
                    origin = (
                        layer_id,
                        int(getattr(ti, "offset", 0) or 0),
                        int(getattr(ti, "offset_data", 0) or 0),
                        int(ti.size or 0),
                        path,
                    )
                    node = model.new_node(
                        blob=blob,
                        size=int(ti.size),
                        origin=origin,
                        **meta,
                    )
                    model.entries[path] = Entry(
                        path=path,
                        kind="file",
                        layer=index,
                        node=node,
                        via_hardlink=False,
                        **meta,
                    )
                    continue

                # ---- Hard links ----------------------------------------
                if ti.islnk():
                    node, resolved = _resolve_hardlink(model, ti.linkname, path)
                    meta = _meta_kwargs(ti, DEFAULT_FILE_MODE)
                    if node is not None:
                        model.entries[path] = Entry(
                            path=path,
                            kind="file",
                            layer=index,
                            node=node,
                            via_hardlink=True,
                            target=resolved,
                            **meta,
                        )
                    else:
                        # Out-of-spec ordering (target not seen yet). Keep
                        # the raw link and try again during finalization.
                        model.entries[path] = Entry(
                            path=path,
                            kind="hardlink-pending",
                            layer=index,
                            via_hardlink=True,
                            target=ti.linkname,
                            **meta,
                        )
                    continue

                # ---- Symbolic links ------------------------------------
                if ti.issym():
                    meta = _meta_kwargs(ti, DEFAULT_FILE_MODE)
                    model.entries[path] = Entry(
                        path=path,
                        kind="symlink",
                        layer=index,
                        target=ti.linkname or "",
                        **meta,
                    )
                    continue

                # ---- Device nodes / fifos (preserve best effort) --------
                if ti.ischr() or ti.isblk():
                    meta = _meta_kwargs(ti, DEFAULT_FILE_MODE)
                    model.entries[path] = Entry(
                        path=path,
                        kind="char" if ti.ischr() else "block",
                        layer=index,
                        devmajor=int(ti.devmajor or 0),
                        devminor=int(ti.devminor or 0),
                        **meta,
                    )
                    continue

                if ti.isfifo():
                    meta = _meta_kwargs(ti, DEFAULT_FILE_MODE)
                    model.entries[path] = Entry(
                        path=path,
                        kind="fifo",
                        layer=index,
                        **meta,
                    )
                    continue

                # Anything else (e.g. sparse/unknown) is ignored.
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise InvalidLayer(
                f"error while reading layer {layer_path.name}: {exc}"
            ) from exc


def _finalize(model: MergedLayers) -> None:
    # Resolve hard links whose target had not appeared yet when scanned.
    for path, entry in list(model.entries.items()):
        if entry.kind != "hardlink-pending":
            continue
        node, resolved = _resolve_hardlink(model, entry.target, path)
        if node is not None:
            entry.kind = "file"
            entry.node = node
            entry.target = resolved
        # otherwise stays dangling; export emits a best-effort link member.

    # Rebuild any directory ancestors missing after white-out sweeps.
    for path in list(model.entries.keys()):
        _ensure_parent_dirs(model, path, model.entries[path].layer)


def merge_layers(
    layer_paths: Sequence[str | os.PathLike[str]],
    layer_ids: Optional[Sequence[object]] = None,
) -> MergedLayers:
    """Merge ordered uncompressed layer tars (bottom first, top last).

    ``layer_ids`` optionally overrides the identity used for node origins; by
    default the layer's position in the stack is used, so two merges of the
    same ordered inputs yield comparable node identities regardless of where
    the tar files happen to live on disk.
    """
    model = MergedLayers(layer_count=len(layer_paths))
    for index, raw_path in enumerate(layer_paths):
        layer_id = layer_ids[index] if layer_ids is not None else None
        _process_layer(model, index, Path(raw_path), layer_id=layer_id)
    _finalize(model)
    return model


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

LAYOUT_BASENAME = "basename"
LAYOUT_RELATIVE = "relative"
LAYOUT_FULL = "full"
VALID_LAYOUTS = (LAYOUT_BASENAME, LAYOUT_RELATIVE, LAYOUT_FULL)

_LAYOUT_ALIASES = {
    "basename": LAYOUT_BASENAME,
    "base": LAYOUT_BASENAME,
    "dir": LAYOUT_BASENAME,
    "directory": LAYOUT_BASENAME,
    "top": LAYOUT_BASENAME,
    "name": LAYOUT_BASENAME,
    "docker": LAYOUT_BASENAME,
    LAYOUT_BASENAME: LAYOUT_BASENAME,
    "relative": LAYOUT_RELATIVE,
    "rel": LAYOUT_RELATIVE,
    "contents": LAYOUT_RELATIVE,
    "content": LAYOUT_RELATIVE,
    "flat": LAYOUT_RELATIVE,
    "subtree": LAYOUT_RELATIVE,
    "dot": LAYOUT_RELATIVE,
    ".": LAYOUT_RELATIVE,
    LAYOUT_RELATIVE: LAYOUT_RELATIVE,
    "full": LAYOUT_FULL,
    "absolute": LAYOUT_FULL,
    "root": LAYOUT_FULL,
    "container": LAYOUT_FULL,
    "fq": LAYOUT_FULL,
    "fqn": LAYOUT_FULL,
    "fullpath": LAYOUT_FULL,
    LAYOUT_FULL: LAYOUT_FULL,
}


def parse_layout(value: Optional[str], default: str = LAYOUT_BASENAME) -> str:
    if value is None or str(value).strip() == "":
        return default
    key = str(value).strip().lower().replace("-", "_")
    if key in _LAYOUT_ALIASES:
        return _LAYOUT_ALIASES[key]
    # Loose match that ignores '_' and '-' differences (e.g. "full-path").
    loose = key.replace("_", "")
    for alias, canonical in _LAYOUT_ALIASES.items():
        if alias.replace("_", "").replace("-", "") == loose:
            return canonical
    # Unknown value: fall back to the default rather than failing.
    return default


def default_archive_name(target: str, compressed: bool = False) -> str:
    base = base_name(target) if target else "rootfs"
    if not base:
        base = "rootfs"
    return f"{base}.tar.gz" if compressed else f"{base}.tar"


def _arcname(path: str, target: str, layout: str) -> str:
    if layout == LAYOUT_FULL or not target:
        return path

    if path == target:
        if layout == LAYOUT_BASENAME:
            return base_name(target) or "."
        return "."  # relative layout: archive root

    rel = path[len(target) + 1:] if path.startswith(target + "/") else path

    if layout == LAYOUT_RELATIVE:
        return rel

    top = base_name(target)
    return f"{top}/{rel}" if top else rel


def _build_arc_map(
    paths: Sequence[str], target: str, layout: str
) -> Dict[str, str]:
    return {p: _arcname(p, target, layout) for p in paths}


def _tarinfo_from_entry(arcname: str, entry: Entry) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name=arcname)
    ti.mtime = int(entry.mtime or 0)
    ti.uid = entry.uid
    ti.gid = entry.gid
    ti.uname = entry.uname or ""
    ti.gname = entry.gname or ""
    ti.mode = entry.mode or DEFAULT_FILE_MODE
    return ti


def _select_primaries(
    model: MergedLayers, file_paths: Sequence[str]
) -> Dict[int, str]:
    """Choose one current path per Node cluster to carry the bytes."""
    clusters: Dict[int, List[str]] = {}
    for p in file_paths:
        node = model.entries[p].node
        if node is None:
            continue
        clusters.setdefault(node.id, []).append(p)

    primary: Dict[int, str] = {}
    for node_id, paths in clusters.items():
        non_links = sorted(p for p in paths if not model.entries[p].via_hardlink)
        if non_links:
            primary[node_id] = non_links[0]
        else:
            primary[node_id] = sorted(paths)[0]
    return primary


def resolve_target(model: MergedLayers, directory: Optional[str]) -> str:
    target = normalize_path(directory)
    if target:
        entry = model.entries.get(target)
        if entry is None:
            raise DirectoryNotFound(target)
        if entry.kind != "dir":
            raise NotADirectory(target)
    return target


def write_directory_tar(
    model: MergedLayers,
    directory: Optional[str],
    output: BinaryIO,
    layout: str = LAYOUT_BASENAME,
) -> dict:
    """Write the visible contents of ``directory`` as a tar stream.

    Returns a small stats dict.
    """
    target = resolve_target(model, directory)
    layout = parse_layout(layout)

    paths = sorted(
        p
        for p, entry in model.entries.items()
        if is_within(p, target)
    )

    # Make sure the requested directory itself is represented.
    if target and target not in model.entries:
        e = _synthetic_dir(model.layer_count)
        e.path = target
        model.entries[target] = e
        paths = sorted(set(paths) | {target})

    arc = _build_arc_map(paths, target, layout)

    file_paths = [
        p for p in paths if model.entries[p].kind == "file"
        and model.entries[p].node is not None
    ]
    primary = _select_primaries(model, file_paths)
    arc_primary = {nid: arc[p] for nid, p in primary.items()}

    written = 0
    hardlinks = 0
    inlined = 0

    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as tar:
        # 1) directories first (stable extraction)
        for p in paths:
            entry = model.entries[p]
            if entry.kind != "dir":
                continue
            name = arc[p]
            if name in ("", None):
                continue
            ti = _tarinfo_from_entry(name, entry)
            ti.type = tarfile.DIRTYPE
            ti.mode = entry.mode or DEFAULT_DIR_MODE
            tar.addfile(ti)
            written += 1

        # 2) byte-carrying regular files, symlinks and special nodes
        deferred_hardlinks: List[Tuple[str, Entry, str, str]] = []

        for p in paths:
            entry = model.entries[p]
            name = arc[p]
            if not name or name == ".":
                # '.' root is emitted as directory above; skip same name here.
                if name == "." and entry.kind == "dir":
                    continue

            if entry.kind == "file" and entry.node is not None:
                nid = entry.node.id
                if primary.get(nid) == p:
                    node = entry.node
                    ti = _tarinfo_from_entry(name, entry)
                    ti.type = tarfile.REGTYPE
                    ti.size = node.size
                    # Prefer the Node's original metadata for the inode.
                    ti.mode = node.mode or ti.mode
                    ti.mtime = node.mtime or ti.mtime
                    ti.uid = node.uid
                    ti.gid = node.gid
                    ti.uname = node.uname
                    ti.gname = node.gname
                    tar.addfile(ti, node.blob.open_reader())
                    inlined += 1
                    written += 1
                else:
                    target_arc = arc_primary[nid]
                    deferred_hardlinks.append((name, entry, target_arc, p))
                continue

            if entry.kind == "hardlink-pending":
                # No resolvable target and no bytes available anywhere.
                raw = normalize_path(entry.target)
                link_arc = arc.get(raw, entry.target or "")
                ti = _tarinfo_from_entry(name, entry)
                ti.type = tarfile.LNKTYPE
                ti.linkname = link_arc or ""
                ti.size = 0
                deferred_hardlinks.append((name, entry, ti.linkname, p))
                continue

            if entry.kind == "symlink":
                ti = _tarinfo_from_entry(name, entry)
                ti.type = tarfile.SYMTYPE
                ti.linkname = entry.target or ""
                tar.addfile(ti)
                written += 1
                continue

            if entry.kind in ("char", "block"):
                ti = _tarinfo_from_entry(name, entry)
                ti.type = tarfile.CHRTYPE if entry.kind == "char" else tarfile.BLKTYPE
                ti.devmajor = entry.devmajor
                ti.devminor = entry.devminor
                tar.addfile(ti)
                written += 1
                continue

            if entry.kind == "fifo":
                ti = _tarinfo_from_entry(name, entry)
                ti.type = tarfile.FIFOTYPE
                tar.addfile(ti)
                written += 1
                continue

        # 3) hard link members after every byte-carrying primary
        for name, entry, target_arc, _p in sorted(
            deferred_hardlinks, key=lambda x: x[0]
        ):
            ti = _tarinfo_from_entry(name, entry)
            ti.type = tarfile.LNKTYPE
            ti.linkname = target_arc
            ti.size = 0
            tar.addfile(ti)
            hardlinks += 1
            written += 1

    return {
        "members": written,
        "hardlinks": hardlinks,
        "regular_primaries": inlined,
        "layout": layout,
        "target": target,
        "archive_root": arc.get(target, "."),
    }


def export_to_bytes(
    layer_paths: Sequence[str | os.PathLike[str]],
    directory: Optional[str],
    layout: str = LAYOUT_BASENAME,
) -> Tuple[bytes, dict, MergedLayers]:
    """Convenience helper mostly used by tests and the CLI."""
    model = merge_layers(layer_paths)
    buf = io.BytesIO()
    stats = write_directory_tar(model, directory, buf, layout=layout)
    return buf.getvalue(), stats, model


# ---------------------------------------------------------------------------
# Rollback layer generation
# ---------------------------------------------------------------------------
#
# Scenario: a new image misconfigures a directory; ops want to overlay *one
# extra* tar layer on top of the complete new-image stack so that a chosen
# directory looks exactly like it did after only the bottom ``retain`` layers,
# while everything outside the directory keeps using the full stack.
#
# Rollback semantics (see README):
#   * paths that did not exist in the old view are removed with white-outs;
#   * directories / file contents / hard-link relations inside the target are
#     restored to the old (retained-layers) state;
#   * a current-view path still bound to the *same old inode* is kept as the
#     hard-link anchor for its old cluster -- no bytes are written for it;
#   * old file bytes are materialised at most once per hard-link cluster and
#     only when no reusable anchor path exists.
#
# The generated archive is a normal *overlay* layer (root-relative member
# names, OCI ``.wh.`` markers, hard links whose linkname may point anywhere in
# the merged rootfs); it is not meant to be extracted standalone.


class RollbackError(ExtractionError):
    """Base class for rollback request failures."""

    code = "rollback_failed"

    def __init__(self, message: str, path: Optional[str] = None):
        super().__init__(message)
        self.path = path


class InvalidRollbackTarget(RollbackError):
    """Target path is empty/root or otherwise unacceptable."""

    code = "invalid_rollback_target"


class InvalidRetainCount(RollbackError):
    """The retain-from-bottom layer count is out of range."""

    code = "invalid_retain_count"


class ParentUnavailable(RollbackError):
    """The target's parent directory is not a directory in the current image."""

    code = "parent_unavailable"


class UnsupportedEntryType(RollbackError):
    """An entry inside the target scope cannot be represented in a rollback."""

    code = "unsupported_entry_type"


# Entry kinds the task guarantees we may process inside the target scope.
_ROLLBACK_KINDS = frozenset({"dir", "file"})


def _same_inode(node_a: Optional[Node], node_b: Optional[Node]) -> bool:
    """True when two nodes describe the same source tar member/inode."""
    if node_a is None or node_b is None:
        return False
    if node_a.origin is not None and node_b.origin is not None:
        return node_a.origin == node_b.origin
    return node_a is node_b


@dataclass
class _RollbackFile:
    """One old-view file path to restore inside the rollback layer."""

    path: str
    entry: Entry
    linkname: Optional[str] = None  # set => LNKTYPE member; None => regular
    carries_bytes: bool = False


@dataclass
class RollbackPlan:
    """Materialised description of the rollback layer to write."""

    target: str
    retain: int
    total_layers: int
    whiteouts: List[str] = field(default_factory=list)
    directories: List[Entry] = field(default_factory=list)
    files: List[_RollbackFile] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.whiteouts or self.directories or self.files)

    @property
    def byte_carriers(self) -> int:
        return sum(1 for f in self.files if f.carries_bytes)

    @property
    def hardlink_members(self) -> int:
        return sum(1 for f in self.files if f.linkname is not None)


def _subtree(entries: Dict[str, Entry], target: str) -> Dict[str, Entry]:
    prefix = target + "/"
    return {p: e for p, e in entries.items() if p == target or p.startswith(prefix)}


def _reachable(scope: Dict[str, Entry], target: str) -> set:
    """Paths actually visible from ``target`` when descending through dirs.

    A path whose ancestor is (in this view) not a directory is stored in the
    merged model but would be hidden by a real overlay filesystem -- e.g. a
    directory replaced by a regular file.  Such shadowed descendants must be
    treated as absent for the purpose of planning the rollback.
    """
    root = scope.get(target)
    if root is None:
        return set()

    reachable = {target}
    if root.kind != "dir":
        return reachable

    # Only directory entries can make their descendants reachable.
    reachable_dirs = {target}
    prefix = target + "/"
    for path in sorted(scope):
        if not path.startswith(prefix):
            continue
        ancestor = parent_path(path)
        if ancestor not in reachable_dirs:
            continue
        entry = scope[path]
        reachable.add(path)
        if entry.kind == "dir":
            reachable_dirs.add(path)
    return reachable


def _path_is_reachable(entries: Dict[str, Entry], path: str) -> bool:
    """Whether ``path`` is visible in the merged view (all ancestors dirs)."""
    parts = path.split("/")
    for i in range(1, len(parts)):
        ancestor = "/".join(parts[:i])
        entry = entries.get(ancestor)
        if entry is None or entry.kind != "dir":
            return False
    return True


def _check_supported(scope: Dict[str, Entry], view_name: str, target: str) -> None:
    for path in sorted(scope):
        kind = scope[path].kind
        if kind not in _ROLLBACK_KINDS:
            label = {
                "symlink": "symbolic link",
                "char": "character device",
                "block": "block device",
                "fifo": "fifo",
                "hardlink-pending": "dangling hard link",
            }.get(kind, kind)
            raise UnsupportedEntryType(
                f"{view_name} view contains a {label} at {path!r} inside target "
                f"{target!r}; rollback only supports directories, regular files "
                "and hard links to files already present",
                path,
            )


def plan_rollback(
    current: MergedLayers,
    old: MergedLayers,
    retain: int,
    directory: Optional[str],
) -> RollbackPlan:
    """Compute the members of the rollback layer between two merged views.

    ``current`` is the merge of every uploaded layer (the new image); ``old``
    is the merge of the bottom ``retain`` layers only (the state to restore).
    """
    target = normalize_path(directory)
    if not target:
        raise InvalidRollbackTarget(
            "rollback target must be a non-root directory path", target
        )

    total = current.layer_count
    if not isinstance(retain, int) or isinstance(retain, bool) or not (0 <= retain <= total):
        raise InvalidRetainCount(
            f"retain must be an integer between 0 and {total} (the number of "
            f"uploaded layers), got {retain!r}",
            target,
        )
    if old.layer_count != retain:
        raise InvalidRetainCount(
            f"old view was built from {old.layer_count} layers but retain={retain}",
            target,
        )

    # The target's parent must be a usable directory in the *current* image,
    # otherwise the rollback layer has nowhere to place its markers/entries.
    parent = parent_path(target)
    if parent:
        parent_entry = current.entries.get(parent)
        if parent_entry is None or parent_entry.kind != "dir":
            what = "does not exist" if parent_entry is None else "is not a directory"
            raise ParentUnavailable(
                f"parent directory {parent!r} of target {target!r} {what} in the "
                "current image",
                parent,
            )

    old_scope = _subtree(old.entries, target)
    cur_scope = _subtree(current.entries, target)
    _check_supported(old_scope, "old (retained)", target)
    _check_supported(cur_scope, "current", target)
    cur_reachable = _reachable(cur_scope, target)

    plan = RollbackPlan(target=target, retain=retain, total_layers=total)

    # ---- 1) white-outs: visible current subtree entries absent from the old
    #         view, or replaced by an entry of a different kind. Minimised to
    #         the highest path per removed subtree. Entries shadowed behind a
    #         type-changed ancestor are already covered by that white-out.
    removed: List[str] = []
    for path in sorted(cur_reachable):
        old_entry = old_scope.get(path)
        cur_entry = cur_scope[path]
        if old_entry is None or old_entry.kind != cur_entry.kind:
            removed.append(path)
    removed.sort()

    minimal: List[str] = []
    for path in removed:
        if any(path != r and path.startswith(r + "/") for r in removed):
            continue
        minimal.append(path)

    for path in minimal:
        marker = join_path(parent_path(path), WHITEOUT_PREFIX + base_name(path))
        plan.whiteouts.append(marker)

    # ---- 2) directories to (re)create from the old view ----------------
    for path in sorted(old_scope):
        entry = old_scope[path]
        if entry.kind != "dir":
            continue
        if path not in cur_reachable:
            plan.directories.append(entry)

    # ---- 3) files grouped by old inode (hard-link clusters) ------------
    clusters: Dict[int, List[Entry]] = {}
    for path in sorted(old_scope):
        entry = old_scope[path]
        if entry.kind == "file" and entry.node is not None:
            clusters.setdefault(entry.node.id, []).append(entry)

    for node_id in sorted(clusters):
        members = clusters[node_id]
        old_node = members[0].node

        # Reusable anchors: *visible* current-view paths still bound to the
        # old inode. Prefer a path inside the target so the cluster stays
        # self-contained; fall back to any surviving path (including outside
        # the target, which is always reachable by definition of the model).
        inner_anchors = sorted(
            e.path
            for e in members
            if e.path in cur_reachable
            and (cur := current.entries.get(e.path)) is not None
            and cur.kind == "file"
            and _same_inode(cur.node, old_node)
        )
        anchor: Optional[str] = None
        if inner_anchors:
            anchor = inner_anchors[0]
        else:
            outer = sorted(
                p
                for p, entry in current.entries.items()
                if entry.kind == "file"
                and _same_inode(entry.node, old_node)
                and _path_is_reachable(current.entries, p)
            )
            if outer:
                anchor = outer[0]

        if anchor is not None:
            # Keep every surviving same-inode path untouched; every other old
            # path is restored as a hard link to the anchor. No file bytes are
            # written. A live, visible anchor needs no member at all -- the
            # lower layers already provide its inode; an anchor that is itself
            # shadowed gets a self-named link so an unpacker materialising only
            # archive members still recreates the cluster.
            for entry in members:
                cur_entry = current.entries.get(entry.path)
                alive = (
                    entry.path in cur_reachable
                    and cur_entry is not None
                    and cur_entry.kind == "file"
                    and _same_inode(cur_entry.node, old_node)
                )
                if alive:
                    continue
                # The path exists in the current image but holds different
                # content: the old file must be white-out first, otherwise the
                # surviving member would block the replacement hard link.
                if entry.path in cur_reachable:
                    plan.whiteouts.append(
                        join_path(
                            parent_path(entry.path),
                            WHITEOUT_PREFIX + base_name(entry.path),
                        )
                    )
                plan.files.append(
                    _RollbackFile(path=entry.path, entry=entry, linkname=anchor)
                )
            continue

        # No reusable path anywhere: write the old bytes exactly once, then
        # hard-link the remaining aliases of the same cluster to it.
        ordered = sorted(members, key=lambda e: e.path)
        primary = ordered[0]
        plan.files.append(
            _RollbackFile(
                path=primary.path,
                entry=primary,
                linkname=None,
                carries_bytes=True,
            )
        )
        for entry in ordered[1:]:
            plan.files.append(
                _RollbackFile(
                    path=entry.path,
                    entry=entry,
                    linkname=primary.path,
                )
            )

    return plan


def _rollback_tarinfo(name: str, entry: Entry) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name=name)
    ti.mtime = int(entry.mtime or 0)
    ti.uid = entry.uid
    ti.gid = entry.gid
    ti.uname = entry.uname or ""
    ti.gname = entry.gname or ""
    ti.mode = entry.mode or DEFAULT_FILE_MODE
    return ti


def write_rollback_tar(
    current: MergedLayers,
    old: MergedLayers,
    retain: int,
    directory: Optional[str],
    output: BinaryIO,
) -> dict:
    """Stream the rollback overlay layer for ``directory`` into ``output``."""
    plan = plan_rollback(current, old, retain, directory)

    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as tar:
        # White-outs first: removed entries disappear before anything is
        # (re)created beneath their former parent directories. Emitted as real
        # GNU white-out typed members (type 'w') so that both overlay-aware
        # unpackers and this engine's own reader honour the removal ordering.
        for marker in plan.whiteouts:
            ti = tarfile.TarInfo(name=marker)
            ti.type = WHITEOUT_TYPE
            ti.size = 0
            ti.mode = 0o644
            tar.addfile(ti)

        # Recreated directories.
        for entry in plan.directories:
            ti = _rollback_tarinfo(entry.path, entry)
            ti.type = tarfile.DIRTYPE
            tar.addfile(ti)

        # Byte-carrying regular members, one per cluster that lost every
        # inode path in the current image.
        primaries = [f for f in plan.files if f.carries_bytes]
        for item in primaries:
            node = item.entry.node
            assert node is not None
            ti = _rollback_tarinfo(item.path, item.entry)
            ti.type = tarfile.REGTYPE
            ti.size = node.size
            ti.mode = node.mode or ti.mode
            ti.mtime = node.mtime or ti.mtime
            ti.uid = node.uid
            ti.gid = node.gid
            ti.uname = node.uname
            ti.gname = node.gname
            tar.addfile(ti, node.blob.open_reader())

        # Hard links last, after every primary / pre-existing anchor.
        for item in plan.files:
            if item.linkname is None:
                continue
            ti = _rollback_tarinfo(item.path, item.entry)
            ti.type = tarfile.LNKTYPE
            ti.linkname = item.linkname
            ti.size = 0
            tar.addfile(ti)

    return {
        "target": plan.target,
        "retain": plan.retain,
        "total_layers": plan.total_layers,
        "members": (
            len(plan.whiteouts)
            + len(plan.directories)
            + len(plan.files)
        ),
        "whiteouts": len(plan.whiteouts),
        "directories": len(plan.directories),
        "regular_primaries": plan.byte_carriers,
        "hardlinks": plan.hardlink_members,
        "empty": plan.is_empty,
    }


def build_rollback_layer(
    layer_paths: Sequence[str | os.PathLike[str]],
    retain: int,
    directory: Optional[str],
    output: BinaryIO,
) -> dict:
    """Merge the full stack and its truncated bottom, then emit the rollback.

    Both merges are independent so the stored session layers are never
    mutated -- the endpoint is read-only with respect to the session.
    """
    paths = [str(p) for p in layer_paths]
    total = len(paths)
    if not isinstance(retain, int) or isinstance(retain, bool) or not (0 <= retain <= total):
        target = normalize_path(directory)
        raise InvalidRetainCount(
            f"retain must be an integer between 0 and {total}, got {retain!r}",
            target or None,
        )

    current = merge_layers(paths, layer_ids=list(range(total)))
    old = merge_layers(paths[:retain], layer_ids=list(range(retain)))
    try:
        return write_rollback_tar(current, old, retain, directory, output)
    finally:
        current.close()
        old.close()
