"""Unit tests for the workstation remote-CLI layer.

Covers the pure pieces of :mod:`scriptit_cli.remote` and
:mod:`scriptit_cli.remote_auth`: shell-wrapper construction, exit-sentinel
parsing, SSE framing, the profile credential store, per-profile state, and
sandbox detection. Transport behavior (dispatch and SSE collection against a
live deployment) needs an account, so it is exercised by hand before release.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import threading
import time

import pytest

from scriptit_cli import client, errors, remote, remote_auth, util

SENTINEL = "__SCRIPTIT_CLI_EXIT_deadbeefdeadbeef__:"
LOG_PATH = "data_files/.scriptit-cli-deadbeefdeadbeef.log"


# ---------------------------------------------------------------------------
# build_shell_wrapper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "echo a; echo b",
        "echo $HOME",
        "echo `date`",
        "echo hi # comment",
        "echo trailing\\",
        "line1\nline2",
        'echo "q u o"',
    ],
)
def test_every_command_reports_its_real_exit_code(command: str) -> None:
    """Exit codes are forwarded verbatim, whatever the command looks like.

    An `&&`/`||` sentinel can only say 0-or-1, so a tool whose 2 means
    something different from its 1 was indistinguishable from a plain failure.
    """
    wrapped = remote.build_shell_wrapper(command, SENTINEL, LOG_PATH)
    assert wrapped.startswith("printf %s ")
    payload = base64.b64decode(wrapped.split()[2]).decode("utf-8")
    assert command in payload  # verbatim, never re-quoted
    assert f"{SENTINEL}%d" in payload and '"$?"' in payload
    assert payload.endswith(f") | tee {LOG_PATH}")
    assert "\n" not in wrapped  # the dispatched string stays single-line


def test_the_tee_stays_out_of_the_block_data_dir() -> None:
    """A block's `files_written` is a before/after diff of the session's
    `data_files/`, so a log tee'd there is reported as a file the user's script
    wrote — on every run made through this client. The run dir is the other
    subtree the file API exposes, and nothing diffs it."""
    assert not remote.RemoteClient._LOG_PATH.startswith("data_files/")
    assert remote.RemoteClient._LOG_PATH.startswith("scriptit/")
    # The wrapper creates whatever directory the path names — a `tee` into a
    # missing directory fails, and recovery would silently stop working.
    wrapped = remote.build_shell_wrapper("echo hi", SENTINEL, "somedir/x.log")
    payload = base64.b64decode(wrapped.split()[2]).decode("utf-8")
    assert payload.startswith("mkdir -p somedir")


def test_dispatched_string_names_the_command_for_the_transcript() -> None:
    """The payload is base64, so the app would otherwise show nothing about
    what ran. The comment is the only readable part, and must stay inert."""
    wrapped = remote.build_shell_wrapper("scriptit start weekly-report", SENTINEL, LOG_PATH)
    assert wrapped.endswith("# scriptit start weekly-report")
    assert "$" not in wrapped  # nothing for the outer expansion pass to find


@pytest.mark.parametrize(
    "hostile",
    ["echo $(id)", "echo `id`", 'echo "x"', "echo a\\", "rm -rf / # ;", "a\nb"],
)
def test_ui_comment_cannot_carry_shell_syntax(hostile: str) -> None:
    """The comment puts command text back into the dispatched string, which is
    the one place user input could act again."""
    comment = remote._ui_comment(hostile)
    assert not (set(comment) & set("$`\\\"'();|&<>\n"))


# ---------------------------------------------------------------------------
# split_exit_sentinel
# ---------------------------------------------------------------------------


def test_split_exit_sentinel_reads_code_and_strips_tail() -> None:
    raw = f"line1\nline2\n{SENTINEL}7\n"
    output, code = remote.split_exit_sentinel(raw, SENTINEL)
    assert output == "line1\nline2"
    assert code == 7


def test_split_exit_sentinel_missing_means_unknown() -> None:
    output, code = remote.split_exit_sentinel("truncated output...", SENTINEL)
    assert code is None
    assert output == "truncated output..."


def test_split_exit_sentinel_ignores_trailing_noise() -> None:
    # Late background output flushed after the sentinel line must not be
    # folded into the exit code (0 + "42" is 0, not 42).
    raw = f"work done\n{SENTINEL}0\n[background] thread 42 closed\n"
    _, code = remote.split_exit_sentinel(raw, SENTINEL)
    assert code == 0


def test_split_exit_sentinel_ignores_forged_prefix() -> None:
    forged = "__SCRIPTIT_CLI_EXIT_0000000000000000__:0"
    raw = f"{forged}\nreal output\n{SENTINEL}1\n"
    output, code = remote.split_exit_sentinel(raw, SENTINEL)
    assert code == 1
    assert forged in output


# ---------------------------------------------------------------------------
# Keycloak device grant (PKCE)
# ---------------------------------------------------------------------------


def test_pkce_pair_is_rfc7636_s256() -> None:
    """The platform's Keycloak client pins a PKCE method, and Keycloak enforces
    it on the device endpoint too — a wrong pair fails only at token exchange,
    long after the user has approved."""
    import base64
    import hashlib

    verifier, challenge = remote_auth._pkce_pair()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode()
    )
    assert challenge == expected
    assert 43 <= len(verifier) <= 128
    assert "=" not in verifier and "=" not in challenge
    assert remote_auth._pkce_pair()[0] != verifier  # fresh per login


# ---------------------------------------------------------------------------
# interrupt handling
# ---------------------------------------------------------------------------


def test_interrupt_reports_cleanly_not_as_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Ctrl-C returns 130 promptly even when the SSE socket is still reading."""
    cleanup = threading.Event()

    def lines():
        yield from _sse("session_snapshot", {"rows": []}, "1")
        cleanup.wait(5)

    response = _EventResponse(lines)
    response.close = lambda: cleanup.wait(5)
    client = _client_for_stream_test(monkeypatch, lambda *a, **k: response)

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    client.request = interrupt
    monkeypatch.setattr(remote, "load_credentials", lambda: {"api_url": "http://x"})
    monkeypatch.setattr(remote, "RemoteClient", lambda *a, **k: client)
    start = time.monotonic()
    try:
        code = remote.remote_dispatch_if_applicable(["status", "run-1"])
    finally:
        cleanup.set()
    assert time.monotonic() - start < 1
    assert code == remote.INTERRUPTED_EXIT_CODE == 130
    err = capsys.readouterr().err
    assert "interrupted" in err and "still be running" in err
    assert "Traceback" not in err


# ---------------------------------------------------------------------------
# SSE framing
# ---------------------------------------------------------------------------


def test_iter_sse_events_frames_and_multiline_data() -> None:
    stream = [
        b": keepalive",
        b"",
        b"id: 42",
        b"event: session_update",
        b'data: {"a":',
        b"data: 1}",
        b"",
        b"event: message_complete",
        b"data: {}",
        b"",
    ]
    events = list(remote._iter_sse_events(iter(stream)))
    assert events[0][0] == "session_update"
    assert json.loads(events[0][1]) == {"a": 1}
    assert events[0][2] == "42"
    assert events[1] == ("message_complete", "{}", None)


# ---------------------------------------------------------------------------
# message ids
# ---------------------------------------------------------------------------


def test_make_message_id_shape() -> None:
    mid = remote.make_message_id()
    assert mid.startswith("msg_")
    body = mid[len("msg_") :]
    assert len(body) == 26
    int(body[:12], 16)  # 12 hex chars encoding the time component


# ---------------------------------------------------------------------------
# credential store (profiles) + state
# ---------------------------------------------------------------------------


def _mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_flat_store_migrates_to_default_profile() -> None:
    path = remote_auth.credentials_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"api_url": "http://flat", "refresh_token": "r"}, f)
    creds = remote_auth.load_credentials()
    assert creds is not None
    assert creds["api_url"] == "http://flat"
    assert creds["profile"] == remote_auth.DEFAULT_PROFILE


def test_profiles_roundtrip_and_switching(monkeypatch: pytest.MonkeyPatch) -> None:
    def loaded() -> dict:
        creds = remote_auth.load_credentials()
        assert creds is not None
        return creds

    remote_auth.save_credentials({"api_url": "http://a"}, profile="a")
    remote_auth.save_credentials({"api_url": "http://b"}, profile="b")
    assert remote_auth.current_profile_name() == "b"  # last save wins
    assert loaded()["api_url"] == "http://b"
    assert remote_auth.set_current_profile("a")
    assert loaded()["api_url"] == "http://a"
    monkeypatch.setenv(remote_auth.ENV_PROFILE, "b")
    assert loaded()["api_url"] == "http://b"
    monkeypatch.delenv(remote_auth.ENV_PROFILE)
    assert not remote_auth.set_current_profile("missing")
    assert remote_auth.delete_credentials(profile="b")
    assert sorted(remote_auth.list_profiles()) == ["a"]
    assert _mode(remote_auth.credentials_path()) == 0o600


def test_state_is_keyed_per_profile_and_0600() -> None:
    remote.update_state("a:http://x", sandbox_id="s1")
    remote.update_state("b:http://x", sandbox_id="s2")
    assert remote.load_state("a:http://x")["sandbox_id"] == "s1"
    assert remote.load_state("b:http://x")["sandbox_id"] == "s2"
    assert remote.load_state("c:http://x") == {}
    assert _mode(remote._state_path()) == 0o600


# ---------------------------------------------------------------------------
# dispatch routing
# ---------------------------------------------------------------------------


def test_routing_depends_on_the_verb_not_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This client never runs automation itself, so a verb it does not answer
    is always forwarded. Gating that on Script.it's environment variables — as
    an install that shares a machine with the sandbox CLI might — would stop
    forwarding for anyone whose shell exports them."""
    monkeypatch.setenv("SCRIPTIT_API_URL", "http://backend:8000")
    monkeypatch.setenv("SCRIPTIT_LOCAL", "1")
    monkeypatch.setattr(remote, "load_credentials", lambda: {"api_url": "http://x"})
    forwarded = []

    class _Client:
        def shell(self, command: str):
            forwarded.append(command)
            return ("", 0)

    monkeypatch.setattr(remote, "RemoteClient", lambda *a, **k: _Client())

    assert remote.remote_dispatch_if_applicable([]) is None
    assert remote.remote_dispatch_if_applicable(["auth", "status"]) is None
    assert remote.remote_dispatch_if_applicable(["start", "my script"]) == 0
    assert forwarded == ["scriptit start 'my script'"]


# ---------------------------------------------------------------------------
# keycloak device login
# ---------------------------------------------------------------------------


def test_device_login_requests_openid_and_prefers_id_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend checks ``aud == KEYCLOAK_CLIENT_ID``. Keycloak puts the
    client in ``aud`` on the ID token only — its access token carries no
    matching audience — so a login that hands back the access token is
    rejected *after* the user has already approved in the browser."""
    seen: dict = {}

    class _Resp:
        def __init__(self, code, body):
            self.status_code, self._body, self.text = code, body, json.dumps(body)

        def json(self):
            return self._body

    def fake_post(url, data=None, timeout=None, **kw):
        if url.endswith("/auth/device"):
            seen["device"] = data
            return _Resp(
                200,
                {
                    "device_code": "D",
                    "user_code": "U",
                    "verification_uri": "http://kc/device",
                    "interval": 0,
                    "expires_in": 60,
                },
            )
        seen["token"] = data
        return _Resp(
            200,
            {
                "access_token": "ACCESS",
                "id_token": "IDTOK",
                "refresh_token": "R",
                "expires_in": 300,
            },
        )

    monkeypatch.setattr(remote_auth.requests, "post", fake_post)
    monkeypatch.setattr(remote_auth.time, "sleep", lambda _s: None)

    creds = remote_auth.keycloak_device_login("http://kc", "scriptit", "scriptit-web")

    assert seen["device"]["scope"] == "openid"  # else no id_token is issued
    assert seen["device"]["code_challenge_method"] == "S256"
    assert seen["token"]["code_verifier"]
    assert creds["id_token"] == "IDTOK"  # NOT the access token
    assert creds["mode"] == "keycloak"


# ---------------------------------------------------------------------------
# Sandbox-assembled session context
# ---------------------------------------------------------------------------


def test_agent_context_posts_live_data_to_the_authenticated_sandbox_proxy() -> None:
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    seen = {}
    context_data = {
        "session_id": "ses_42",
        "session_url": None,
        "minimum_sandbox_version": "0.2.0",
    }

    class _Response:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "schema_version": 1,
                "revision": "abc123",
                "instructions": "sandbox instructions",
                "markdown": "sandbox markdown",
            }

    def fake_request(method, path, **kwargs):
        seen.update({"method": method, "path": path, **kwargs})
        return _Response()

    client.request = fake_request
    assert client.agent_context("sbx_1", context_data)["markdown"] == "sandbox markdown"
    assert seen == {
        "method": "POST",
        "path": "/api/v1/sandbox/sbx_1/proxy/agent-context",
        "json": context_data,
        "wake_on_503": False,
        "timeout": 30,
    }


def test_agent_context_is_required_unless_context_was_explicitly_disabled() -> None:
    client = remote.RemoteClient.__new__(remote.RemoteClient)

    class _Response:
        status_code = 404
        text = "not found"

        def json(self):
            raise ValueError("not JSON")

    client.request = lambda *args, **kwargs: _Response()
    with pytest.raises(remote.RemoteError, match="agent context unavailable"):
        client.agent_context("sbx_1", {})


class _FakeClient:
    service_account = None
    service_account_id = None

    def __init__(self, app_url: str) -> None:
        self.app_url = app_url
        self.state_key = "test"
        self.context_data = None
        self.attribution_calls = []

    def ensure_session_attribution(self, sandbox_id, session_id):
        self.attribution_calls.append((sandbox_id, session_id))
        return "codex"

    def agent_context(self, sandbox_id, context_data):
        self.context_data = context_data
        return {
            "schema_version": 1,
            "revision": "abc123",
            "instructions": "owned by sandbox",
            "markdown": "SERVER-RENDERED CONTEXT",
            **context_data,
        }


def test_context_bundle_sends_only_client_owned_fields() -> None:
    from scriptit_cli import commands

    client = _FakeClient("https://app.example.test")
    bundle = commands._fetch_context_bundle(client, "sbx_1", "ses_42")

    # The sandbox owns integrations, skills, its own version, and the
    # connect URL; the client contributes only these three fields.
    assert client.context_data == {
        "session_id": "ses_42",
        "session_url": "https://app.example.test/app/s/ses_42",
        "minimum_sandbox_version": commands.MIN_SANDBOX_CLI_VERSION,
    }
    assert bundle["markdown"] == "SERVER-RENDERED CONTEXT"


def test_session_urls_require_an_authoritative_app_origin() -> None:
    from scriptit_cli import commands

    links = commands._session_urls(_FakeClient("https://app.example.test"), "ses_42")
    assert links["session_url"] == "https://app.example.test/app/s/ses_42"
    assert commands._session_urls(_FakeClient(""), "ses_42")["session_url"] is None
    assert (
        commands._session_urls(_FakeClient("https://app.example.test"), None)["session_url"] is None
    )


def test_context_command_uses_current_session_and_renders_sandbox_markdown(
    monkeypatch, capsys
) -> None:
    from scriptit_cli import commands

    fake = _FakeClient("https://app.example.test")
    fake.ensure_sandbox = lambda: "sbx_1"
    fake.anchor = lambda: ("ses_42", "sbx_1", "state")
    fake.session_exists = lambda sandbox_id, session_id: True
    monkeypatch.setattr(commands, "_client_or_exit", lambda: fake)

    commands.show_context()
    assert capsys.readouterr().out == "SERVER-RENDERED CONTEXT\n"
    assert fake.attribution_calls == [("sbx_1", "ses_42")]


def test_context_command_requires_an_explicit_current_session(monkeypatch, capsys) -> None:
    from scriptit_cli import commands

    fake = _FakeClient("https://app.example.test")
    fake.ensure_sandbox = lambda: "sbx_1"
    fake.anchor = lambda: (None, None, "none")
    monkeypatch.setattr(commands, "_client_or_exit", lambda: fake)

    with pytest.raises(SystemExit):
        commands.show_context()
    assert "scriptit session new" in capsys.readouterr().err


SESSION_DIR = "/workspaces/user_u1/.sessions/ses_42"


def _client_for_fs_paths(monkeypatch, session_id="ses_42", source="state", exists=True):
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client._cached_user_id = "u1"
    monkeypatch.setattr(
        remote.RemoteClient,
        "anchor",
        lambda self: (session_id, "sbx_1", source if session_id else "none"),
    )
    monkeypatch.setattr(remote.RemoteClient, "session_exists", lambda self, sandbox_id, sid: exists)
    return client


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("data_files/weather/output.html", f"{SESSION_DIR}/data_files/weather/output.html"),
        ("./scriptit/run.log", f"{SESSION_DIR}/scriptit/run.log"),
        ("data_files/../scriptit/run.log", f"{SESSION_DIR}/scriptit/run.log"),
        ("../ses_7/data_files/a.txt", "/workspaces/user_u1/.sessions/ses_7/data_files/a.txt"),
        ("workspaces/ws/team/script", "/workspaces/ws/team/script"),
        ("./workspaces/ws/SKILL.md", "/workspaces/ws/SKILL.md"),
        ("/workspaces/ws/team/script", "/workspaces/ws/team/script"),
    ],
)
def test_fs_paths_resolve_where_exec_runs(monkeypatch, path: str, expected: str) -> None:
    """`exec` runs in the session's directory and the context tells agents to
    use relative paths there, so a relative `fs` path names the same file. The
    session's workspaces/ is the canonical tree mounted in place, and the file
    API takes only the canonical form."""
    client = _client_for_fs_paths(monkeypatch)

    assert client.resolve_fs_path("sbx_1", path) == expected


def test_workspace_paths_need_no_session(monkeypatch) -> None:
    client = _client_for_fs_paths(monkeypatch, session_id=None)
    client._cached_user_id = None
    monkeypatch.setattr(
        remote.RemoteClient, "request", lambda *a, **k: pytest.fail("no lookup needed")
    )

    assert client.resolve_fs_path("sbx_1", "workspaces/ws/a.md") == "/workspaces/ws/a.md"


def test_session_relative_path_without_a_session_says_how_to_get_one(monkeypatch) -> None:
    client = _client_for_fs_paths(monkeypatch, session_id=None)

    with pytest.raises(remote.RemoteError, match="scriptit session new"):
        client.resolve_fs_path("sbx_1", "data_files/a.txt")


def test_a_session_that_is_gone_is_not_written_into(monkeypatch) -> None:
    """`exec` would replace it with a new session, so a file put in the old
    one's directory would be out of its reach."""
    client = _client_for_fs_paths(monkeypatch, exists=False)

    with pytest.raises(remote.RemoteError, match=r"ses_42 no longer exists.*scriptit session new"):
        client.resolve_fs_path("sbx_1", "data_files/a.txt")


def test_a_named_session_that_is_not_in_the_sandbox_is_reported(monkeypatch) -> None:
    client = _client_for_fs_paths(monkeypatch, source="env", exists=False)

    with pytest.raises(
        remote.RemoteError, match=f"ses_42 \\(from {remote.ENV_SESSION}\\) not found"
    ):
        client.resolve_fs_path("sbx_1", "data_files/a.txt")


def test_fs_paths_follow_the_session_named_for_the_invocation(monkeypatch) -> None:
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.profile, client.api_url = "default", "http://x"
    client.state_key = "default:http://x"
    client._cached_user_id = "u1"
    remote.update_state(client.state_key, session_id="ses_sticky", sandbox_id="sb")
    monkeypatch.setenv(remote.ENV_SESSION, "ses_task")
    monkeypatch.setattr(
        remote.RemoteClient, "session_exists", lambda self, sandbox_id, sid: sid == "ses_task"
    )

    assert client.resolve_fs_path("sbx_1", "data_files/a.txt") == (
        "/workspaces/user_u1/.sessions/ses_task/data_files/a.txt"
    )


@pytest.mark.parametrize(
    ("remote_path", "sent"),
    [
        ("workspaces/ws/report.csv", "/workspaces/ws/report.csv"),
        ("data_files/report.csv", f"{SESSION_DIR}/data_files/report.csv"),
    ],
)
def test_fs_push_sends_and_reports_the_resolved_remote_path(
    monkeypatch, capsys, remote_path: str, sent: str
) -> None:
    from scriptit_cli import commands

    calls: list[tuple[str, str, str]] = []
    client = _client_for_fs_paths(monkeypatch)
    monkeypatch.setattr(remote.RemoteClient, "ensure_sandbox", lambda self: "sbx_1")
    monkeypatch.setattr(
        remote.RemoteClient,
        "fs_upload",
        lambda self, sandbox_id, path, local: calls.append((sandbox_id, path, local)),
    )
    monkeypatch.setattr(commands, "_client_or_exit", lambda: client)

    commands.FsCommands().push("report.csv", remote_path)

    assert calls == [("sbx_1", sent, "report.csv")]
    assert capsys.readouterr().out == f"Pushed report.csv -> {sent}\n"


@pytest.mark.parametrize(
    ("initialized", "new_session_body"),
    [
        pytest.param(
            {"protocolVersion": 1, "agentCapabilities": {}},
            {"cwd": "/workspaces", "mcpServers": []},
            id="v1-bridge",
        ),
        pytest.param({"initialized": True}, {}, id="v2-bridge"),
    ],
)
def test_session_new_only_creates_the_session(
    monkeypatch, capsys, initialized, new_session_body
) -> None:
    """The `/session/new` body follows the bridge `/initialize` reveals: a v1
    bridge requires the ACP session fields, and a v2 bridge refuses them."""
    from scriptit_cli import commands

    calls = []

    class _SessionClient(remote.RemoteClient):
        state_key = "test"

        def __init__(self, **_):
            pass

        @staticmethod
        def ensure_sandbox():
            return "sbx_1"

        @staticmethod
        def request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            if path.endswith("/initialize"):
                return _json_response(initialized)
            return _json_response({"sessionId": "ses_42"})

        @staticmethod
        def agent_context(*args, **kwargs):
            raise AssertionError("session new must not fetch context")

    monkeypatch.setattr(commands, "_client_or_exit", _SessionClient)
    monkeypatch.setattr(remote, "detect_client", lambda: None)
    monkeypatch.setattr(commands, "update_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(commands.analytics, "track", lambda *args, **kwargs: None)

    commands.SessionCommands().new()
    assert capsys.readouterr().out == "Anchor session: ses_42 (sandbox sbx_1)\n"
    assert calls[1] == (
        "POST",
        "/api/v1/sandbox/sbx_1/proxy/session/new",
        {"json": new_session_body, "timeout": 60},
    )


def test_the_client_owns_no_agent_behavior_prompt() -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "scriptit_cli" / "commands.py").read_text()
    for marker in (
        "sticky Script.it session",
        "Professional objectivity",
        "Link the active script",
    ):
        assert marker not in source


# ---------------------------------------------------------------------------
# exec options: --cwd / --timeout
# ---------------------------------------------------------------------------


def test_exec_options_parse_before_the_separator() -> None:
    """Only what precedes `--` is ours; the command keeps its own flags, or a
    wrapped tool loses the arguments it was invoked for."""
    args, cwd, timeout, help_requested = remote._parse_exec_options(
        ["--cwd", "/workspaces/w", "--timeout", "30", "--", "pytest", "--timeout", "5"]
    )
    assert args == ["pytest", "--timeout", "5"]
    assert cwd == "/workspaces/w" and timeout == 30.0 and not help_requested

    assert remote._parse_exec_options(["--cwd=/w", "--", "ls"]) == (["ls"], "/w", None, False)
    assert remote._parse_exec_options(["ls", "-la"]) == (["ls", "-la"], None, None, False)
    with pytest.raises(remote.RemoteError):
        remote._parse_exec_options(["--timeout", "soon", "--", "ls"])
    with pytest.raises(remote.RemoteError):
        remote._parse_exec_options(["--timeout", "0", "--", "ls"])


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_exec_help_is_local_only_in_the_option_prefix(flag, monkeypatch, capsys) -> None:
    monkeypatch.setattr(remote, "RemoteClient", lambda: pytest.fail("help tried to connect"))
    assert remote.remote_exec([flag]) == 0
    assert "usage: scriptit exec" in capsys.readouterr().out
    assert remote.remote_exec(["--cwd", "/workspaces/w", flag, "--", "echo"]) == 0
    assert "usage: scriptit exec" in capsys.readouterr().out

    calls = []

    class Client:
        def __init__(self, **_):
            pass

        def shell(self, command, **kwargs):
            calls.append(command)
            return "", 0

    monkeypatch.setattr(remote, "RemoteClient", Client)
    assert remote.remote_exec(["--", flag]) == 0
    assert remote.remote_exec(["echo", flag]) == 0
    assert calls == [flag, f"echo {flag}"]


def test_cwd_change_stays_inside_the_teed_subshell() -> None:
    """The tee path is relative to the session directory. A `cd` that escaped
    the subshell would write the log somewhere the recovery read never looks,
    silently disabling over-cap output recovery."""
    wrapped = remote.build_shell_wrapper(
        remote.apply_cwd("ls", "/workspaces/my project"), SENTINEL, LOG_PATH
    )
    script = base64.b64decode(wrapped.split()[2]).decode()
    assert script.index("cd '/workspaces/my project'") < script.index("| tee")
    assert script.rstrip().endswith(f"| tee {LOG_PATH}")
    assert "exit 1" in script  # a failed cd must not run the command elsewhere


def test_timeout_bounds_the_command_in_the_sandbox() -> None:
    """A local timeout only stops waiting — the command keeps running there.
    The limit has to be applied sandbox-side, and its 124 reported exactly."""
    wrapped = remote.build_shell_wrapper("sleep 99", SENTINEL, LOG_PATH, timeout_s=5)
    script = base64.b64decode(wrapped.split()[2]).decode()
    assert "timeout 5 bash <<'__SCRIPTIT_CMD_" in script
    assert "sleep 99" in script
    # Real $? sentinel (not the &&/|| binary one), else 124 is reported as 1.
    assert '%d\\n\' "$?"' in script


def test_timeout_payload_survives_hostile_command_text() -> None:
    """A quoted heredoc passes the command through unexpanded; the tag is
    per-call random so command text cannot close it early."""
    nasty = "echo \"$HOME\" `id` '__SCRIPTIT_CMD__' # trailing"
    wrapped = remote.build_shell_wrapper(nasty, SENTINEL, LOG_PATH, timeout_s=9)
    script = base64.b64decode(wrapped.split()[2]).decode()
    assert nasty in script
    tag = script.split("<<'")[1].split("'")[0]
    assert tag not in nasty


# ---------------------------------------------------------------------------
# --json
# ---------------------------------------------------------------------------


def test_json_flag_only_consumed_for_client_verbs() -> None:
    """`--json` on a forwarded verb belongs to the sandbox's CLI. Eating it
    here would drop the flag the user actually typed."""
    from scriptit_cli.main import extract_json_flag

    assert extract_json_flag(["session", "current", "--json"]) == (
        ["session", "current"],
        True,
    )
    assert extract_json_flag(["trigger", "list", "--json"]) == (
        ["trigger", "list", "--json"],
        False,
    )
    assert extract_json_flag([]) == ([], False)


def test_json_mode_keeps_stdout_to_one_document(capsys) -> None:
    """The whole point: a caller can parse stdout without stripping chatter."""
    from scriptit_cli import output

    output.set_json_mode(True)
    try:
        output.note("connecting...")
        output.warn("an update is available")
        output.emit({"ok": True}, lambda: print("human"))
    finally:
        output.set_json_mode(False)
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": True}
    assert "connecting..." in captured.err and "update" in captured.err


def test_json_mode_reports_errors_as_the_document(capsys) -> None:
    from scriptit_cli import output

    output.set_json_mode(True)
    try:
        with pytest.raises(SystemExit) as exc:
            output.fail("no sandbox")
    finally:
        output.set_json_mode(False)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": {"type": "failed", "message": "no sandbox"}
    }


# ---------------------------------------------------------------------------
# update notice
# ---------------------------------------------------------------------------


def test_update_notice_only_for_a_strictly_newer_release() -> None:
    from scriptit_cli import update_check

    assert update_check.is_newer("9.9.9", "0.1.0")
    assert not update_check.is_newer("0.1.0", "0.1.0")
    assert not update_check.is_newer("0.0.9", "0.1.0")
    assert not update_check.is_newer(None, "0.1.0")
    assert not update_check.is_newer("garbage", "0.1.0")


def test_update_check_reads_cache_and_never_blocks(monkeypatch, capsys) -> None:
    """The notice comes from the last run's cache; the refresh is a daemon
    thread whose result is only used next time. A synchronous fetch here would
    put a network round-trip in front of every command."""
    import time as _time

    from scriptit_cli import update_check

    monkeypatch.delenv(update_check.ENV_DISABLE, raising=False)
    fetches = []
    monkeypatch.setattr(update_check, "_fetch_latest", lambda: fetches.append(1))
    update_check._write_cache("99.0.0")

    notice = update_check.check(now=_time.time())
    assert notice and "99.0.0" in notice
    assert not fetches  # cache is fresh

    update_check.check(now=_time.time() + update_check.CHECK_INTERVAL_SECONDS + 1)
    _time.sleep(0.2)
    assert fetches  # stale → refreshed in the background

    monkeypatch.setenv(update_check.ENV_DISABLE, "1")
    assert update_check.check() is None


def test_fires_own_separator_is_not_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fire's help output tells users to type `scriptit -- --help`. Treating
    `--` as a verb would answer its own suggestion with a transport error."""
    monkeypatch.setattr(remote, "load_credentials", lambda: {"api_url": "http://x"})
    assert remote.remote_dispatch_if_applicable(["--", "--help"]) is None
    assert remote.remote_dispatch_if_applicable(["--help"]) is None


# ---------------------------------------------------------------------------
# anchor session resolution
# ---------------------------------------------------------------------------


def test_env_names_a_session_for_one_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SCRIPTIT_SESSION` is how a harness gives one task its own transcript,
    without touching the sticky anchor everything else keeps using."""
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.profile, client.api_url = "default", "http://x"
    client.state_key = "default:http://x"
    remote.update_state(client.state_key, session_id="ses_sticky", sandbox_id="sb")

    monkeypatch.delenv(remote.ENV_SESSION, raising=False)
    assert client.anchor() == ("ses_sticky", "sb", "state")

    monkeypatch.setenv(remote.ENV_SESSION, "ses_task")
    assert client.anchor()[::2] == ("ses_task", "env")
    # The override is not persisted — the next shell still sees the sticky one.
    assert remote.load_state(client.state_key)["session_id"] == "ses_sticky"


def test_named_session_that_is_gone_is_an_error_not_a_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silently creating a different session would run the command somewhere
    the caller did not ask for, and report success."""
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.profile, client.api_url = "default", "http://x"
    client.state_key = "default:http://x"
    monkeypatch.setenv(remote.ENV_SESSION, "ses_missing")
    monkeypatch.setattr(remote.RemoteClient, "session_exists", lambda *a: False)

    with pytest.raises(remote.RemoteError, match="ses_missing"):
        client.ensure_session("sb")


def test_existing_anchor_reapplies_and_persists_detected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.profile, client.api_url = "default", "http://x"
    client.state_key = "default:http://x"
    remote.update_state(
        client.state_key,
        session_id="ses_existing",
        sandbox_id="sb",
        client=None,
    )
    monkeypatch.setattr(remote, "detect_client", lambda: "codex")
    monkeypatch.setattr(remote.RemoteClient, "session_exists", lambda *a: True)
    calls = []

    class _Response:
        status_code = 200
        text = ""

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return _Response()

    client.request = request

    assert client.ensure_session("sb") == "ses_existing"
    assert calls[0][2]["json"] == {"add": ["cli", "client:codex"]}
    assert remote.load_state(client.state_key)["client"] == "codex"


def test_session_attribution_falls_back_to_the_client_bound_to_that_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.profile, client.api_url = "default", "http://x"
    client.state_key = "default:http://x"
    remote.update_state(
        client.state_key,
        session_id="ses_existing",
        sandbox_id="sb",
        client="codex",
    )
    monkeypatch.setattr(remote, "detect_client", lambda: None)
    seen = {}

    class _Response:
        status_code = 200
        text = ""

    def request(method, path, **kwargs):
        seen.update(kwargs)
        return _Response()

    client.request = request

    assert client.ensure_session_attribution("sb", "ses_existing") == "codex"
    assert seen["json"] == {"add": ["cli", "client:codex"]}


# ---------------------------------------------------------------------------
# regressions from review
# ---------------------------------------------------------------------------


def test_keycloak_refresh_keeps_using_the_id_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend validates `aud == client_id`, which only the ID token
    carries. Refreshing into the access token swaps a working credential for a
    rejected one — and only at expiry, long after login looked fine."""

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {
                "access_token": "ACCESS-no-matching-aud",
                "id_token": "ID-correct-aud",
                "refresh_token": "r2",
                "expires_in": 300,
            }

    monkeypatch.setattr(remote_auth.requests, "post", lambda *a, **k: _Resp())
    out = remote_auth._refresh_keycloak_token(
        {"token_url": "http://kc/token", "client_id": "c", "refresh_token": "r1"}
    )
    assert out["id_token"] == "ID-correct-aud"


def test_timeout_values_that_would_silently_disable_the_limit() -> None:
    """`timeout 0` means *no limit* in GNU timeout, and nan/inf format into
    nonsense — both would drop the bound the caller asked for."""
    assert remote._format_seconds(0.5) == "0.5"  # not int() -> "0"
    assert remote._format_seconds(30.0) == "30"
    for bad in ("nan", "inf", "-inf", "0", "-5", "soon"):
        with pytest.raises(remote.RemoteError):
            remote._parse_exec_options(["--timeout", bad, "--", "ls"])


def test_flag_without_a_value_is_rejected_not_executed() -> None:
    """`scriptit exec --timeout -- ls` used to run `--timeout` as the command."""
    for argv in (["--timeout"], ["--cwd"], ["--cwd", "--", "ls"]):
        with pytest.raises(remote.RemoteError):
            remote._parse_exec_options(argv)


def test_sub_second_timeout_reaches_the_sandbox_intact() -> None:
    wrapped = remote.build_shell_wrapper("sleep 5", SENTINEL, LOG_PATH, timeout_s=0.5)
    payload = base64.b64decode(wrapped.split()[2]).decode()
    assert "timeout 0.5 bash" in payload


def test_concurrent_writers_do_not_drop_each_others_profiles(tmp_path) -> None:
    """Both stores are read-modify-write. Unserialized, the later writer
    silently discards whatever the earlier one added — a rotated refresh
    token, or another shell's session."""
    import threading

    path = str(tmp_path / "store.json")

    def add(name: str) -> None:
        for i in range(25):
            util.update_json_file(path, lambda d, n=f"{name}{i}": {**d, n: True})

    threads = [threading.Thread(target=add, args=(n,)) for n in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with open(path, encoding="utf-8") as f:
        written = json.load(f)
    assert len(written) == 75, f"lost {75 - len(written)} concurrent writes"


def test_not_logged_in_reports_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """The commonest error path there is. It reaches users before anything
    else does, so a NameError here is the first thing a new user would see."""
    monkeypatch.setattr(remote, "load_credentials", lambda profile=None: None)
    with pytest.raises(errors.RemoteAuthError, match="not logged in"):
        remote.RemoteClient()


# ---------------------------------------------------------------------------
# second review round
# ---------------------------------------------------------------------------


def test_json_flag_never_eats_command_data() -> None:
    """`scriptit exec -- tool --json` must run `tool --json`. Consuming a flag
    from after `--` changes what the user asked to run."""
    from scriptit_cli.main import extract_json_flag

    assert extract_json_flag(["exec", "--", "tool", "--json"]) == (
        ["exec", "--", "tool", "--json"],
        False,
    )
    assert extract_json_flag(["exec", "--json", "--", "tool"]) == (
        ["exec", "--json", "--", "tool"],
        False,
    )
    # A client command keeps its own flag, and still nothing past `--`.
    assert extract_json_flag(["fs", "pull", "a", "b", "--json"]) == (
        ["fs", "pull", "a", "b"],
        True,
    )
    assert extract_json_flag(["trigger", "list", "--json"])[1] is False


def _client_for_stream_test(monkeypatch, get_response):
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.api_url, client.profile = "http://x", "default"
    client.state_key = "default:http://x"
    client._http = type("S", (), {"get": staticmethod(get_response)})()
    client._cached_user_id = "u1"
    monkeypatch.setattr(remote.RemoteClient, "_headers", lambda self: {})
    monkeypatch.setattr(remote.RemoteClient, "ensure_sandbox", lambda self: "sb")
    monkeypatch.setattr(remote.RemoteClient, "ensure_session", lambda self, s: "ses")
    return client


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        pytest.param(
            lambda: _json_response({"code": "CLI_UPGRADE_REQUIRED", "message": "Upgrade it."}, 426),
            r"events stream failed \(426\): Upgrade it\.",
            id="refused",
        ),
        pytest.param(
            lambda: _EventResponse(
                lambda: _sse("session_snapshot", {"rows": [], "wire": {"version": 2}}, "1")
            ),
            "stream is version 2 and scriptit-cli .* reads version 1: upgrade scriptit-cli",
            id="another-wire-version",
        ),
    ],
)
def test_stream_failure_before_bootstrap_blocks_the_dispatch(
    monkeypatch: pytest.MonkeyPatch, stream, message: str
) -> None:
    """The command must not be POSTed when there is nowhere to collect its
    output — otherwise the caller sees a failure for work that already ran,
    and retrying repeats its side effects. The stream says why: a refusal
    carries its message, and a stream on another wire version asks for an
    upgrade instead of letting the command wait out its timeout."""
    posted = []
    monkeypatch.setattr(
        remote.RemoteClient,
        "request",
        lambda self, method, path, **kw: posted.append(path),
    )

    client = _client_for_stream_test(monkeypatch, lambda *a, **k: stream())
    with pytest.raises(remote.RemoteError, match=message):
        client.shell("echo hi")
    assert posted == [], f"dispatched anyway: {posted}"


@pytest.mark.parametrize("first_failure", ["retryable_error", "disconnect", "server_503"])
def test_transient_stream_failure_before_bootstrap_reconnects_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, first_failure: str
) -> None:
    connections = []
    submitted = threading.Event()
    sent = {}

    def lines():
        yield from _sse("session_snapshot", {"rows": []}, "1")
        assert submitted.wait(5)
        yield from _sse(
            "session_event",
            {
                "type": "session.shell.ended",
                "data": {
                    "shell": {
                        "id": "sh_ours",
                        "status": "exited",
                        "exit": 0,
                        "metadata": {"messageID": sent["message_id"]},
                    },
                    "output": {"output": "ok", "cursor": 2, "size": 2, "truncated": False},
                },
            },
            "2",
        )

    def disconnected():
        raise remote.requests.RequestException("connection reset")

    def get_response(*args, **kwargs):
        connections.append(kwargs["headers"])
        if len(connections) == 1:
            if first_failure == "retryable_error":
                return _EventResponse(
                    lambda: _sse("error", {"retryable": True, "message": "warming up"})
                )
            if first_failure == "disconnect":
                return _EventResponse(disconnected)
            return _json_response({}, 503)
        return _EventResponse(lines)

    def request(self, method, path, **kwargs):
        if method == "POST":
            assert len(connections) == 2
            sent.update(kwargs["json"])
            submitted.set()
            return _json_response(
                {"message_id": sent["message_id"], "shell": {"id": "sh_ours"}}, 202
            )
        return _json_response(
            {
                "output": "ok" if kwargs["params"]["cursor"] == 0 else "",
                "cursor": 2,
                "size": 2,
                "truncated": False,
            }
        )

    monkeypatch.setattr(remote.RemoteClient, "request", request)
    client = _client_for_stream_test(monkeypatch, get_response)
    assert client.shell("echo ok", timeout_s=5, echo=False) == ("ok", 0)
    assert len(connections) == 2


def test_stream_failure_after_bootstrap_ends_collection_promptly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the command is running, a dropped stream is a collection failure —
    it must surface, not strand the caller until the command timeout."""
    accepted = type("R", (), {"status_code": 202, "text": ""})()
    monkeypatch.setattr(remote.RemoteClient, "request", lambda self, *a, **k: accepted)

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        @staticmethod
        def iter_lines(decode_unicode=False):
            yield b"event: load_complete"
            yield b"data: {}"
            yield b""
            raise remote.requests.RequestException("dropped mid-stream")

    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _Resp())
    with pytest.raises(remote.RemoteError, match="dropped"):
        client.shell("echo hi", timeout_s=10)


def test_state_merge_keeps_another_writers_field() -> None:
    """A read-modify-write across the lock boundary reverts whatever changed
    in the gap — the way a freshly chosen session goes missing."""
    remote.update_state("k", session_id="ses_1", sandbox_id="sb_1")
    remote.update_state("k", sandbox_id="sb_2")  # another process
    remote.update_state("k", session_id="ses_2")  # this one
    assert remote.load_state("k") == {"session_id": "ses_2", "sandbox_id": "sb_2"}


def test_corrupt_update_cache_never_breaks_a_command(tmp_path, monkeypatch) -> None:
    """This runs before every invocation; valid-but-wrong-shaped JSON must not
    be the thing that fails one."""
    from scriptit_cli import update_check

    monkeypatch.delenv(update_check.ENV_DISABLE, raising=False)
    monkeypatch.setattr(update_check, "_fetch_latest", lambda: None)
    cache = update_check._cache_path()
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    for junk in ("[]", '"nope"', "null", "{oops"):
        with open(cache, "w", encoding="utf-8") as f:
            f.write(junk)
        assert update_check.check() is None


def test_logout_all_empties_under_the_lock_and_reports_truthfully() -> None:
    remote_auth.save_credentials({"api_url": "http://a", "refresh_token": "r"}, profile="a")
    assert remote_auth.delete_credentials(all_profiles=True) is True
    assert remote_auth.list_profiles() == {}
    # Nothing left to remove: saying "removed" would be a lie.
    assert remote_auth.delete_credentials(all_profiles=True) is False


def _sse(event: str, payload: dict, event_id=None):
    if event == "session_snapshot":
        # Every v2 snapshot names the bridge's wire version; a payload may name another.
        payload = {"wire": {"version": remote.WIRE_VERSION, "opencode": "0" * 64}, **payload}
    if event_id is not None:
        yield f"id: {event_id}".encode()
    yield f"event: {event}".encode()
    yield f"data: {json.dumps(payload)}".encode()
    yield b""


def _json_response(body, status=200):
    response = remote.requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    response._content_consumed = True
    return response


class _EventResponse:
    status_code = 200

    def __init__(self, lines):
        self.lines = lines
        self.closed = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.closed.set()

    def iter_lines(self, **kwargs):
        yield from self.lines()


def test_shell_collects_output_and_the_exit_code_end_to_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The core contract, over a faithful fake of the event stream: cumulative
    snapshots replace rather than append, the sentinel is stripped from what
    the user sees, and its code is what the caller gets."""
    sent = {}

    def _request(self, method, path, **kw):
        if method == "POST" and path.endswith("/shell"):
            sent["command"] = kw["json"]["command"]
            sent["message_id"] = kw["json"]["message_id"]
        return type("R", (), {"status_code": 202, "text": ""})()

    monkeypatch.setattr(remote.RemoteClient, "request", _request)

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        @staticmethod
        def iter_lines(decode_unicode=False):
            yield from _sse("load_complete", {})
            while "message_id" not in sent:
                time.sleep(0.01)
            sentinel = sent["command"]  # the payload carries our sentinel
            yield from _sse(
                "session_update",
                {
                    "update": {"sessionUpdate": "tool_call", "toolCallId": "t1"},
                },
            )
            # A cumulative snapshot, then a fuller one that must REPLACE it.
            for text in ("partial", f"hello world\n{_sentinel_of(sentinel)}9\n"):
                yield from _sse(
                    "session_update",
                    {
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "t1",
                            "content": [{"type": "content", "content": {"text": text}}],
                        },
                    },
                )
            yield from _sse("message_complete", {"parentMessageId": sent["message_id"]})

    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _Resp())
    output, code = client.shell("echo hello world", timeout_s=10, echo=False)

    assert output == "hello world"  # snapshot replaced, sentinel stripped
    assert code == 9  # the command's real status
    assert "base64 -d | bash" in sent["command"]


@pytest.mark.parametrize("recovery", ["early", "replay", "snapshot"])
def test_native_shell_pages_full_output_and_recovers_its_own_result(
    monkeypatch,
    capsys,
    recovery,
):
    """UTF-8 byte cursors, early completion, replay, and row recovery all
    collect exactly one invocation's full output, including the excerpt gap."""
    sent = {}
    headers = []
    cursors = []
    submitted = threading.Event()
    paged = threading.Event()
    ended = threading.Event()
    output = "λ漢🧪" * 20000 + "\nlast line"
    encoded = output.encode()
    command = "printf '%s' \"$HOME\"; echo `date`\nexit 9"

    def info(status="running"):
        return {
            "id": "sh_ours",
            "status": status,
            "exit": 9,
            "metadata": {"messageID": sent["message_id"], "sessionID": "ses"},
        }

    preview = {
        "output": "head [... omitted ...] tail",
        "cursor": len(encoded),
        "size": len(encoded),
        "truncated": True,
    }

    def lines():
        if len(headers) == 1:
            yield from _sse("session_snapshot", {"rows": [], "mode": "replace"}, "10")
            assert submitted.wait(5)
            unrelated = {**info(), "id": "sh_someone_else", "metadata": {"messageID": "msg_other"}}
            yield from _sse(
                "session_event",
                {
                    "type": "session.shell.ended",
                    "data": {"shell": unrelated, "output": preview},
                },
                "11",
            )
            yield from _sse(
                "session_event",
                {
                    "type": "session.shell.started",
                    "data": {"shell": info()},
                },
                "12",
            )
            if recovery != "early":
                assert paged.wait(5)
                raise remote.requests.ConnectionError("connection lost after output")
        if recovery == "snapshot":
            yield from _sse(
                "session_snapshot",
                {
                    "mode": "replace",
                    "rows": [
                        {
                            "id": sent["message_id"],
                            "type": "shell",
                            "shellID": "sh_ours",
                            "status": "exited",
                            "exit": 9,
                            "output": preview,
                        }
                    ],
                },
                "13",
            )
        else:
            yield from _sse(
                "session_event",
                {
                    "type": "session.shell.ended",
                    "data": {"shell": info("exited"), "output": preview},
                },
                "13",
            )
        # A delayed merge of the running row cannot erase its terminal event.
        yield from _sse(
            "session_snapshot",
            {
                "mode": "merge",
                "rows": [
                    {
                        "id": sent["message_id"],
                        "type": "shell",
                        "shellID": "sh_ours",
                        "status": "running",
                    }
                ],
            },
        )
        ended.set()

    def get_response(*args, **kwargs):
        headers.append(kwargs["headers"])
        return _EventResponse(lines)

    def request(self, method, path, **kwargs):
        assert kwargs["wake_on_503"] is False
        if method == "POST":
            assert not sent, "a reconnect must never submit another command"
            sent.update(kwargs["json"])
            submitted.set()
            if recovery == "early":
                assert ended.wait(5), "completion must be retained before the POST response"
            return _json_response({"message_id": sent["message_id"], "shell": info()}, 202)
        assert path.endswith("/shell/sh_ours/output")
        cursor = kwargs["params"]["cursor"]
        cursors.append(cursor)
        if recovery == "replay" and len(cursors) == 1:
            raise remote.RemoteError("output connection reset")
        if recovery == "replay" and len(cursors) == 2:
            return _json_response({}, 503)
        end = min(cursor + kwargs["params"]["limit"], len(encoded))
        while True:
            try:
                chunk = encoded[cursor:end].decode()
                break
            except UnicodeDecodeError:
                end -= 1
        paged.set()
        return _json_response(
            {"output": chunk, "cursor": end, "size": len(encoded), "truncated": False}
        )

    monkeypatch.setattr(remote.RemoteClient, "request", request)
    client = _client_for_stream_test(monkeypatch, get_response)
    result, code = client.shell(
        command, cwd="/workspaces/my project", command_timeout_s=0.5, timeout_s=5, echo=True
    )
    assert result == output and code == 9
    assert capsys.readouterr().out == output
    import shlex

    assert shlex.split(sent["command"]) == [
        "timeout",
        "0.5",
        "bash",
        "-c",
        remote.apply_cwd(command, "/workspaces/my project"),
    ]
    assert cursors[0] == 0 and min(cursor for cursor in cursors if cursor) > 60000
    assert cursors == sorted(cursors)
    assert len(set(cursors)) >= 3  # pages are byte-sized, not character-sized
    assert all(
        header["x-scriptit-events-group"] == headers[0]["x-scriptit-events-group"]
        for header in headers
    )
    assert headers[0]["x-scriptit-events-group"].startswith("cli-")
    assert headers[0]["x-scriptit-events-group"] != remote._SessionEvents(client, "sb", "ses").group
    if recovery != "early":
        assert len(headers) == 2
        assert headers[1]["Last-Event-ID"] == "12"


@pytest.mark.parametrize(
    "first_response,posts",
    [
        ((409, {"detail": {"code": "SESSION_BUSY", "retry_after_ms": 25}}), 2),
        (
            (
                409,
                {
                    "type": "about:blank",
                    "title": "Conflict",
                    "status": 409,
                    "detail": "The session is busy",
                    "code": "SESSION_BUSY",
                    "retry_after_ms": 25,
                },
            ),
            2,
        ),
        ((503, {"detail": {"code": "SHELL_NOT_SUBMITTED", "retry_after_ms": 50}}), 2),
        ((503, {"detail": {"code": "SANDBOX_UPDATING", "retry_after_ms": 50}}), 2),
        ((503, {"detail": {"code": "SANDBOX_RESUMING", "retry_after_ms": 50}}), 2),
        (
            (
                503,
                {
                    "detail": {
                        "code": "SANDBOX_RESUMING",
                        "submission_state": "not_submitted",
                        "retry_after_ms": 75,
                    }
                },
            ),
            2,
        ),
        ((503, {"detail": {"code": "SHELL_SUBMISSION_UNKNOWN"}}), 1),
        ((503, {"error": "upstream disconnected"}), 1),
        (None, 1),
    ],
)
def test_native_submission_retries_only_explicit_refusals(monkeypatch, first_response, posts):
    sent = []
    submitted = threading.Event()
    delays = []
    preview = {"output": "ok", "cursor": 2, "size": 2, "truncated": False}

    def lines():
        yield from _sse("session_snapshot", {"rows": []}, "1")
        assert submitted.wait(5)
        yield from _sse(
            "session_event",
            {
                "type": "session.shell.ended",
                "data": {
                    "shell": {
                        "id": "sh_ours",
                        "status": "exited",
                        "exit": 0,
                        "metadata": {"messageID": sent[-1]["message_id"]},
                    },
                    "output": preview,
                },
            },
            "2",
        )

    def request(self, method, path, **kwargs):
        assert kwargs["wake_on_503"] is False
        if method == "GET":
            return _json_response(
                {**preview, "output": "ok" if kwargs["params"]["cursor"] == 0 else ""}
            )
        sent.append(kwargs["json"])
        if len(sent) == posts:
            submitted.set()
        if len(sent) == 1:
            if first_response is None:
                raise remote.RemoteError("API request failed: connection reset")
            status, body = first_response
            return _json_response(body, status)
        return _json_response(
            {"message_id": sent[-1]["message_id"], "shell": {"id": "sh_ours"}}, 202
        )

    monkeypatch.setattr(remote.RemoteClient, "request", request)
    monkeypatch.setattr(remote.time, "sleep", delays.append)
    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _EventResponse(lines))
    assert client.shell("echo ok", timeout_s=2, echo=False) == ("ok", 0)
    assert len(sent) == posts
    assert len({row["message_id"] for row in sent}) == 1
    if posts == 2:
        # Problem details carry the refusal's values at the top level; an older
        # deployment nests them in `detail`.
        body = first_response[1]
        refusal = body["detail"] if isinstance(body["detail"], dict) else body
        assert delays == [refusal["retry_after_ms"] / 1000]
        assert sent[0]["command"] == "echo ok"
    else:
        assert delays == []


@pytest.mark.parametrize(
    "status,exit_code,page_mode,expected",
    [
        ("exited", 7, "saved", 7),
        ("exited", None, "page", None),
        ("unavailable", 0, "page", None),
        ("timeout", None, "page", 124),
        ("killed", None, "page", 130),
        (None, 0, "page", None),
        ("exited", 0, "truncated_saved", "complete shell output"),
        ("exited", 0, "missing_page", "incomplete page"),
        ("exited", 0, "stalled", "recorded size"),
    ],
)
def test_native_shell_requires_complete_output_and_a_real_status(
    monkeypatch,
    status,
    exit_code,
    page_mode,
    expected,
):
    sent = {}
    submitted = threading.Event()
    preview = {"output": "ok", "cursor": 2, "size": 2, "truncated": page_mode == "truncated_saved"}

    def lines():
        yield from _sse("session_snapshot", {"rows": []}, "1")
        assert submitted.wait(5)
        yield from _sse(
            "session_snapshot",
            {
                "rows": [
                    {
                        "id": sent["message_id"],
                        "type": "shell",
                        "shellID": "sh_ours",
                        "status": status,
                        "exit": exit_code,
                        "output": preview,
                    }
                ]
            },
            "2",
        )

    def request(self, method, path, **kwargs):
        if method == "POST":
            sent.update(kwargs["json"])
            submitted.set()
            return _json_response(
                {"message_id": sent["message_id"], "shell": {"id": "sh_ours"}}, 202
            )
        if page_mode in ("saved", "truncated_saved"):
            return _json_response({}, 404)
        if page_mode == "missing_page":
            return _json_response({"cursor": 0, "size": 0, "truncated": False})
        if page_mode == "stalled":
            return _json_response({"output": "", "cursor": 0, "size": 2, "truncated": False})
        return _json_response(
            {**preview, "output": "ok" if kwargs["params"]["cursor"] == 0 else ""}
        )

    monkeypatch.setattr(remote.RemoteClient, "request", request)
    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _EventResponse(lines))
    if isinstance(expected, str):
        with pytest.raises(remote.RemoteError, match=expected):
            client.shell("echo ok", timeout_s=2, echo=False)
    else:
        assert client.shell("echo ok", timeout_s=2, echo=False) == ("ok", expected)


@pytest.mark.parametrize("method,attempts", [("GET", 2), ("POST", 1)])
def test_request_never_retries_a_mutation_on_a_bare_503(monkeypatch, method, attempts):
    client = remote.RemoteClient.__new__(remote.RemoteClient)
    client.api_url = "http://x"
    responses = []

    def request(*args, **kwargs):
        responses.append(_json_response({}, 503 if not responses else 200))
        return responses[-1]

    client._http = type("S", (), {"request": staticmethod(request)})()
    monkeypatch.setattr(remote.RemoteClient, "_headers", lambda self: {})
    monkeypatch.setattr(remote.RemoteClient, "post_activity", lambda self: None)
    monkeypatch.setattr(remote.time, "sleep", lambda seconds: None)
    assert client.request(method, "/operation").status_code == (200 if method == "GET" else 503)
    assert len(responses) == attempts


def _sentinel_of(dispatched: str) -> str:
    """Recover the per-call sentinel from the dispatched payload."""
    import base64 as b64

    script = b64.b64decode(dispatched.split()[2]).decode()
    marker = script.split("printf '\\n")[1]
    return marker.split("%d")[0]


def test_a_stream_dying_before_a_redispatch_cancels_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Liveness and arming are one critical section.

    The gate is the same one a post-bootstrap death races; the 409 retry path
    is where it can be hit deterministically, because the client is provably
    parked between two dispatch attempts. Reading the two states separately,
    the retry goes out into a stream that is already gone.
    """
    posted: list[str] = []
    may_die = threading.Event()
    baseline = threading.active_count()

    busy = _json_response({"code": "SESSION_BUSY"}, 409)
    monkeypatch.setattr(
        remote.RemoteClient,
        "request",
        lambda self, method, path, **kw: (posted.append(path), busy)[1],
    )
    # The retry pause is where the stream dies: let the reader raise, then
    # wait for its thread to actually finish so the failure is recorded
    # before the next attempt reaches the gate.
    monkeypatch.setattr(remote, "_BUSY_RETRY_SECONDS", 0)

    real_sleep = time.sleep

    def _wait_for_reader_to_die(_seconds: float) -> None:
        may_die.set()
        deadline = time.time() + 5
        while threading.active_count() > baseline and time.time() < deadline:
            real_sleep(0.01)

    monkeypatch.setattr(remote.time, "sleep", _wait_for_reader_to_die)

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        @staticmethod
        def iter_lines(decode_unicode=False):
            yield b"event: load_complete"
            yield b"data: {}"
            yield b""
            may_die.wait(timeout=5)
            raise remote.requests.RequestException("dropped during the retry pause")

    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _Resp())
    with pytest.raises(remote.RemoteError, match="dropped during the retry pause"):
        client.shell("echo hi", timeout_s=10)
    assert len(posted) == 1, f"redispatched into a dead stream: {posted}"


# ---------------------------------------------------------------------------
# Credential refresh is a merge into one profile, not a rewrite of the store
# ---------------------------------------------------------------------------


def _store_two_profiles() -> None:
    remote_auth.save_credentials({"api_url": "http://a", "id_token": "ta"}, profile="a")
    remote_auth.save_credentials({"api_url": "http://b", "id_token": "tb"}, profile="b")
    remote_auth.set_current_profile("a")


def _expired(profile: str) -> dict:
    return {
        "profile": profile,
        "api_url": f"http://{profile}",
        "mode": "firebase",
        "id_token": "stale",
        "id_token_expires_at": 0,
        "refresh_token": "r",
        "firebase_api_key": "k",
    }


def test_a_refresh_does_not_move_the_default_profile(monkeypatch) -> None:
    """`SCRIPTIT_PROFILE=b` names a profile for one invocation. A refresh that
    made it the stored default would silently retarget every later command."""
    _store_two_profiles()
    monkeypatch.setattr(
        remote_auth,
        "_refresh_id_token",
        lambda *a, **k: {"id_token": "fresh", "id_token_expires_at": time.time() + 3600},
    )
    remote_auth.get_fresh_id_token(_expired("b"))
    with open(remote_auth.credentials_path()) as f:
        store = json.load(f)
    assert store["current"] == "a", "a refresh switched the default profile"
    assert store["profiles"]["b"]["id_token"] == "fresh"
    assert store["profiles"]["a"]["id_token"] == "ta"


def test_a_refresh_landing_after_a_logout_does_not_restore_credentials(monkeypatch) -> None:
    """The refresh call is network I/O, so a logout can land while it is in
    flight. Writing the record back would undo a security action the user
    explicitly took."""
    _store_two_profiles()

    def _refresh(*a, **k):
        # The logout happens while the provider call is outstanding.
        remote_auth.delete_credentials(all_profiles=True)
        return {"id_token": "fresh", "id_token_expires_at": time.time() + 3600}

    monkeypatch.setattr(remote_auth, "_refresh_id_token", _refresh)
    assert remote_auth.get_fresh_id_token(_expired("a")) == "fresh"
    assert remote_auth.list_profiles() == {}, "logout was undone by an in-flight refresh"


def test_a_refresh_keeps_fields_another_writer_added(monkeypatch) -> None:
    """A merge, not a rewrite: the store is shared with concurrent commands."""
    remote_auth.save_credentials({"api_url": "http://a", "id_token": "ta"}, profile="a")
    monkeypatch.setattr(
        remote_auth,
        "_refresh_id_token",
        lambda *a, **k: {"id_token": "fresh", "id_token_expires_at": time.time() + 3600},
    )
    remote_auth.merge_credentials("a", {"app_url": "http://app"})  # another process
    remote_auth.get_fresh_id_token(_expired("a"))
    stored = remote_auth.load_credentials("a")
    assert stored["id_token"] == "fresh"
    assert stored["app_url"] == "http://app"


# ---------------------------------------------------------------------------
# Authentication failures are RemoteAuthError, never a traceback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        lambda *a, **k: (_ for _ in ()).throw(remote.requests.ConnectionError("no route")),
        lambda *a, **k: type("R", (), {"status_code": 200, "text": "<html>", "json": _not_json})(),
        lambda *a, **k: type(
            "R", (), {"status_code": 200, "text": "[]", "json": lambda self: []}
        )(),
    ],
    ids=["connection-refused", "html-from-a-proxy", "wrong-json-shape"],
)
def test_identity_provider_failures_are_reported_not_raised(monkeypatch, failure) -> None:
    """A captive portal, a dead link and a proxy that answers HTML are all
    'your login did not work' — a traceback for any of them reads as a crash
    in the CLI rather than a problem with the network."""
    monkeypatch.setattr(remote_auth.requests, "post", failure)
    with pytest.raises(errors.RemoteAuthError):
        remote_auth.exchange_custom_token("key", "custom")
    with pytest.raises(errors.RemoteAuthError):
        remote_auth._refresh_id_token("key", "refresh")


def _not_json(self):
    raise ValueError("not json")


def test_a_provider_omitting_a_promised_field_is_reported(monkeypatch) -> None:
    ok = type("R", (), {"status_code": 200, "text": "{}", "json": lambda self: {"idToken": "t"}})
    monkeypatch.setattr(remote_auth.requests, "post", lambda *a, **k: ok())
    with pytest.raises(errors.RemoteAuthError, match="refreshToken"):
        remote_auth.exchange_custom_token("key", "custom")


def test_a_junk_expiry_falls_back_instead_of_crashing(monkeypatch) -> None:
    """`expires_in` arrives after the token was already minted, so a bad value
    would fail a login that in fact worked."""
    for value in (None, "soon", "", -1):
        body = {"idToken": "t", "refreshToken": "r", "expiresIn": value}
        resp = type("R", (), {"status_code": 200, "text": "", "json": lambda self, b=body: b})
        monkeypatch.setattr(remote_auth.requests, "post", lambda *a, _r=resp, **k: _r())
        creds = remote_auth.exchange_custom_token("key", "custom")
        assert creds["id_token_expires_at"] > time.time()


# ---------------------------------------------------------------------------
# The --json contract holds on failures this client did not generate
# ---------------------------------------------------------------------------


def _run_main(monkeypatch, capsys, argv):
    from scriptit_cli import main as main_mod
    from scriptit_cli import output

    monkeypatch.setenv("SCRIPTIT_NO_UPDATE_CHECK", "1")
    monkeypatch.setattr(main_mod.sys, "argv", ["scriptit", *argv])
    output.set_json_mode(False)
    output._emitted = False
    code = 0
    try:
        main_mod.main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_parser_error_still_answers_json_on_stdout(monkeypatch, capsys) -> None:
    """`--json` promises stdout is one document and errors are the error
    object. The argument parser rejects a bad command line on its own, so
    without this a caller parsing stdout gets an empty stream — the exact
    failure the contract exists to prevent."""
    code, out, err = _run_main(monkeypatch, capsys, ["session", "use", "--json"])
    assert code == 2
    assert json.loads(out)["error"]["type"] == "invalid_argument", out
    assert err, "the parser's own message belongs on stderr"


def test_a_client_error_is_not_answered_twice(monkeypatch, capsys) -> None:
    """`fail()` already wrote the document; a second one would make stdout two
    documents and unparseable."""
    code, out, _ = _run_main(monkeypatch, capsys, ["session", "current", "--json"])
    assert code != 0
    assert json.loads(out).get("error")  # exactly one document parses


def test_json_mode_is_not_claimed_for_a_command_that_streams(monkeypatch) -> None:
    """`fs read` writes the file's bytes unmodified — that is the point of it.
    Promising one JSON document there and then not producing one is worse than
    not claiming the flag."""
    from scriptit_cli.main import extract_json_flag

    assert extract_json_flag(["fs", "read", "--json", "/p"]) == (["fs", "read", "/p"], False)
    assert extract_json_flag(["fs", "write", "--json", "/p", "text"]) == (
        ["fs", "write", "/p", "text"],
        True,
    )


def test_a_cached_version_of_the_wrong_type_never_breaks_a_command(tmp_path, monkeypatch) -> None:
    """The cache is read before every invocation. A well-formed object whose
    `latest` is a number passes an isinstance check on the object and then
    raises inside the version comparison."""
    from scriptit_cli import update_check

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = update_check._cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for latest in (123, [], {"v": 1}, True):
        with open(path, "w") as f:
            json.dump({"checked_at": time.time(), "latest": latest}, f)
        assert update_check.check() is None


def test_a_stream_that_just_ends_is_a_failure_not_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader has three terminal outcomes, not two.

    The server ends the stream cleanly — no error event, no exception — when a
    second subscriber in the same group takes over, which happens whenever the
    session is opened in the app. Handling only terminal events and exceptions
    leaves the caller waiting out the whole command timeout for a verdict that
    is never coming.
    """
    accepted = type("R", (), {"status_code": 202, "text": ""})()
    monkeypatch.setattr(remote.RemoteClient, "request", lambda self, *a, **k: accepted)

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

        @staticmethod
        def iter_lines(decode_unicode=False):
            yield b"event: load_complete"
            yield b"data: {}"
            yield b""
            # ...and then the server simply stops, mid-command.

    client = _client_for_stream_test(monkeypatch, lambda *a, **k: _Resp())
    started = time.monotonic()
    with pytest.raises(remote.RemoteError, match="closed before the command reported back"):
        client.shell("sleep 30", timeout_s=30)
    assert time.monotonic() - started < 5, "waited out the command timeout instead of reporting"


# ---------------------------------------------------------------------------
# Version comparison follows PEP 440, not a truncated (major, minor, patch)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "latest,current,expected,why",
    [
        ("1.2.3", "1.2.3rc1", True, "a final release is newer than its own rc"),
        ("1.2.3rc1", "1.2.3", False, "an rc is not newer than the final"),
        ("1.2.3.post1", "1.2.3", True, "a post-release is newer"),
        ("2.0.0", "1!1.0.0", False, "an epoch outranks everything without one"),
        ("1.10.0", "1.9.0", True, "ordinary ordering still holds"),
        ("1.2.3", "1.2.3", False, "equal is not newer"),
    ],
)
def test_update_notice_ranks_versions_by_pep440(latest, current, expected, why) -> None:
    """A truncated (major, minor, patch) tuple gets three of these wrong.

    It drops everything PEP 440 puts after the release segment, so `1.2.3rc1`
    reads as *equal* to `1.2.3` — the notice never fires for someone sitting on
    a prerelease — and an epoch is read as the version it prefixes.
    """
    from scriptit_cli import update_check

    assert update_check.is_newer(latest, current) is expected, why


@pytest.mark.parametrize(
    "text,expected",
    [
        ("scriptit 0.2.0", "0.2.0"),
        ("scriptit-cli 1.2.3rc1", "1.2.3rc1"),
        # A bare integer in surrounding prose is not a version.
        ("Python 3 scriptit 0.2.0", "0.2.0"),
        # A missing answer, not an old one.
        ("command not found", None),
        ("", None),
        ("scriptit: error", None),
    ],
)
def test_a_version_is_extracted_from_whatever_the_command_printed(text, expected) -> None:
    parsed = util.parse_version(text)
    assert (str(parsed) if parsed else None) == expected


def test_the_store_lock_serializes_concurrent_writers(tmp_path) -> None:
    """The lock is what keeps a read-modify-write from losing the other side.

    Threads rather than processes so the test stays fast, but the lock is the
    same object either way: without it the later writer overwrites whatever the
    earlier one added between its read and its write.
    """
    path = str(tmp_path / "store.json")
    barrier = threading.Barrier(4)

    def _writer(name: str) -> None:
        barrier.wait()
        for _ in range(10):
            util.update_json_file(path, lambda d, n=name: {**d, n: d.get(n, 0) + 1})

    workers = [threading.Thread(target=_writer, args=(f"w{i}",)) for i in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(30)

    with open(path) as f:
        final = json.load(f)
    assert final == {f"w{i}": 10 for i in range(4)}, f"lost updates: {final}"


def test_a_known_harness_needs_no_manual_declaration() -> None:
    """SCRIPTIT_CLIENT is the fallback, not the contract: hosts already export
    a marker, and asking an agent to set one it cannot know is a step that
    silently no-ops when skipped."""
    for var, slug in client._CLIENT_ENV_MARKERS:
        env = {k: v for k, v in os.environ.items() if k not in dict(client._CLIENT_ENV_MARKERS)}
        env.pop("SCRIPTIT_CLIENT", None)
        env[var] = "1"
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            assert client.detect_client() == slug, var
        finally:
            os.environ.clear()
            os.environ.update(old)


def test_the_entry_point_skill_documents_every_client_command() -> None:
    """The bundled skill must explain the workstation command surface while
    leaving account-specific and sandbox-runtime details to the live bundle.
    """
    import inspect
    from pathlib import Path

    from scriptit_cli.auth import AuthCommands
    from scriptit_cli.commands import FsCommands, SandboxCommands, SessionCommands
    from scriptit_cli.remote import RemoteClient

    root = Path(__file__).resolve().parent.parent
    skill = (root / "agent-skills/scriptit/SKILL.md").read_text().lower()

    groups = {
        "auth": AuthCommands,
        "fs": FsCommands,
        "session": SessionCommands,
        "sandbox": SandboxCommands,
    }
    client_commands = {"scriptit context", "scriptit exec", "scriptit version"}
    for group, command_class in groups.items():
        client_commands.update(
            f"scriptit {group} {name.replace('_', '-')}"
            for name, method in inspect.getmembers(command_class, inspect.isfunction)
            if not name.startswith("_")
        )

    for command in client_commands:
        assert command in skill, f"the skill should explain {command!r}"

    assert "scriptit --help" in skill
    assert "scriptit --version" in skill
    assert not hasattr(FsCommands, "ls")
    assert not hasattr(RemoteClient, "fs_list")
    assert "fs ls" not in skill
    assert "exec -- ls" in skill
    assert "scriptit context" in skill
    assert "link the active script" not in skill
    assert "connect a missing integration" not in skill


# ---------------------------------------------------------------------------
# CLI → browser session handoff (`scriptit auth browser-url`)
# ---------------------------------------------------------------------------


class _HandoffResp:
    def __init__(self, status: int = 200, body: object = None, text: str = "") -> None:
        self.status_code = status
        self._body = body if body is not None else {"code": "CODE123", "expires_in": 60}
        self.text = text

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _logged_in(monkeypatch, **overrides) -> None:
    creds = {
        "mode": "firebase",
        "api_url": "https://api.example.test",
        "app_url": "https://app.example.test",
        "firebase_api_key": "k",
        "refresh_token": "r",
        "id_token": "tok",
        "id_token_expires_at": time.time() + 3600,
        **overrides,
    }
    remote_auth.save_credentials(creds)


def test_the_handoff_code_rides_in_the_fragment(monkeypatch, capsys) -> None:
    """Never the query string, where it would enter logs and Referer headers."""
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch)
    monkeypatch.setattr("scriptit_cli.auth.requests.post", lambda *a, **k: _HandoffResp())

    AuthCommands().browser_url(next="/app/s/ses_42")
    url = capsys.readouterr().out.strip()

    assert url.startswith("https://app.example.test/app/cli-handoff#")
    assert "?code=" not in url
    assert url.split("#", 1)[1] == "code=CODE123&next=/app/s/ses_42"


def test_the_handoff_reports_the_harness_that_asked(monkeypatch) -> None:
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch)
    monkeypatch.setenv("SCRIPTIT_CLIENT", "claude-code")
    seen: dict = {}

    def fake_post(url, **kwargs):
        seen.update(kwargs)
        return _HandoffResp()

    monkeypatch.setattr("scriptit_cli.auth.requests.post", fake_post)
    AuthCommands().browser_url()

    assert seen["json"] == {"client": "claude-code"}
    assert seen["headers"]["Authorization"] == "Bearer tok"


def test_a_deployment_that_cannot_do_handoff_says_so_verbatim(monkeypatch, capsys) -> None:
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch)
    monkeypatch.setattr(
        "scriptit_cli.auth.requests.post",
        lambda *a, **k: _HandoffResp(
            409, {"detail": "browser handoff is not available on this deployment"}
        ),
    )

    with pytest.raises(SystemExit):
        AuthCommands().browser_url()
    assert "not available on this deployment" in capsys.readouterr().err


def test_a_non_json_handoff_error_still_reports_cleanly(monkeypatch, capsys) -> None:
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch)
    monkeypatch.setattr(
        "scriptit_cli.auth.requests.post",
        lambda *a, **k: _HandoffResp(502, ValueError("no json"), text="<html>502</html>"),
    )

    with pytest.raises(SystemExit):
        AuthCommands().browser_url()
    assert "502" in capsys.readouterr().err


def test_the_handoff_url_is_the_only_thing_on_stdout(monkeypatch, capsys) -> None:
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch)
    monkeypatch.setattr("scriptit_cli.auth.requests.post", lambda *a, **k: _HandoffResp())

    AuthCommands().browser_url()
    out, err = capsys.readouterr()

    assert out.strip().startswith("https://")
    assert "\n" not in out.strip()
    assert "works once" in err


def test_a_login_with_no_recorded_app_origin_is_refused(monkeypatch, capsys) -> None:
    from scriptit_cli.auth import AuthCommands

    _logged_in(monkeypatch, app_url="")

    with pytest.raises(SystemExit):
        AuthCommands().browser_url()
    assert "no browser origin" in capsys.readouterr().err


def test_handoff_requires_a_login(capsys) -> None:
    from scriptit_cli.auth import AuthCommands

    with pytest.raises(SystemExit):
        AuthCommands().browser_url()
    assert "not logged in" in capsys.readouterr().err


def test_login_does_not_pop_a_window_when_an_agent_is_driving(monkeypatch) -> None:
    from scriptit_cli.auth import _should_open_browser

    for var, _slug in client._CLIENT_ENV_MARKERS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("SCRIPTIT_CLIENT", raising=False)
    assert _should_open_browser(no_browser=False) is True
    assert _should_open_browser(no_browser=True) is False

    monkeypatch.setenv("CLAUDECODE", "1")
    assert _should_open_browser(no_browser=False) is False


# ---------------------------------------------------------------------------
# Failures in the platform's standard shapes
# ---------------------------------------------------------------------------


def _problem(status, detail, **members):
    return {
        "type": "about:blank",
        "title": "Conflict",
        "status": status,
        "detail": detail,
        **members,
    }


@pytest.mark.parametrize(
    "body,text",
    [
        (
            _problem(409, "The transfer is still running", error="transfer_already_running"),
            "The transfer is still running",
        ),
        (_problem(409, ""), "Conflict"),
        ({"message": "No role named x"}, "No role named x"),
        ({"error": "upstream disconnected"}, "upstream disconnected"),
        (
            {"detail": {"code": "SANDBOX_RESUMING", "detail": "Sandbox is resuming"}},
            "Sandbox is resuming",
        ),
    ],
    ids=["problem", "problem-without-detail", "message", "error", "nested-detail"],
)
def test_an_error_answer_reads_as_its_text(body, text) -> None:
    """Script.it answers with problem details, whose `detail` is the text even
    when the problem also carries an `error` member; a deployment from before
    them answers with `message`, `error` or a `detail` object."""
    assert remote._error_message(_json_response(body, status=409)) == text


@pytest.mark.parametrize(
    "body",
    [
        _problem(503, "Sandbox is resuming", code="SANDBOX_RESUMING"),
        {"detail": {"code": "SANDBOX_RESUMING", "detail": "Sandbox is resuming"}},
    ],
    ids=["problem", "nested-detail"],
)
def test_a_refusal_is_an_api_error_with_its_status_and_code(body) -> None:
    error = remote.api_refusal("read failed", _json_response(body, status=503))
    assert str(error) == "read failed (503): Sandbox is resuming"
    assert (error.type, error.members) == (
        "api_error",
        {"status_code": 503, "code": "SANDBOX_RESUMING"},
    )


@pytest.mark.parametrize(
    "type_,code", [("failed", 1), ("api_error", 1), ("invalid_argument", 2), ("not_connected", 2)]
)
def test_a_json_failure_is_the_error_object_and_exits_by_its_type(capsys, type_, code) -> None:
    from scriptit_cli import output

    output.set_json_mode(True)
    try:
        with pytest.raises(SystemExit) as exc:
            output.fail_with(errors.ScriptItError("refused", type=type_, status_code=409))
    finally:
        output.set_json_mode(False)
        output._emitted = False
    assert exc.value.code == code
    assert json.loads(capsys.readouterr().out) == {
        "error": {"type": type_, "message": "refused", "status_code": 409}
    }


def test_a_forwarded_command_without_a_login_reports_the_error_object(monkeypatch, capsys) -> None:
    """A forwarded command's failures are the sandbox CLI's error object on
    stderr; the one this client ends itself before forwarding is too."""
    monkeypatch.setattr(remote, "load_credentials", lambda: None)
    assert remote.remote_dispatch_if_applicable(["status", "run_1"]) == 2
    error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error"]
    assert error["type"] == "not_connected"
    assert "scriptit auth login" in error["message"]


def test_exec_called_wrong_reports_an_invalid_argument(capsys) -> None:
    assert remote.remote_exec(["--timeout", "soon", "--", "ls"]) == 2
    error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error"]
    assert error == {"type": "invalid_argument", "message": "--timeout expects seconds, got 'soon'"}
