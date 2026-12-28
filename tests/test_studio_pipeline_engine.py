"""The platform's pipeline engine on a laptop (PRD-HPC-1461 D-79 step 7): which release, a checked download, an
environment inside the repository, and `kaosctl render` / `kaosctl step run` going through it for an app that holds
no copy of the engine."""
import datetime as dt
import hashlib
import io
import pathlib
import zipfile

import pytest
import requests
import yaml

from kaos_lib import addresses, cli, support
from kaos_lib.errors import KaosLibError
from kaos_lib.studio import pipeline_engine as pe

import studio_helpers as h

WHEEL = "kaos_pipeline_engine-0.1.0-py3-none-any.whl"
URL = "https://packages.example/kaos-pipeline-engine/" + WHEEL

RENDER = '''import argparse, os, pathlib, sys
p = argparse.ArgumentParser(); p.add_argument("pipeline"); p.add_argument("--repo"); p.add_argument("--profile")
a = p.parse_args()
assert sys.flags.isolated, "the engine runs isolated from the app's folders"
out = pathlib.Path(a.repo) / "out"; out.mkdir(exist_ok=True)
(out / "raw-workflow-template.yaml").write_text("profile: %s\\nconfig: %s\\n" % (a.profile, os.environ["KUBECORE_CONFIG_DIR"]))
print("rendered by the fake engine")
'''
COMPOSE = '''import argparse, os
def main(argv):
    p = argparse.ArgumentParser(); p.add_argument("--output", required=True); p.add_argument("overrides", nargs="*")
    a = p.parse_args(argv)
    text = "summary:\\n  label: Data summary\\ndata:\\n  seed: 42\\nprofile: %s\\n" % os.environ["KUBECORE_SCHEMA_PROFILE"]
    for token in a.overrides:
        text += token.replace("=", ": ", 1) + "\\n"
    open(a.output, "w").write(text)
'''


def wheel_bytes() -> bytes:
    """A tiny wheel with the engine's layout and no dependencies, so it installs offline."""
    files = {
        "kaos_engine/__init__.py": "", "kaos_engine/render.py": RENDER,
        "kaos_pipeline_engine/__init__.py": "", "kaos_pipeline_engine/kubecore/__init__.py": "",
        "kaos_pipeline_engine/kubecore/compose.py": COMPOSE,
        "kaos_pipeline_engine-0.1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: kaos-pipeline-engine\nVersion: 0.1.0\n",
        "kaos_pipeline_engine-0.1.0.dist-info/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(f"{name},,\n" for name in files) + "kaos_pipeline_engine-0.1.0.dist-info/RECORD,,\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
        z.writestr("kaos_pipeline_engine-0.1.0.dist-info/RECORD", record)
    return buf.getvalue()


BODY = wheel_bytes()
SHA = hashlib.sha256(BODY).hexdigest()
PINNED = f"{URL}#sha256={SHA}"


class Server:
    """A stand-in for `requests.get`: serves the wheel and counts the downloads."""
    def __init__(self, body=BODY, status=200, error=None):
        self.body, self.status, self.error, self.calls = body, status, error, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        resp = requests.Response()
        resp.status_code, resp.raw = self.status, io.BytesIO(self.body)
        return resp


# ------------------------------------------------------------------------------------------------ which release

def test_the_flag_wins_then_the_environment_then_the_context_file(tmp_path):
    ctx = tmp_path / "pipeline-context.yaml"
    ctx.write_text(f"engine:\n  version: 0.1.0-dev.abc\n  wheel: {URL}\n  wheelSha256: {SHA}\n")
    assert pe.resolve_pin(PINNED, str(ctx), {}).source == "--engine-wheel"
    assert pe.resolve_pin(None, str(ctx), {pe.WHEEL_ENV: PINNED}).source == "$KAOS_ENGINE_WHEEL"
    pin = pe.resolve_pin(None, str(ctx), {})
    assert (pin.url, pin.sha256, pin.version, pin.wheel_name) == (URL, SHA, "0.1.0-dev.abc", WHEEL)


def test_a_context_wheel_may_carry_its_checksum_in_the_url(tmp_path):
    ctx = tmp_path / "c.yaml"
    ctx.write_text(f"engine:\n  wheel: '{PINNED}'\n")
    assert pe.resolve_pin(None, str(ctx), {}).sha256 == SHA


@pytest.mark.parametrize("text,said", [
    (URL, "needs its SHA-256"), (URL + "#sha256=abc", "needs its SHA-256"),
    ("http://packages.example/" + WHEEL + "#sha256=" + "0" * 64, "must be an https URL"),
    ("https://packages.example/engine.tar.gz#sha256=" + "0" * 64, "does not name a wheel"),
    ("/tmp/" + WHEEL + "#sha256=" + "0" * 64, "must be an https URL"),
])
def test_a_wheel_that_cannot_be_checked_is_refused(text, said):
    with pytest.raises(KaosLibError, match=said):
        pe.resolve_pin(text, None, {})


def test_a_release_that_names_an_engine_gives_it_when_nothing_else_does(monkeypatch):
    from kaos_lib import support
    named = {"wheel": URL, "sha256": "a" * 64, "version": "1.2.3"}
    monkeypatch.setattr(support, "packaged", lambda: {"version": "0.5.0", "engine": named})
    pin = pe.resolve_pin(None, None, {})
    assert (pin.url, pin.sha256, pin.version, pin.source) == (URL, "a" * 64, "1.2.3", "this kaos-lib release")
    assert pe.resolve_pin(URL + "#sha256=" + "b" * 64, None, {}).sha256 == "b" * 64, "a flag still wins"
    monkeypatch.setattr(support, "packaged", lambda: {"version": "0.5.0", "engine": {"wheel": URL, "sha256": "x"}})
    with pytest.raises(KaosLibError, match="this kaos-lib release: the engine wheel needs its SHA-256"):
        pe.resolve_pin(None, None, {})


def test_no_engine_says_how_to_give_one(tmp_path):
    with pytest.raises(KaosLibError, match="no pipeline engine: run `kaosctl login` for your platform once"):
        pe.resolve_pin(None, None, {})
    ctx = tmp_path / "c.yaml"
    ctx.write_text("kaosLib:\n  spec: kaos-lib==0.4.0\n")
    with pytest.raises(KaosLibError, match="--params-file"):
        pe.resolve_pin(None, str(ctx), {})


# ------------------------------------------------------------------------------------------------ from the platform

BASE = "https://lakefs.app.example.test"
HOST = "lakefs.app.example.test"
OTHER = "https://lakefs.other.example.test"
ENGINE = {"version": "0.7.0", "wheel": URL, "sha256": SHA, "interface": 1}
T0 = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.timezone.utc)
CLOCK = {"now": T0}                                   # the frozen clock; platform_app sets it to T0


def blob(engine=ENGINE):
    value = {"version": "0.6.0", "supported": ">=0.5", "recommended": "==0.6.0"}
    if engine is not None:
        value["engine"] = engine
    return value


def reading(state, engine=ENGINE, base=BASE):
    value = blob(engine) if state == "engine" else (blob(None) if state == "no-engine" else None)
    return lambda root: support.PlatformRead(state, base, engine if state == "engine" else None, None, value)


def never(root):
    pytest.fail("the platform was read")


@pytest.fixture
def platform_app(tmp_path, monkeypatch):
    """An app folder whose .kubecore/dataset-config.yaml names BASE, with the clock frozen at T0."""
    root = tmp_path / "app"
    (root / ".kubecore").mkdir(parents=True)
    (root / ".kubecore/dataset-config.yaml").write_text(f"lakefsUrl: {BASE}\n")
    CLOCK["now"] = T0
    monkeypatch.setattr(addresses, "now", lambda: CLOCK["now"])
    return root


def sign_in(base=BASE):
    addresses.save_platform(base, None, login=True)


def test_platform_pin_live_signed_in(platform_app, capsys):
    sign_in()
    pin = pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    assert (pin.url, pin.sha256, pin.version) == (URL, SHA, "0.7.0")
    engine, seen = addresses.cached_engine(BASE)
    assert engine["sha256"] == SHA and dt.datetime.fromisoformat(seen) == T0
    assert f"engine 0.7.0 from the platform at {HOST}" in capsys.readouterr().err
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    assert "from the platform" not in capsys.readouterr().err, "said once, while the engine stays the same"


def test_unknown_platform_not_trusted(platform_app):
    with pytest.raises(KaosLibError, match=f"the platform at {HOST} names engine 0.7.0; run `kaosctl login`"):
        pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    assert addresses.cached_engine(BASE) is None


def test_unreachable_uses_exact_base_cache(platform_app, capsys):
    sign_in()
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    CLOCK["now"] = T0 + dt.timedelta(hours=2)
    capsys.readouterr()
    pin = pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("unreachable"))
    assert pin.sha256 == SHA
    assert f"NOTE: platform {HOST} not reachable; using its engine 0.7.0 kept" in capsys.readouterr().err


def test_cache_is_per_platform(platform_app):
    sign_in(OTHER)
    addresses.save_platform(OTHER, blob())          # OTHER is also `last`
    assert addresses.cached_engine(OTHER)
    CLOCK["now"] = T0 + dt.timedelta(hours=2)
    with pytest.raises(KaosLibError, match="no pipeline engine"):
        pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("unreachable"))


def test_reachable_no_engine_ignores_cache(platform_app):
    sign_in()
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    CLOCK["now"] = T0 + dt.timedelta(hours=2)
    with pytest.raises(KaosLibError, match=f"your platform at {HOST} does not publish its pipeline engine yet"):
        pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("no-engine"))
    assert addresses.cached_engine(BASE) is None


def test_unreachable_save_keeps_engine(platform_app):
    sign_in()
    addresses.save_platform(BASE, blob())
    addresses.save_platform(BASE, None)
    assert addresses.cached_engine(BASE)[0]["sha256"] == SHA
    assert addresses.signed_in(BASE), "an offline read keeps the sign-in too"
    addresses.save_platform(BASE, blob(None))
    assert addresses.cached_engine(BASE) is None and addresses.signed_in(BASE)
    assert addresses.cached_recommended(BASE) == "==0.6.0"


def test_fresh_cache_skips_read(platform_app):
    sign_in()
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    CLOCK["now"] = T0 + dt.timedelta(minutes=5)
    assert pe.resolve_pin(None, None, {}, root=platform_app, reader=never).sha256 == SHA
    CLOCK["now"] = T0 + dt.timedelta(minutes=11)
    calls = []
    pe.resolve_pin(None, None, {}, root=platform_app,
                   reader=lambda root: calls.append(root) or reading("engine")(root))
    assert calls == [platform_app]


def test_a_cache_stamp_in_the_future_is_not_fresh(platform_app):
    """A clock that was wrong once must not make a kept engine fresh for as long as the stamp lies ahead."""
    sign_in()
    CLOCK["now"] = T0 + dt.timedelta(hours=1)
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))     # kept with a stamp 1 h ahead
    CLOCK["now"] = T0
    calls = []
    pe.resolve_pin(None, None, {}, root=platform_app,
                   reader=lambda root: calls.append(root) or reading("engine")(root))
    assert calls == [platform_app], "a future stamp is read again"


def test_offline_flag_uses_cache_only(platform_app, capsys):
    with pytest.raises(KaosLibError, match="no pipeline engine"):
        pe.resolve_pin(None, None, {}, root=platform_app, offline=True, reader=never)
    sign_in()
    pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine"))
    CLOCK["now"] = T0 + dt.timedelta(days=3)
    capsys.readouterr()
    assert pe.resolve_pin(None, None, {}, root=platform_app, offline=True, reader=never).sha256 == SHA
    assert "0.7.0" in capsys.readouterr().err, "one line names the kept engine and its date"


def test_interface_too_new(platform_app):
    sign_in()
    with pytest.raises(KaosLibError, match="needs a newer kaosctl: run `kaosctl upgrade`"):
        pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine", dict(ENGINE, interface=2)))
    with pytest.raises(KaosLibError, match="kaosctl upgrade"):     # and from the cache it kept
        pe.resolve_pin(None, None, {}, root=platform_app, offline=True, reader=never)
    CLOCK["now"] = T0 + dt.timedelta(hours=1)
    no_interface = {k: v for k, v in ENGINE.items() if k != "interface"}
    assert pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine", no_interface)).sha256 == SHA


def test_flag_env_context_still_win(platform_app, tmp_path):
    ctx = tmp_path / "pipeline-context.yaml"
    ctx.write_text(f"engine:\n  version: 0.1.0-dev.abc\n  wheel: {URL}\n  wheelSha256: {SHA}\n")
    assert pe.resolve_pin(PINNED, None, {}, root=platform_app, reader=never).source == "--engine-wheel"
    assert pe.resolve_pin(None, None, {pe.WHEEL_ENV: PINNED}, root=platform_app, reader=never).source == \
        "$KAOS_ENGINE_WHEEL"
    assert pe.resolve_pin(None, str(ctx), {}, root=platform_app, reader=never).version == "0.1.0-dev.abc"


def test_context_configmap_unwrapped(tmp_path):
    inner = f"engine:\n  version: 0.2.0\n  wheel: {URL}\n  wheelSha256: {SHA}\n"
    ctx = tmp_path / "cm.yaml"
    ctx.write_text(yaml.safe_dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "pipeline-context"},
                                   "data": {"context.yaml": inner}}))
    assert pe.resolve_pin(None, str(ctx), {}).version == "0.2.0"


def test_context_without_engine_falls_through(platform_app, tmp_path):
    sign_in()
    ctx = tmp_path / "c.yaml"
    ctx.write_text("kaosLib:\n  spec: kaos-lib==0.4.0\n")
    pin = pe.resolve_pin(None, str(ctx), {}, root=platform_app, reader=reading("engine"))
    assert pin.version == "0.7.0" and HOST in pin.source


def test_packaged_release_pin_last(platform_app, monkeypatch):
    named = {"wheel": URL, "sha256": "a" * 64, "version": "1.2.3"}
    monkeypatch.setattr(support, "packaged", lambda: {"version": "0.5.0", "engine": named})
    assert pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("unreachable")).version == "1.2.3"
    sign_in()
    assert pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("engine")).version == "0.7.0"


def test_no_platform_no_cache_message(platform_app):
    with pytest.raises(KaosLibError) as err:
        pe.resolve_pin(None, None, {}, root=platform_app, reader=reading("unreachable", base=None))
    assert "kaosctl login" in str(err.value) and "--params-file" in str(err.value)


def test_offline_flag_on_render_and_step_run():
    parser = cli.build_parser()
    assert parser.parse_args(["render", ".", "--offline"]).offline is True
    assert parser.parse_args(["step", "run", "s", ".", "--offline"]).offline is True
    assert parser.parse_args(["render", "."]).offline is False


# ------------------------------------------------------------------------------------------------ the download

def test_the_wheel_is_downloaded_once_checked_and_kept_inside_the_repository(tmp_path):
    home, server = pe.engine_home(tmp_path), Server()
    pin = pe.resolve_pin(PINNED, None, {})
    wheel = pe.fetch(pin, home, server)
    assert wheel == tmp_path / ".kaos/engine/wheels" / SHA / WHEEL and wheel.read_bytes() == BODY
    assert (home / ".gitignore").read_text() == "*\n"
    assert pe.fetch(pin, home, server) == wheel and len(server.calls) == 1, "the second time nothing is downloaded"


def test_a_wrong_checksum_installs_nothing_and_keeps_nothing(tmp_path):
    home = pe.engine_home(tmp_path)
    pin = pe.resolve_pin(PINNED, None, {})
    with pytest.raises(KaosLibError, match="has SHA-256 .* Nothing was installed"):
        pe.fetch(pin, home, Server(body=BODY + b"tampered"))
    assert not list((home / "wheels").rglob("*.whl")) and not list((home / "wheels").rglob("*.part"))


def test_a_kept_wheel_that_was_altered_is_downloaded_again(tmp_path):
    home, server = pe.engine_home(tmp_path), Server()
    pin = pe.resolve_pin(PINNED, None, {})
    wheel = pe.fetch(pin, home, server)
    wheel.write_bytes(b"altered")
    assert pe.fetch(pin, home, server).read_bytes() == BODY and len(server.calls) == 2


def test_a_failed_download_says_so_plainly(tmp_path):
    home, pin = pe.engine_home(tmp_path), pe.resolve_pin(PINNED, None, {})
    with pytest.raises(KaosLibError, match="HTTP 404"):
        pe.fetch(pin, home, Server(status=404))
    with pytest.raises(KaosLibError, match="cannot download.*ConnectionError"):
        pe.fetch(pin, home, Server(error=requests.ConnectionError("no route")))


def test_a_failed_engine_setup_names_the_reason_and_shows_the_installer_output(tmp_path, monkeypatch):
    from kaos_lib.studio import pyenv
    failed = pyenv.EnvResult("failed", "3.11.9", "installing the dependencies failed (output below)",
                             "error: No solution found when resolving dependencies: hera>=5.16")
    monkeypatch.setattr(pyenv, "ensure_env", lambda *a, **k: failed)
    with pytest.raises(KaosLibError) as err:
        pe.ensure(tmp_path, pe.resolve_pin(PINNED, None, {}), None, Server())
    text = str(err.value)
    assert "cannot set up the pipeline engine" in text
    assert "installing the dependencies failed" in text and "No solution found" in text


def test_a_download_that_is_too_large_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(pe, "MAX_WHEEL_BYTES", 10)
    with pytest.raises(KaosLibError, match="larger than"):
        pe.fetch(pe.resolve_pin(PINNED, None, {}), pe.engine_home(tmp_path), Server())


# ------------------------------------------------------------------------------------------------ profile, commands

def test_the_profile_is_the_flag_the_environment_or_read_from_the_config(tmp_path):
    assert pe.profile_of(tmp_path, None, {}) == "hera"
    (tmp_path / "config").mkdir()
    (tmp_path / "config/quantization.yaml").write_text("quantization: {}\n")
    assert pe.profile_of(tmp_path, None, {}) == "yolo"
    assert pe.profile_of(tmp_path, "hera", {}) == "hera"
    assert pe.profile_of(tmp_path, None, {pe.PROFILE_ENV: "hera"}) == "hera"
    with pytest.raises(KaosLibError, match="unknown profile"):
        pe.profile_of(tmp_path, "nope", {})


def test_the_engine_always_runs_isolated_from_the_apps_folders(tmp_path):
    py = tmp_path / "python"
    assert pe.render_command(py, "hera")[1:4] == ["-I", "-m", "kaos_engine.render"]
    cmd = pe.compose_command(py, ["train.epochs=5"], tmp_path / "params.yaml")
    assert cmd[1:3] == ["-I", "-c"] and cmd[-3:] == ["train.epochs=5", "--output", str(tmp_path / "params.yaml")]


# ------------------------------------------------------------------------------------------------ end to end

@pytest.fixture
def app(tmp_path, monkeypatch):
    """An app as the new templates ship it: pipeline.py, config/ and steps/, and no kubecore/ folder."""
    root = h.template_repo(tmp_path / "app")
    for rel in ("kubecore/compose.py", "kubecore/__init__.py", "steps/compose_and_validate/Dockerfile"):
        (root / rel).unlink()
    (root / "kubecore").rmdir()
    (root / "steps/compose_and_validate").rmdir()
    (root / "config").mkdir()
    h.fake_venv(root / "steps/data_summary")
    server = Server()
    monkeypatch.setattr(pe.requests, "get", server)
    monkeypatch.setenv(pe.WHEEL_ENV, PINNED)
    monkeypatch.delenv(pe.PROFILE_ENV, raising=False)
    return root


def test_kaosctl_render_fetches_the_pinned_engine_and_renders_with_it(app, capsys):
    assert cli.main(["render", str(app)]) == 0
    out = capsys.readouterr().out
    assert "rendered by the fake engine" in out and "Rendered: out/raw-workflow-template.yaml" in out
    raw = (app / "out/raw-workflow-template.yaml").read_text()
    assert "profile: hera" in raw and f"config: {app / 'config'}" in raw
    assert (app / ".kaos/engine/.venv/pyvenv.cfg").is_file(), "the engine lives inside the repository"
    assert cli.main(["render", str(app), "--profile", "yolo"]) == 0
    assert "profile: yolo" in (app / "out/raw-workflow-template.yaml").read_text()
    assert "ready in .kaos/engine" not in capsys.readouterr().out, "the second run sets nothing up"


def test_kaosctl_step_run_composes_with_the_engine_when_the_app_has_no_copy(app, capsys):
    assert cli.main(["step", "run", "data-summary", str(app), "--set", "data.seed=7"]) == 0
    assert "Data summary: seed=42" in capsys.readouterr().out, "the step ran on the engine's composed params"
    params = (app / ".kaos/local/params.yaml").read_text()
    assert "profile: hera" in params and "data.seed: 7" in params, "composed by the engine, with the override"


def test_kaosctl_render_needs_a_pipeline(tmp_path, capsys):
    assert cli.main(["render", str(tmp_path)]) == 1
    assert "has no pipeline.py" in capsys.readouterr().err
