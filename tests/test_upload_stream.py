"""An upload is read from disk while it is sent, so a file larger than the step's memory can be uploaded."""
from fake_lakefs import FakeLakeFS
from kaos_lib import credentials, lakefs
from kaos_lib.lakefs import LakeFS

from test_key_file import URL, basic, keyfile, write_key  # noqa: F401  (keyfile is a fixture)

REPO = "dataset-default"


def _bodies(fake):
    seen = []
    fake.hook = lambda _, request: seen.append(request) if request.method == "POST" and request.url.split("?")[0].endswith("/objects") else None
    return seen


def test_a_file_is_sent_as_a_stream_with_its_length_and_never_as_bytes_in_memory(fake, client, tmp_path):
    local, seen = tmp_path / "big.bin", []
    local.write_bytes(b"0123456789" * 1000)
    seen = _bodies(fake)
    client.create_branch(REPO, "run-a", "main")
    client.upload_object(REPO, "run-a", "data/big.bin", local)
    (request,) = seen
    assert not isinstance(request.body, (bytes, str)) and hasattr(request.body, "read")
    assert request.headers["Content-Length"] == "10000"
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert fake.tree(REPO, client.commit(REPO, "run-a", "big"))["data/big.bin"] == b"0123456789" * 1000


def test_an_empty_file_is_sent_with_a_length_of_zero(fake, client, tmp_path):
    local = tmp_path / "empty.txt"
    local.write_bytes(b"")
    seen = _bodies(fake)
    client.create_branch(REPO, "run-a", "main")
    client.upload_object(REPO, "run-a", "empty.txt", local)
    (request,) = seen
    assert request.headers["Content-Length"] == "0" and "Transfer-Encoding" not in request.headers
    assert fake.tree(REPO, client.commit(REPO, "run-a", "empty"))["empty.txt"] == b""


def test_an_upload_refused_after_the_server_read_it_is_sent_whole_again_with_the_new_key(keyfile, tmp_path):  # noqa: F811
    import json
    write_key(keyfile)
    server = FakeLakeFS(URL)
    server.add_repo(REPO)
    server.valid_auth = {basic("KAOSXFILEKEY000001", "file-secret-AAA")}
    cred = credentials.resolve(URL)
    session = lakefs._session(cred, 4)
    session.mount("https://", server)
    client = LakeFS(URL, cred, session=session)
    client.create_branch(REPO, "run-a", "main")
    local = tmp_path / "f.bin"
    local.write_bytes(b"whole file")
    # the server reads the body, then refuses: the key ended while the file was on its way
    server.hook = lambda _, request: request.body.read() if hasattr(request.body, "read") else None
    server.valid_auth = {basic("KAOSXFILEKEY000002", "file-secret-BBB")}
    keyfile.write_text(json.dumps({"access_key_id": "KAOSXFILEKEY000002", "secret_access_key": "file-secret-BBB"}))
    stamp = client._key_stamp
    client._stamp_of_key_file = lambda: stamp
    server.hook, first = None, server.hook

    def read_once(fake, request):
        if fake.denied == 0:
            first(fake, request)
    server.hook = read_once
    client.upload_object(REPO, "run-a", "f.bin", local)
    assert server.denied == 1
    assert server.tree(REPO, client.commit(REPO, "run-a", "f"))["f.bin"] == b"whole file"
