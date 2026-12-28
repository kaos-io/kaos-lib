"""Thin lakeFS REST client (API v1) for kaos-lake. One class, no business logic.

Authentication comes from ``credentials.resolve``: a bearer token, or an
access-key pair sent as Basic auth. ``for_owner`` returns a client for another
project's lakeFS that never carries this project's access key: an app's own key there
(``credentials.peer_key``), or a person's or job's bearer token (``credentials.resolve_peer``).
HTTP failures become ``LakeFSError`` subclasses whose messages tell the user what to do next.
"""
from __future__ import annotations

import os
import pathlib
import threading
import time
from typing import Iterator, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import credentials, localrun, rundisk
from .config import resolve_endpoint
from .errors import AuthError, KaosLibError, LakeFSError, NotFoundError, PermissionDenied

USER_AGENT = "kaos-lib/0.5"


RENEW_BEFORE = 120   # seconds: a key of another project's lakeFS is replaced this long before it ends
REREAD_GAP = 5       # seconds: a key file that did not change is read again this seldom, once its key is near its end
RENEW_GAP = 10       # seconds: after one request for a new key, no other, whatever is refused meanwhile
_REFUSED = (301, 302, 303, 307, 308, 401, 403)


def _repo_of(path: str) -> Optional[str]:
    """The repository a ``/repositories/<repo>/...`` path names."""
    parts = path.strip("/").split("/")
    return parts[1] if len(parts) > 1 and parts[0] == "repositories" else None


def _now() -> float:
    return time.time()


def _rewind(kw: dict) -> None:
    """Before a request is sent again: a file being uploaded is read from its start, not from where the first try
    left it (the server may have read some or all of it before it answered)."""
    body = kw.get("data")
    if hasattr(body, "seek"):
        body.seek(0)


def _q(value: str) -> str:
    return quote(value, safe="")


def _strs(metadata: Optional[dict]) -> dict:
    return {k: str(v) for k, v in (metadata or {}).items()}


def _is_no_changes(exc: LakeFSError) -> bool:
    """lakeFS answers an empty commit or merge with 400 'no changes'."""
    return exc.status == 400 and "no changes" in str(exc).lower()


def _only_here(what: str, commit: str) -> KaosLibError:
    """A write that names a commit of a local run: lakeFS does not have it, so it cannot be done there."""
    return KaosLibError(f"{what}: the commit {commit} was made by a local run (kaosctl step run) and exists only on this "
                        "machine, so lakeFS cannot use it. Nothing was sent. On the platform the step gets a real commit.")


def _session(cred: credentials.Credential, pool: int) -> requests.Session:
    s = requests.Session()
    retry = Retry(total=5, backoff_factor=0.5, status_forcelist=[502, 503, 504],
                  allowed_methods=["HEAD", "GET", "PUT", "DELETE"], raise_on_status=False)
    adapter = HTTPAdapter(max_retries=retry, pool_connections=pool, pool_maxsize=pool)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers["User-Agent"] = USER_AGENT
    if cred.token:
        s.headers["Authorization"] = f"Bearer {cred.token}"
    else:
        s.auth = (cred.access_key, cred.secret_key)
    return s


class LakeFS:
    """A lakeFS server reachable at ``base_url`` with one credential.

    ``owner`` is None for the own project's lakeFS, else the project whose lakeFS this is.
    """

    def __init__(self, base_url: str, credential: credentials.Credential,
                 session: Optional[requests.Session] = None, timeout: int = 300, concurrency: int = 16,
                 owner: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.concurrency = concurrency
        self.owner = owner
        self.credential = credential
        self.session = session or _session(credential, concurrency * 2)
        self._peer_clients: dict = {}
        # A client for another project's lakeFS as an app holds a key that ends: _refresh asks for a new one.
        self._refresh = None
        self._generation = 0
        self._renewing = threading.Lock()
        self._swapping = threading.RLock()  # guards credential, session auth/header, generation, key file state
        self._read_at = float("-inf")
        self._served: set = set()          # repositories of the owner this client has read successfully
        self._attempted = float("-inf")
        self._templates: Optional[dict] = None
        self._key_stamp = self._stamp_of_key_file()
        self._unreachable: Optional[KaosLibError] = None   # a local run's client with no address or login: why

    @classmethod
    def connect(cls, url: Optional[str] = None, start: Optional[str] = None) -> "LakeFS":
        """Resolve the endpoint and the credential chain and return a ready client.

        In a local run (`kaosctl step run`) a missing address or login does not stop the step here: what a local run
        keeps on this machine (a tag on a commit it made) needs neither, so the client is returned, and the first
        request it would send raises the reason instead."""
        try:
            base = resolve_endpoint(url, start)
            return cls(base, credentials.resolve(base))
        except KaosLibError as exc:
            if not localrun.active():
                raise
            client = cls(url or "", credentials.Credential())
            client._unreachable = exc
            return client

    def for_owner(self, owner: str) -> "LakeFS":
        """A client for the lakeFS of project ``owner`` (this client when ``owner`` is the own project).

        The address comes from the own lakeFS's peers (``/kaos/v1/peers``): the platform-network endpoint when
        this client's base is such an address (``.svc``), else the public URL. An app (this client's credential is an
        access key) asks its own lakeFS for a key of the same app in the owner's, which reads what the owner shares
        with the project and nothing else (``credentials.peer_key``). Otherwise the credential is a bearer token
        (``credentials.resolve_peer``). This project's access key is never sent to the owner.
        """
        from . import peers
        self._no_server()
        if self.credential.key_file:
            self._fresh_key()       # a bearer client takes the key pair once the key file holds one
        if self.owner:
            raise LakeFSError(f"this client reads project {self.owner}; ask the own project's client for {owner}.")
        if owner in self._peer_clients:
            return self._peer_clients[owner]
        if owner == peers.load(self).project:
            return self
        base = peers.base_for(self.base_url, peers.peer(self, owner))
        if self.credential.access_key:
            cred = credentials.peer_key(self.session, self.base_url, owner, self.timeout)
        else:
            cred = credentials.resolve_peer(self.base_url)
        client = LakeFS(base, cred, timeout=self.timeout,
                        concurrency=self.concurrency, owner=owner)
        if self.credential.access_key:
            client._refresh = lambda: credentials.peer_key(self.session, self.base_url, owner, self.timeout)
        self._peer_clients[owner] = client
        return client

    # -- plumbing --------------------------------------------------------
    def _no_server(self) -> None:
        """Raise why this local run's client sends no request (no lakeFS address, no login), when that is so."""
        if self._unreachable is not None:
            raise type(self._unreachable)(*self._unreachable.args)

    def _call(self, method: str, path: str, ok=(200, 201, 204), what: str = "", **kw):
        self._no_server()
        kw.setdefault("timeout", self.timeout)
        kw.setdefault("allow_redirects", method == "GET")
        what = what or f"{method} {path}"
        repo = _repo_of(path)
        generation = self._fresh_key()
        resp = self.session.request(method, f"{self.base_url}/api/v1{path}", **kw)
        if self._refresh and resp.status_code in _REFUSED:
            # The key may have ended, or the share may be gone: ask for a new key once and try once more.
            resp.close()
            self._renew(generation, what, repo)
            _rewind(kw)
            resp = self.session.request(method, f"{self.base_url}/api/v1{path}", **kw)
            if resp.status_code in _REFUSED and repo in self._served:
                raise self._withdrawn(what)     # read before, refused now with a new key: the share is gone
        elif self.credential.key_file and resp.status_code == 401:
            # The platform may have written a new key since: read the file once, and try once more with a different key.
            if self._reread_key_file(force=True) or self._generation != generation:
                resp.close()
                _rewind(kw)
                resp = self.session.request(method, f"{self.base_url}/api/v1{path}", **kw)
        if resp.status_code in ok:
            if repo:
                self._served.add(repo)
            return resp
        raise self._error(resp, what)

    # -- the key of an app in another project's lakeFS -------------------
    def _stamp_of_key_file(self):
        """Which file the key file is now: (mtime_ns, inode, size), None when there is none."""
        try:
            st = os.stat(self.credential.key_file)
        except (OSError, TypeError):
            return None
        return (st.st_mtime_ns, st.st_ino, st.st_size)

    def _install(self, cred: credentials.Credential) -> None:
        """Make ``cred`` the credential of this client and of its session (one swap, under the lock)."""
        with self._swapping:
            had_bearer = bool(self.credential.token)
            self.credential = cred
            if cred.token:
                self.session.auth = None
                self.session.headers["Authorization"] = f"Bearer {cred.token}"
            else:
                self.session.headers.pop("Authorization", None)
                self.session.auth = (cred.access_key, cred.secret_key)
            if had_bearer and not cred.token:
                self._peer_clients.clear()      # a peer client made on the bearer must not outlive it
            self._generation += 1

    def _reread_key_file(self, force: bool = False) -> bool:
        """A job's key is in a file the platform rewrites: take the key the file holds now, when it is new.

        True when the credential changed. A file that is missing or unreadable for a moment leaves the credential
        as it is. The file is read when it is another file than the last time (mtime, inode, size), or, with its key
        near its end, at most every REREAD_GAP seconds; ``force`` reads it now.
        """
        with self._swapping:
            path = self.credential.key_file
            stamp, exp, now = self._stamp_of_key_file(), self.credential.expires, _now()
            if stamp is None:
                return False
            near_end = exp is not None and now >= exp - RENEW_BEFORE and now - self._read_at >= REREAD_GAP
            if not (force or stamp != self._key_stamp or near_end):
                return False
            self._key_stamp, self._read_at = stamp, now
            try:
                cred = credentials.read_key_file(path)
            except AuthError:
                return False
            if (cred.access_key, cred.secret_key) == (self.credential.access_key, self.credential.secret_key):
                return False
            self._install(cred)
            return True

    def _fresh_key(self) -> int:
        """Replace a key that is about to end; returns the generation of the key the next request carries."""
        if self.credential.key_file:
            self._reread_key_file()
        generation = self._generation
        exp = self.credential.expires
        if self._refresh and exp is not None and _now() >= exp - RENEW_BEFORE:
            try:
                self._renew(generation, "the next request", None)
            except (KaosLibError, requests.RequestException):
                pass    # the key may still work: this request goes with it; only a refusal makes a renewal required
            generation = self._generation
        return generation

    def _renew(self, seen: int, what: str, repo: Optional[str]) -> None:
        """Get a new key, unless another thread already did since ``seen`` (so N threads cost one request)."""
        with self._renewing:
            if self._generation != seen or _now() - self._attempted < RENEW_GAP:
                return      # another thread just did; or a key that was just asked for is refused too: that is no expiry
            self._attempted = _now()
            try:
                cred = self._refresh()
            except credentials.NotShared:
                if repo in self._served:
                    raise self._withdrawn(what) from None
                raise
            self._install(cred)

    def _withdrawn(self, what: str) -> AuthError:
        return AuthError(f"the share was withdrawn: project {self.owner} no longer shares this dataset with your project "
                         f"({what}). Ask {self.owner} to share it again; nothing in your step needs to change.")

    def _error(self, resp: requests.Response, what: str) -> LakeFSError:
        status, detail = resp.status_code, (resp.text or "")[:300]
        if self.owner and status in (301, 302, 303, 307, 308, 401, 403):
            return AuthError(f"not shared with your project: project {self.owner}'s lakeFS refused it ({what}). "
                             f"Ask {self.owner} to share the dataset with your project.")
        if status == 403 or (status == 401 and "insufficient permissions" in detail):   # kaos-lake answers 401 here
            return PermissionDenied(f"you are not allowed to do this ({what}): {detail}")
        if status in (301, 302, 303, 307, 308, 401):
            return AuthError(f"lakeFS rejected the credential ({what}). Run `kaosctl login` again.")
        if status == 404:
            return NotFoundError(f"not found ({what}): {detail}", status)
        return LakeFSError(f"{what} failed: HTTP {status} {detail}", status)

    def _pages(self, path: str, params: Optional[dict] = None, after: str = "") -> Iterator[dict]:
        while True:
            body = self._call("GET", path, params={**(params or {}), "after": after, "amount": 1000}).json()
            yield from body.get("results", [])
            page = body.get("pagination", {})
            if not page.get("has_more"):
                return
            after = page.get("next_offset", "")

    # -- repositories ----------------------------------------------------
    def repositories(self) -> list:
        """Every repository the caller may see: dicts with ``id``, ``storage_namespace``, ..."""
        return list(self._pages("/repositories"))

    def repository(self, repo: str) -> Optional[dict]:
        """The repository dict, or None when it does not exist."""
        try:
            return self._call("GET", f"/repositories/{_q(repo)}", what=f"repository {repo}").json()
        except NotFoundError:
            return None

    def create_repository(self, repo: str, storage_namespace: str, default_branch: str = "main") -> None:
        self._call("POST", f"/repositories", json={
            "name": repo, "storage_namespace": storage_namespace, "default_branch": default_branch},
            what=f"create repository {repo}")

    def metadata(self, repo: str) -> dict:
        """The repository's metadata labels (``kaos.*``); lakeFS answers them as a flat object."""
        return self._call("GET", f"/repositories/{_q(repo)}/metadata", what=f"metadata of {repo}").json() or {}

    def set_metadata(self, repo: str, labels: dict) -> None:
        self._call("POST", f"/repositories/{_q(repo)}/metadata", json={"metadata": labels},
                   what=f"set metadata of {repo}")

    # -- refs ------------------------------------------------------------
    def branch_commit(self, repo: str, branch: str) -> str:
        """The commit id at the head of ``branch``."""
        return self._call("GET", f"/repositories/{_q(repo)}/branches/{_q(branch)}",
                          what=f"branch {branch} of {repo}").json()["commit_id"]

    def create_branch(self, repo: str, name: str, source: str) -> None:
        if localrun.local_commit(source):
            raise _only_here(f"create branch {name}", source)
        self._call("POST", f"/repositories/{_q(repo)}/branches", json={"name": name, "source": source},
                   what=f"create branch {name}")

    def delete_branch(self, repo: str, name: str) -> None:
        """Delete ``name`` (a missing branch is fine)."""
        self._call("DELETE", f"/repositories/{_q(repo)}/branches/{_q(name)}", ok=(200, 204, 404),
                   what=f"delete branch {name}")

    def merge(self, repo: str, source: str, destination: str, message: str, metadata: Optional[dict] = None,
              tolerate_empty: bool = False, expected_head: Optional[str] = None) -> str:
        """Merge ``source`` into ``destination`` (mergeIntoBranch); returns the merge commit id.

        With ``tolerate_empty`` a merge with nothing to merge is a success returning the destination head.
        With ``expected_head`` (a full commit id) the merge happens only while ``destination`` is still at that
        commit; when it moved, kaos-lake answers 412 and this raises ``LakeFSError`` with ``status == 412``.
        """
        if localrun.local_commit(source):
            raise _only_here(f"merge {source} into {destination}", source)
        body = {"message": message, "metadata": _strs(metadata)}
        if expected_head:
            body["expected_head"] = expected_head
        try:
            resp = self._call("POST", f"/repositories/{_q(repo)}/refs/{_q(source)}/merge/{_q(destination)}",
                              json=body, what=f"merge {source} into {destination}")
        except LakeFSError as exc:
            if tolerate_empty and _is_no_changes(exc):
                return self.branch_commit(repo, destination)
            raise
        return resp.json()["reference"]

    def branch_exists(self, repo: str, branch: str) -> bool:
        try:
            self.branch_commit(repo, branch)
            return True
        except NotFoundError:
            return False

    def dataset_templates(self) -> Optional[dict]:
        """kaos-lake's ``GET /kaos/v1/dataset-templates`` (layouts and the storage prefix), read once; None if it has none."""
        if self._templates is None:
            self._no_server()
            try:
                self._fresh_key()
                resp = self.session.get(f"{self.base_url}/kaos/v1/dataset-templates", timeout=30,
                                        allow_redirects=False)
                body = resp.json() if resp.status_code == 200 else None
            except (requests.RequestException, ValueError):
                body = None
            self._templates = body if isinstance(body, dict) else {}
        return self._templates or None

    def storage_namespace_prefix(self) -> Optional[str]:
        """Where kaos-lake wants new repositories (``GET /kaos/v1/dataset-templates``), or None if it does not say."""
        return (self.dataset_templates() or {}).get("storage_namespace_prefix") or None

    def tags(self, repo: str, prefix: str = "", after: str = "") -> list:
        """The tags in name order (those whose name starts with ``prefix`` and sorts after ``after``): dicts with
        ``id`` (name) and ``commit_id``."""
        return list(self._pages(f"/repositories/{_q(repo)}/tags", {"prefix": prefix} if prefix else None, after))

    def tag_commit(self, repo: str, tag: str) -> str:
        """The commit ``tag`` points at (NotFoundError when there is none).

        In a local run (`kaosctl step run`) a tag kept on this machine (``create_tag`` on a commit a local run made) is
        answered first; any other tag is asked of lakeFS as before. With ``--mlflow-local`` only the kept tags are
        read: that run's model registry starts again at version 1, and a step that looks up ``model-x-v1`` before it
        tags its local output must find its own earlier tag, never one a platform run made. A local run with no lakeFS
        address or login has no other tag either. kaos-lib's own reads of dataset versions use
        ``tag_commit_in_lakefs``."""
        if localrun.active():
            kept = localrun.kept_tag(repo, tag)
            if kept:
                return kept
            if localrun.mlflow_local():
                raise NotFoundError(f"not found (tag {tag} of {repo}): a local run with --mlflow-local reads only the "
                                    "tags local runs kept on this machine, and there is none of that name", 404)
            if self._unreachable is not None:
                raise NotFoundError(f"not found (tag {tag} of {repo}): no such tag was kept on this machine, and "
                                    f"lakeFS is not asked ({self._unreachable})", 404)
        return self.tag_commit_in_lakefs(repo, tag)

    def tag_commit_in_lakefs(self, repo: str, tag: str) -> str:
        """The commit ``tag`` points at in lakeFS itself, in a local run too."""
        return self._call("GET", f"/repositories/{_q(repo)}/tags/{_q(tag)}",
                          what=f"tag {tag} of {repo}").json()["commit_id"]

    def commit_info(self, repo: str, commit: str) -> dict:
        """The commit as lakeFS describes it (``id``, ``parents``, ``message``, ``metadata``); NotFoundError if none."""
        return self._call("GET", f"/repositories/{_q(repo)}/commits/{_q(commit)}",
                          what=f"commit {commit} of {repo}").json()

    def commit_id(self, repo: str, commit: str) -> str:
        """``commit`` itself when it exists in ``repo`` (NotFoundError otherwise)."""
        return self.commit_info(repo, commit)["id"]

    def create_tag(self, repo: str, tag: str, ref: str) -> None:
        """Tag ``ref`` as ``tag`` (a tag is never moved). In a local run, a tag on a commit that run made is kept on
        this machine (``kaos_lib.localrun``) and nothing is sent."""
        if localrun.local_commit(ref):
            held = localrun.keep_tag(repo, tag, ref)
            if held is not None:
                raise LakeFSError(f"create tag {tag} failed: the tag already exists in {repo} on this machine, at "
                                  f"{held}; a tag is never moved", 409)
            return
        self._call("POST", f"/repositories/{_q(repo)}/tags", json={"id": tag, "ref": ref},
                   what=f"create tag {tag}")

    # -- objects ---------------------------------------------------------
    def list_objects(self, repo: str, ref: str, prefix: str = "") -> Iterator[dict]:
        """Every object under ``prefix`` on ``ref``: dicts with ``path``, ``checksum``, ``size_bytes``."""
        for obj in self._pages(f"/repositories/{_q(repo)}/refs/{_q(ref)}/objects/ls", {"prefix": prefix}):
            if obj.get("path_type", "object") == "object":
                yield obj

    def download_object(self, repo: str, ref: str, path: str, dest: pathlib.Path) -> None:
        """Stream one object at ``ref`` (a commit id pins it) to ``dest``."""
        resp = self._call("GET", f"/repositories/{_q(repo)}/refs/{_q(ref)}/objects",
                          params={"path": path}, stream=True, what=f"download {path}")
        rundisk.make_dirs(dest.parent)
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)

    def upload_object(self, repo: str, branch: str, path: str, local: pathlib.Path) -> None:
        """Send one file as the body of the request, read from disk while it is sent: the memory an upload takes
        does not grow with the file (a form upload is built whole in memory first)."""
        with local.open("rb") as fh:
            # an empty file is sent as zero bytes with a length; a stream of no length would be sent in chunks
            body = fh if local.stat().st_size else b""
            self._call("POST", f"/repositories/{_q(repo)}/branches/{_q(branch)}/objects", params={"path": path},
                       data=body, headers={"Content-Type": "application/octet-stream"}, what=f"upload {path}")

    def copy_object(self, repo: str, branch: str, path: str, src_path: str, src_ref: str) -> None:
        """Put the object ``src_path`` of ``src_ref`` (a commit id pins it) on ``branch`` as ``path``, copied by the
        server inside the repository: the bytes are not sent again."""
        if localrun.local_commit(src_ref):
            raise _only_here(f"copy {src_path} to {path}", src_ref)
        self._call("POST", f"/repositories/{_q(repo)}/branches/{_q(branch)}/objects/copy",
                   params={"dest_path": path}, json={"src_path": src_path, "src_ref": src_ref},
                   what=f"copy {src_path} to {path}")

    def delete_object(self, repo: str, branch: str, path: str) -> None:
        self._call("DELETE", f"/repositories/{_q(repo)}/branches/{_q(branch)}/objects",
                   params={"path": path}, ok=(200, 204, 404), what=f"delete {path}")

    def commit(self, repo: str, branch: str, message: str, metadata: Optional[dict] = None,
               tolerate_empty: bool = False) -> str:
        """Commit the staged changes on ``branch``; returns the new commit id.

        With ``tolerate_empty`` a commit with nothing staged is a success returning the branch head.
        """
        try:
            resp = self._call("POST", f"/repositories/{_q(repo)}/branches/{_q(branch)}/commits",
                              json={"message": message, "metadata": _strs(metadata)}, what=f"commit on {branch}")
        except LakeFSError as exc:
            if tolerate_empty and _is_no_changes(exc):
                return self.branch_commit(repo, branch)
            raise
        return resp.json()["id"]

    # -- pull requests ---------------------------------------------------
    def create_pull(self, repo: str, source: str, destination: str, title: str, description: str = "") -> str:
        """Open a pull request source -> destination; returns its id."""
        resp = self._call("POST", f"/repositories/{_q(repo)}/pulls", json={
            "title": title, "description": description,
            "source_branch": source, "destination_branch": destination}, what="open pull request")
        return str(resp.json()["id"])
