"""Engine-level tests for rollback (directory downgrade) layer generation.

A rollback layer is an overlay tar that, when applied on top of the *full*
new-image layer stack, makes one directory look exactly like it did after only
the bottom ``retain`` layers, while leaving everything outside it untouched.
"""

from __future__ import annotations

import io
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from app.engine import (
    InvalidRetainCount,
    InvalidRollbackTarget,
    ParentUnavailable,
    UnsupportedEntryType,
    _same_inode,
    build_rollback_layer,
    merge_layers,
)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

def make_layer(path: Path, members: list[tuple]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
        for spec in members:
            kind = spec[0]
            if kind == "dir":
                ti = tarfile.TarInfo(spec[1])
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tar.addfile(ti)
            elif kind == "file":
                _, name, data = spec
                if isinstance(data, str):
                    data = data.encode()
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                ti.mode = spec[3] if len(spec) > 3 else 0o644
                tar.addfile(ti, io.BytesIO(data))
            elif kind == "link":
                _, name, target = spec
                ti = tarfile.TarInfo(name)
                ti.type = tarfile.LNKTYPE
                ti.linkname = target
                ti.mode = 0o644
                tar.addfile(ti)
            elif kind == "symlink":
                _, name, target = spec
                ti = tarfile.TarInfo(name)
                ti.type = tarfile.SYMTYPE
                ti.linkname = target
                tar.addfile(ti)
            else:  # pragma: no cover
                raise ValueError(kind)
    return path


def rollback(layers, retain, target, tmp_path: Path) -> tuple[Path, dict]:
    out = tmp_path / f"rollback-{retain}.tar"
    with open(out, "wb") as fh:
        stats = build_rollback_layer(layers, retain, target, fh)
    return out, stats


def subtree(model, target):
    return {
        p: e for p, e in model.entries.items()
        if p == target or p.startswith(target + "/")
    }


def assert_scope_matches_old(layers, rb_path, retain, target):
    old = merge_layers(layers[:retain])
    applied = merge_layers(layers + [rb_path])
    old_scope, new_scope = subtree(old, target), subtree(applied, target)
    assert set(old_scope) == set(new_scope), (
        set(old_scope) ^ set(new_scope)
    )
    for path, old_entry in old_scope.items():
        new_entry = new_scope[path]
        assert old_entry.kind == new_entry.kind, path
        if old_entry.kind == "file":
            assert old_entry.node.blob.read_bytes() == \
                new_entry.node.blob.read_bytes(), path
    return old, applied


def members_of(rb_path: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(rb_path) as tf:
        return {m.name: m for m in tf.getmembers()}


# ---------------------------------------------------------------------------
# Basic restore semantics
# ---------------------------------------------------------------------------

def test_rollback_restores_contents_and_removes_new_paths(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "etc/app"),
        ("file", "etc/app/a.conf", "a-v1"),
        ("file", "etc/app/old.conf", "old"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "etc/app/a.conf", "a-v2"),
        ("file", "etc/app/new.conf", "new"),
        ("file", "etc/app/.wh.old.conf", ""),
    ])
    layers = [l1, l2]

    rb, stats = rollback(layers, 1, "/etc/app", tmp_path)
    assert stats["whiteouts"] == 1
    old, applied = assert_scope_matches_old(layers, rb, 1, "etc/app")
    assert "etc/app/new.conf" not in applied.entries
    assert applied.entries["etc/app/a.conf"].node.blob.read_bytes() == b"a-v1"
    assert applied.entries["etc/app/old.conf"].node.blob.read_bytes() == b"old"


def test_rollback_leaves_outside_directory_untouched(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"), ("file", "d/x", "x"),
        ("dir", "other"), ("file", "other/keep", "keep-v1"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "other/keep", "keep-v2"),
        ("file", "other/extra", "extra"),
    ])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/d", tmp_path)
    applied = merge_layers(layers + [rb])
    current = merge_layers(layers)
    # Outside the target the full new stack remains in force.
    assert _same_inode(
        applied.entries["other/keep"].node, current.entries["other/keep"].node
    )
    assert "other/extra" in applied.entries
    with tarfile.open(rb) as tf:
        assert not any(n.startswith("other") for n in tf.getnames())


def test_retain_equals_total_produces_empty_layer(tmp_path: Path):
    layers = [
        make_layer(tmp_path / "l1.tar", [("dir", "d"), ("file", "d/x", "x")]),
        make_layer(tmp_path / "l2.tar", [("file", "d/y", "y")]),
    ]
    rb, stats = rollback(layers, 2, "/d", tmp_path)
    assert stats["empty"] is True
    assert stats["members"] == 0
    with tarfile.open(rb) as tf:
        assert tf.getmembers() == []


def test_retain_zero_whiteouts_existing_target(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d/sub"), ("file", "d/a", "a"), ("file", "d/sub/b", "b"),
    ])
    rb, stats = rollback([l1], 0, "/d", tmp_path)
    assert stats["whiteouts"] == 1
    ms = members_of(rb)
    assert set(ms) == {".wh.d"}
    applied = merge_layers([l1, rb])
    assert "d" not in applied.entries


def test_target_missing_in_both_views_is_empty(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("dir", "etc"), ("file", "etc/z", "z")])
    rb, stats = rollback([l1], 1, "/etc/missing", tmp_path)
    assert stats["empty"] is True


def test_target_missing_in_current_but_present_in_old_is_recreated(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d/s"), ("file", "d/a", "old-a"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [("file", ".wh.d", "")])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/d", tmp_path)
    applied = merge_layers(layers + [rb])
    assert applied.entries["d"].kind == "dir"
    assert applied.entries["d/s"].kind == "dir"
    assert applied.entries["d/a"].node.blob.read_bytes() == b"old-a"
    with tarfile.open(rb) as tf:
        assert not any(".wh." in n for n in tf.getnames())


# ---------------------------------------------------------------------------
# Hard-link cluster handling
# ---------------------------------------------------------------------------

def test_unchanged_inode_paths_are_reused_as_anchor_no_bytes(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/shared", "shared-bytes"),
        ("link", "d/h1", "d/shared"),
        ("link", "d/h2", "d/shared"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [("file", "d/other", "o")])
    layers = [l1, l2]
    rb, stats = rollback(layers, 2, "/d", tmp_path)
    # Nothing changed inside d for that cluster -> zero members for it.
    assert stats["regular_primaries"] == 0
    ms = members_of(rb)
    assert not any(n in ("d/shared", "d/h1", "d/h2") for n in ms)
    applied = merge_layers(layers + [rb])
    ids = {applied.entries[p].node.id for p in ("d/shared", "d/h1", "d/h2")}
    assert ids == {merge_layers(layers).entries["d/shared"].node.id}


def test_overwritten_primary_relinks_to_surviving_inner_alias(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/a", "v1"),
        ("link", "d/b", "d/a"),
        ("link", "d/c", "d/a"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [("file", "d/a", "v2-overwrite")])
    layers = [l1, l2]
    rb, stats = rollback(layers, 1, "/d", tmp_path)
    ms = members_of(rb)
    # d/a is white-out then re-linked to a surviving alias; no bytes written.
    assert stats["regular_primaries"] == 0
    assert ms["d/.wh.a"].type == b"w"
    assert ms["d/a"].islnk()
    assert ms["d/a"].linkname in ("d/b", "d/c")
    _, applied = assert_scope_matches_old(layers, rb, 1, "d")
    assert len({applied.entries[p].node.id
                for p in ("d/a", "d/b", "d/c")}) == 1


def test_outer_target_anchor_is_reused(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/a", "shared"),
        ("link", "d/b", "d/a"),
        ("dir", "ref"),
        ("link", "ref/anchor", "d/a"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "d/a", "changed"),
        ("file", "d/b", "changed-too"),
    ])
    layers = [l1, l2]
    rb, stats = rollback(layers, 1, "/d", tmp_path)
    assert stats["regular_primaries"] == 0
    ms = members_of(rb)
    for name, member in ms.items():
        if member.islnk():
            assert member.linkname == "ref/anchor"
    _, applied = assert_scope_matches_old(layers, rb, 1, "d")
    assert applied.entries["d/a"].node.id == \
        applied.entries["ref/anchor"].node.id


def test_lost_cluster_writes_bytes_once_and_links_rest(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/a", "only-copy"),
        ("link", "d/b", "d/a"),
        ("link", "d/c", "d/a"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "d/a", "new"),
        ("file", "d/.wh.b", ""),
        ("file", "d/.wh.c", ""),
    ])
    layers = [l1, l2]
    rb, stats = rollback(layers, 1, "/d", tmp_path)
    assert stats["regular_primaries"] == 1
    assert stats["hardlinks"] == 2
    ms = members_of(rb)
    regular = [m for m in ms.values() if m.isfile()]
    links = [m for m in ms.values() if m.islnk()]
    assert len(regular) == 1
    assert all(m.linkname == regular[0].name for m in links)
    _, applied = assert_scope_matches_old(layers, rb, 1, "d")
    assert len({applied.entries[p].node.id
                for p in ("d/a", "d/b", "d/c")}) == 1


def test_empty_file_clusters_are_distinguished(tmp_path: Path):
    # Two different zero-length files must not be treated as one inode.
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/e1", b""),
        ("file", "d/e2", b""),
        ("link", "d/e3", "d/e1"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [("file", "d/other", "o")])
    layers = [l1, l2]
    rb, stats = rollback(layers, 2, "/d", tmp_path)
    assert stats["empty"] is True
    old = merge_layers(layers[:2])
    assert old.entries["d/e1"].node.id != old.entries["d/e2"].node.id
    assert old.entries["d/e3"].node.id == old.entries["d/e1"].node.id


# ---------------------------------------------------------------------------
# White-out minimization and type changes
# ---------------------------------------------------------------------------

def test_whiteouts_minimised_to_subtree_roots(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("dir", "d"), ("file", "d/keep", "k")])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("dir", "d/gone/deep"),
        ("file", "d/gone/a", "a"),
        ("file", "d/gone/deep/b", "b"),
        ("file", "d/extra", "e"),
    ])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/d", tmp_path)
    assert set(members_of(rb)) == {"d/.wh.gone", "d/.wh.extra"}


def test_directory_replaced_by_file_is_recreated(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d/p"), ("file", "d/p/f", "f"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "d/.wh.p", ""), ("file", "d/p", "now-a-file"),
    ])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/d", tmp_path)
    applied = merge_layers(layers + [rb])
    assert applied.entries["d/p"].kind == "dir"
    assert applied.entries["d/p/f"].node.blob.read_bytes() == b"f"


def test_target_itself_replaced_by_file_is_restored_as_dir(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d/sub"),
        ("file", "d/f", "f"),
        ("file", "d/sub/g", "g"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", ".wh.d", ""), ("file", "d", "now-a-file"),
    ])
    layers = [l1, l2]
    rb, stats = rollback(layers, 1, "/d", tmp_path)
    assert stats["whiteouts"] == 1
    old, applied = assert_scope_matches_old(layers, rb, 1, "d")
    assert applied.entries["d"].kind == "dir"
    assert applied.entries["d/sub/g"].node.blob.read_bytes() == b"g"


def test_whiteout_markers_are_whiteout_typed(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("dir", "d"), ("file", "d/a", "a")])
    l2 = make_layer(tmp_path / "l2.tar", [("file", "d/b", "b")])
    rb, _ = rollback([l1, l2], 1, "/d", tmp_path)
    for member in members_of(rb).values():
        if ".wh." in member.name:
            assert member.type == b"w"
            assert member.size == 0


# ---------------------------------------------------------------------------
# Error conditions
# ---------------------------------------------------------------------------

def test_root_target_rejected(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("file", "a", "a")])
    with pytest.raises(InvalidRollbackTarget):
        build_rollback_layer([l1], 1, "/", io.BytesIO())
    with pytest.raises(InvalidRollbackTarget):
        build_rollback_layer([l1], 1, "", io.BytesIO())


def test_retain_out_of_range_rejected(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("dir", "d")])
    with pytest.raises(InvalidRetainCount):
        build_rollback_layer([l1], 5, "/d", io.BytesIO())
    with pytest.raises(InvalidRetainCount):
        build_rollback_layer([l1], -1, "/d", io.BytesIO())
    with pytest.raises(InvalidRetainCount):
        build_rollback_layer([l1], True, "/d", io.BytesIO())


def test_parent_unavailable_in_current(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [("file", "notadir", "x")])
    with pytest.raises(ParentUnavailable):
        build_rollback_layer([l1], 1, "/notadir/child", io.BytesIO())
    l2 = make_layer(tmp_path / "l2.tar", [("dir", "etc")])
    with pytest.raises(ParentUnavailable):
        build_rollback_layer([l2], 1, "/ghost/child", io.BytesIO())


def test_unsupported_entry_type_in_scope(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"), ("symlink", "d/ln", "elsewhere"),
    ])
    with pytest.raises(UnsupportedEntryType) as exc:
        build_rollback_layer([l1], 1, "/d", io.BytesIO())
    assert "symbolic link" in str(exc.value)

    # Unsupported kind present only in the old (retained) view.
    base = make_layer(tmp_path / "base.tar", [
        ("dir", "d"), ("symlink", "d/ln", "x"),
    ])
    top = make_layer(tmp_path / "top.tar", [("file", "d/.wh.ln", "")])
    with pytest.raises(UnsupportedEntryType):
        build_rollback_layer([base, top], 1, "/d", io.BytesIO())


# ---------------------------------------------------------------------------
# Determinism and read-only guarantees
# ---------------------------------------------------------------------------

def test_rollback_output_is_deterministic(tmp_path: Path):
    layers = [
        make_layer(tmp_path / "l1.tar", [("dir", "d"), ("file", "d/a", "v1")]),
        make_layer(tmp_path / "l2.tar", [("file", "d/a", "v2")]),
    ]
    first = tmp_path / "r1.tar"
    second = tmp_path / "r2.tar"
    for out in (first, second):
        with open(out, "wb") as fh:
            build_rollback_layer(layers, 1, "/d", fh)
    assert first.read_bytes() == second.read_bytes()


def test_rollback_does_not_mutate_session_layers(tmp_path: Path):
    layers = [
        make_layer(tmp_path / "l1.tar", [("dir", "d"), ("file", "d/a", "v1")]),
        make_layer(tmp_path / "l2.tar", [("file", "d/a", "v2")]),
    ]
    before = {str(p): p.read_bytes() for p in layers}
    with open(tmp_path / "rb.tar", "wb") as fh:
        build_rollback_layer(layers, 1, "/d", fh)
    after = {str(p): p.read_bytes() for p in layers}
    assert before == after


# ---------------------------------------------------------------------------
# Overlay-correct application yields real on-disk hard links
# ---------------------------------------------------------------------------

def overlay_apply(layer_files, dest: Path) -> None:
    """Apply layer tars with OCI/GNU white-out and copy-on-write semantics."""
    for lf in layer_files:
        with tarfile.open(lf) as tf:
            for m in tf.getmembers():
                base = m.name.rsplit("/", 1)[-1]
                if m.type == b"w" or base.startswith(".wh."):
                    parent = dest / m.name.rsplit("/", 1)[0]
                    if base == ".wh..wh..opq":
                        shutil.rmtree(parent, ignore_errors=True)
                        parent.mkdir(parents=True, exist_ok=True)
                        continue
                    name = base[4:] if base.startswith(".wh.") else base
                    victim = parent / name
                    if victim.is_dir() and not victim.is_symlink():
                        shutil.rmtree(victim)
                    else:
                        victim.unlink(missing_ok=True)
                    continue
                outp = dest / m.name
                if m.isdir():
                    outp.mkdir(parents=True, exist_ok=True)
                elif m.islnk():
                    if outp.exists() or outp.is_symlink():
                        outp.unlink()
                    os.link(dest / m.linkname, outp)
                elif m.isreg():
                    outp.parent.mkdir(parents=True, exist_ok=True)
                    if outp.exists() or outp.is_symlink():
                        outp.unlink()
                    with open(outp, "wb") as fh:
                        fh.write(tf.extractfile(m).read())


def test_dangling_hardlink_is_rejected(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"), ("link", "d/dangling", "nowhere"),
    ])
    with pytest.raises(UnsupportedEntryType) as exc:
        build_rollback_layer([l1], 1, "/d", io.BytesIO())
    assert "dangling hard link" in str(exc.value)


def test_opaque_deletion_is_restored_by_rollback(tmp_path: Path):
    l1 = make_layer(tmp_path / "base.tar", [
        ("dir", "app/sub"),
        ("file", "app/sub/keep", "k"),
        ("file", "app/top", "t"),
    ])
    l2 = make_layer(tmp_path / "upper.tar", [
        ("file", "app/sub/.wh..wh..opq", ""),
        ("file", "app/sub/new", "n"),
    ])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/app", tmp_path)
    old, applied = assert_scope_matches_old(layers, rb, 1, "app")
    assert applied.entries["app/sub/keep"].node.blob.read_bytes() == b"k"
    assert "app/sub/new" not in applied.entries


def test_deep_nested_target_and_outside_untouched(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "a/b/c"),
        ("file", "a/b/c/f", "deep-v1"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [
        ("file", "a/b/c/f", "deep-v2"),
        ("file", "a/b/c/g", "g"),
    ])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/a/b/c", tmp_path)
    applied = merge_layers(layers + [rb])
    assert applied.entries["a/b/c/f"].node.blob.read_bytes() == b"deep-v1"
    assert "a/b/c/g" not in applied.entries
    with tarfile.open(rb) as tf:
        assert all(n == "a/b/c" or n.startswith("a/b/c/")
                   for n in tf.getnames())


def test_applied_layer_produces_real_disk_hardlinks(tmp_path: Path):
    l1 = make_layer(tmp_path / "l1.tar", [
        ("dir", "d"),
        ("file", "d/a", "disk-bytes"),
        ("link", "d/b", "d/a"),
        ("link", "d/c", "d/a"),
    ])
    l2 = make_layer(tmp_path / "l2.tar", [("file", "d/a", "new")])
    layers = [l1, l2]
    rb, _ = rollback(layers, 1, "/d", tmp_path)

    root = tmp_path / "rootfs"
    root.mkdir()
    overlay_apply(layers + [rb], root)

    a, b, c = root / "d/a", root / "d/b", root / "d/c"
    assert not (root / "d/.wh.a").exists()
    assert a.read_bytes() == b"disk-bytes"
    sa, sb, sc = a.stat(), b.stat(), c.stat()
    assert (sa.st_ino, sa.st_dev) == (sb.st_ino, sb.st_dev)
    assert (sa.st_ino, sa.st_dev) == (sc.st_ino, sc.st_dev)
