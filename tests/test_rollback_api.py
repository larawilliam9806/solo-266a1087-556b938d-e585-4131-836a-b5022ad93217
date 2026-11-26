"""End-to-end HTTP tests for the rollback-layer session endpoint."""

from __future__ import annotations

import io
import tarfile

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def tar_bytes(members: list[tuple]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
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
                tar.addfile(ti, io.BytesIO(data))
            elif kind == "link":
                ti = tarfile.TarInfo(spec[1])
                ti.type = tarfile.LNKTYPE
                ti.linkname = spec[2]
                tar.addfile(ti)
            elif kind == "symlink":
                ti = tarfile.TarInfo(spec[1])
                ti.type = tarfile.SYMTYPE
                ti.linkname = spec[2]
                tar.addfile(ti)
    return buf.getvalue()


def make_session(client, layers):
    sid = client.post("/sessions").json()["session_id"]
    r = client.post(
        f"/sessions/{sid}/layers",
        files=[("layers", (f"l{i}.tar", data, "application/x-tar"))
               for i, data in enumerate(layers)],
    )
    assert r.status_code == 200, r.text
    return sid


def open_tar(resp) -> tarfile.TarFile:
    assert resp.status_code == 200, resp.text
    assert "x-tar" in resp.headers["content-type"]
    return tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:")


# ---------------------------------------------------------------------------

def test_rollback_endpoint_restores_directory(client: TestClient):
    l1 = tar_bytes([
        ("dir", "etc/app"),
        ("file", "etc/app/a.conf", "v1"),
        ("file", "etc/app/old.conf", "old"),
    ])
    l2 = tar_bytes([
        ("file", "etc/app/a.conf", "v2"),
        ("file", "etc/app/new.conf", "new"),
        ("file", "etc/app/.wh.old.conf", ""),
    ])
    sid = make_session(client, [l1, l2])

    r = client.get(
        f"/sessions/{sid}/rollback",
        params={"path": "/etc/app", "retain": 1},
    )
    tf = open_tar(r)
    names = set(tf.getnames())
    assert "etc/app/.wh.new.conf" in names
    assert "etc/app/a.conf" in names
    assert r.headers["x-retain-layers"] == "1"
    assert r.headers["x-total-layers"] == "2"
    from urllib.parse import unquote
    assert unquote(r.headers["x-rollback-target"]) == "etc/app"
    assert r.headers["x-whiteout-count"] == "1"
    assert r.headers["x-rollback-empty"] == "false"

    # The downloaded tar itself is an uncompressed tar layer.
    assert r.headers["content-type"] == "application/x-tar"
    marker = tf.getmember("etc/app/.wh.new.conf")
    assert marker.type == b"w"


def test_rollback_accepted_via_post_and_aliases(client: TestClient):
    layer = tar_bytes([("dir", "d"), ("file", "d/x", "x")])
    sid = make_session(client, [layer])
    for url in (
        f"/sessions/{sid}/rollback",
        f"/api/sessions/{sid}/rollback",
    ):
        r = client.post(url, json={"path": "/d", "retain": 1})
        assert r.status_code == 200, (url, r.text)
        assert "x-tar" in r.headers["content-type"]
    # form-encoded body
    r = client.post(
        f"/sessions/{sid}/rollback",
        data={"path": "/d", "retain": "1"},
    )
    assert r.status_code == 200
    # alternative parameter names
    r = client.get(
        f"/api/sessions/{sid}/rollback",
        params={"target": "/d", "keep_layers": 1},
    )
    assert r.status_code == 200


def test_rollback_hardlink_anchor_reuse_no_bytes(client: TestClient):
    l1 = tar_bytes([
        ("dir", "d"),
        ("file", "d/shared", "shared-bytes"),
        ("link", "d/h", "d/shared"),
    ])
    l2 = tar_bytes([("file", "d/other", "o")])
    sid = make_session(client, [l1, l2])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": 2})
    tf = open_tar(r)
    # Unchanged cluster produces no members; only the unrelated new file is
    # white-out (d/other did not exist after the bottom 2 layers... it does,
    # since retain=2 == total -> empty layer instead).
    assert r.headers["x-rollback-empty"] == "true"
    assert tf.getmembers() == []


def test_rollback_unknown_session_404(client: TestClient):
    r = client.get("/sessions/does-not-exist/rollback",
                   params={"path": "/d", "retain": 1})
    assert r.status_code == 404
    assert r.json()["error"] == "session_not_found"


def test_rollback_missing_retain_400(client: TestClient):
    sid = make_session(client, [tar_bytes([("dir", "d")])])
    r = client.get(f"/sessions/{sid}/rollback", params={"path": "/d"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_retain_count"


def test_rollback_retain_out_of_range_400(client: TestClient):
    sid = make_session(client, [tar_bytes([("dir", "d")]),
                                tar_bytes([("file", "d/x", "x")])])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": 9})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_retain_count"


def test_rollback_non_integer_retain_400(client: TestClient):
    sid = make_session(client, [tar_bytes([("dir", "d")])])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": "abc"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_retain_count"


def test_rollback_root_target_400(client: TestClient):
    sid = make_session(client, [tar_bytes([("file", "a", "a")])])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/", "retain": 1})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_rollback_target"


def test_rollback_parent_unavailable_400(client: TestClient):
    sid = make_session(client, [tar_bytes([("file", "notadir", "x")])])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/notadir/child", "retain": 1})
    assert r.status_code == 400
    assert r.json()["error"] == "parent_unavailable"


def test_rollback_unsupported_entry_400(client: TestClient):
    sid = make_session(client, [
        tar_bytes([("dir", "d"), ("symlink", "d/ln", "elsewhere")])
    ])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": 1})
    assert r.status_code == 400
    assert r.json()["error"] == "unsupported_entry_type"


def test_rollback_session_without_layers_400(client: TestClient):
    sid = client.post("/sessions").json()["session_id"]
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": 1})
    assert r.status_code == 400
    assert r.json()["error"] == "no_layers"


def test_rollback_is_read_only_session_still_usable(client: TestClient):
    l1 = tar_bytes([("dir", "d"), ("file", "d/x", "v1")])
    l2 = tar_bytes([("file", "d/x", "v2")])
    sid = make_session(client, [l1, l2])

    r1 = client.get(f"/sessions/{sid}/rollback",
                    params={"path": "/d", "retain": 1})
    assert r1.status_code == 200
    # The normal extraction endpoint and a second rollback still work.
    r2 = client.get(f"/sessions/{sid}/download", params={"path": "/d"})
    assert r2.status_code == 200
    r3 = client.get(f"/sessions/{sid}/rollback",
                    params={"path": "/d", "retain": 1})
    assert r3.status_code == 200
    assert r1.content == r3.content


def test_rollback_layer_applies_on_top_of_full_stack(client: TestClient):
    l1 = tar_bytes([
        ("dir", "d"),
        ("file", "d/a", "v1"),
        ("file", "d/shared", "s"),
        ("link", "d/h", "d/shared"),
        ("dir", "outside"),
        ("file", "outside/o", "outside-v1"),
    ])
    l2 = tar_bytes([
        ("file", "d/a", "v2"),
        ("file", "d/new", "brand-new"),
        ("file", "outside/o", "outside-v2"),
    ])
    sid = make_session(client, [l1, l2])
    r = client.get(f"/sessions/{sid}/rollback",
                   params={"path": "/d", "retain": 1})
    rb = r.content

    # Re-merge full stack + downloaded rollback layer through the engine.
    import tempfile
    from pathlib import Path
    from app.engine import merge_layers

    work = Path(tempfile.mkdtemp())
    layer_paths = []
    for i, data in enumerate((l1, l2)):
        p = work / f"layer_{i:04d}.tar"
        p.write_bytes(data)
        layer_paths.append(p)
    rb_path = work / "rollback.tar"
    rb_path.write_bytes(rb)

    applied = merge_layers(layer_paths + [rb_path])
    assert applied.entries["d/a"].node.blob.read_bytes() == b"v1"
    assert "d/new" not in applied.entries
    # Outside target: new stack remains in force.
    assert applied.entries["outside/o"].node.blob.read_bytes() == b"outside-v2"
    # Hard-link relation restored.
    assert applied.entries["d/h"].node.id == \
        applied.entries["d/shared"].node.id
