"""Working in a shared workspace's or an organization's service account."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

import pytest

from scriptit_cli import commands, errors, home, remote

API = "https://api.example.test"
APP = "https://app.example.test"

ACME = {
    "organization_id": "org_acme",
    "name": "Acme",
    "slug": "acme",
    "organization_type": "company",
    "is_personal": False,
    "is_active": True,
    "status": "active",
    "service_account": {"id": "svc-org", "access": "operate"},
}
NORTHWIND = {
    "organization_id": "org_nw",
    "name": "Northwind",
    "slug": "northwind",
    "organization_type": "company",
    "is_personal": False,
    "is_active": False,
    "status": "active",
    "service_account": None,
}
PERSONAL = {
    "organization_id": "org_me",
    "name": "Personal",
    "slug": "me",
    "organization_type": "personal",
    "is_personal": True,
    "is_active": False,
    "status": "active",
    "service_account": None,
}


def _workspace(workspace_id: str, name: str, organization_id: str, service_account) -> dict:
    return {
        "workspace_id": workspace_id,
        "name": name,
        "organization_id": organization_id,
        "service_account": service_account,
    }


SUPPORT = _workspace(
    "ws_support", "Support", "org_acme", {"id": "svc-support", "access": "operate"}
)
DRAFTS = _workspace("ws_drafts", "Drafts", "org_acme", None)
FRESH = _workspace("ws_fresh", "Fresh", "org_acme", {"id": None, "access": "operate"})
WATCHED = _workspace("ws_watched", "Watched", "org_acme", {"id": None, "access": "watch"})
LEGAL = _workspace("ws_legal", "Legal", "org_nw", {"id": "svc-legal", "access": "watch"})


class _Response:
    def __init__(self, body: Any, status: int = 200) -> None:
        self.status_code = status
        self._body = body
        self.headers = {"content-type": "application/json"}
        self.text = json.dumps(body)

    def json(self) -> Any:
        return self._body

    def close(self) -> None:
        pass


class _Backend:
    """The routes a home lookup reads, recording each request's headers."""

    def __init__(
        self,
        organizations: List[dict],
        workspaces: Dict[Optional[str], List[dict]],
    ) -> None:
        self.organizations = organizations
        self.workspaces = workspaces
        self.calls: List[Tuple[str, str, Optional[dict], Dict[str, str]]] = []

    def request(self, method, url, headers=None, params=None, **_):
        path = url[len(API) :]
        self.calls.append((method, path, params, dict(headers or {})))
        if (method, path) == ("GET", "/api/v1/organizations"):
            return _Response(self.organizations)
        if (method, path) == ("GET", "/api/v1/workspaces/"):
            return _Response(self.workspaces.get((params or {}).get("organization_id"), []))
        if method == "PUT" and path.endswith("/service-account"):
            return _Response({"service_account_id": "svc-new", "created": True})
        if path == "/api/v1/sandbox/list":
            return _Response({"sandboxes": []})
        return _Response({"detail": "unexpected"}, status=404)


@pytest.fixture
def backend(monkeypatch):
    def install(organizations=None, workspaces=None) -> _Backend:
        fake = _Backend(
            [ACME, NORTHWIND, PERSONAL] if organizations is None else organizations,
            {None: [SUPPORT, DRAFTS, FRESH, WATCHED], "org_nw": [LEGAL]}
            if workspaces is None
            else workspaces,
        )
        monkeypatch.setattr(
            remote,
            "load_credentials",
            lambda profile=None: {"api_url": API, "app_url": APP, "profile": "default"},
        )
        monkeypatch.setattr(remote, "get_fresh_id_token", lambda creds=None: "tok")
        monkeypatch.setattr(remote.requests, "Session", lambda: fake)
        return fake

    return install


def _client(choice: home.HomeChoice, unstarted_home: str = "refuse") -> remote.RemoteClient:
    home.select(choice)
    return remote.RemoteClient(unstarted_home=unstarted_home)


# ---------------------------------------------------------------------------
# Naming a home
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "rest", "choice"),
    [
        (
            ["--workspace", "Support", "exec", "--", "ls"],
            ["exec", "--", "ls"],
            home.HomeChoice("workspace", "Support", "--workspace"),
        ),
        (
            ["--workspace=ws_1", "trigger", "list"],
            ["trigger", "list"],
            home.HomeChoice("workspace", "ws_1", "--workspace"),
        ),
        (
            ["--organization-sessions", "session", "list"],
            ["session", "list"],
            home.HomeChoice("organization", None, "--organization-sessions"),
        ),
        (
            # The word after the bare option is the command, whatever it spells.
            ["--organization-sessions", "Acme", "trigger", "list"],
            ["Acme", "trigger", "list"],
            home.HomeChoice("organization", None, "--organization-sessions"),
        ),
        (
            ["--organization-sessions=Acme", "trigger", "list"],
            ["trigger", "list"],
            home.HomeChoice("organization", "Acme", "--organization-sessions"),
        ),
        (
            ["trigger", "enable", "--workspace", "x"],
            ["trigger", "enable", "--workspace", "x"],
            None,
        ),
        (
            ["exec", "--", "scriptit", "--organization-sessions"],
            ["exec", "--", "scriptit", "--organization-sessions"],
            None,
        ),
    ],
)
def test_home_options_are_read_only_before_the_command(argv, rest, choice) -> None:
    """After the command every argument is the command's own: a forwarded
    verb's --workspace reaches the sandbox's CLI untouched."""
    assert home.extract_home_options(argv, {}) == (rest, choice)


@pytest.mark.parametrize(
    "argv",
    [
        ["--workspace"],
        ["--workspace", "--json", "session", "list"],
        ["--workspace="],
        ["--organization-sessions="],
        ["--workspace", "a", "--organization-sessions", "session", "list"],
        ["--workspace", "a", "--workspace", "b", "exec", "--", "ls"],
    ],
)
def test_a_home_named_wrong_is_refused_not_guessed(argv) -> None:
    with pytest.raises(home.HomeOptionError) as exc:
        home.extract_home_options(argv, {})
    assert exc.value.type == "invalid_argument"


@pytest.mark.parametrize(
    ("argv", "rest"),
    [
        (["--workspace", "--json", "session", "list"], ["--json", "session", "list"]),
        (["--workspace=", "trigger", "list", "--json"], ["trigger", "list", "--json"]),
        (["--workspace", "a", "--workspace", "b", "exec", "--", "ls"], ["exec", "--", "ls"]),
        (["--organization-sessions=", "session", "list"], ["session", "list"]),
    ],
)
def test_a_refusal_carries_the_command_after_the_options(argv, rest) -> None:
    with pytest.raises(home.HomeOptionError) as exc:
        home.extract_home_options(argv, {})
    assert exc.value.rest == rest


@pytest.mark.parametrize(
    ("env", "choice"),
    [
        (
            {"SCRIPTIT_WORKSPACE": "Support"},
            home.HomeChoice("workspace", "Support", "SCRIPTIT_WORKSPACE"),
        ),
        (
            {"SCRIPTIT_ORGANIZATION_SESSIONS": "1"},
            home.HomeChoice("organization", None, "SCRIPTIT_ORGANIZATION_SESSIONS"),
        ),
        (
            {"SCRIPTIT_ORGANIZATION_SESSIONS": "Acme"},
            home.HomeChoice("organization", "Acme", "SCRIPTIT_ORGANIZATION_SESSIONS"),
        ),
        (
            # Only 1 is the selected organization's: any other value names one.
            {"SCRIPTIT_ORGANIZATION_SESSIONS": "On"},
            home.HomeChoice("organization", "On", "SCRIPTIT_ORGANIZATION_SESSIONS"),
        ),
        ({"SCRIPTIT_ORGANIZATION_SESSIONS": ""}, None),
        ({"SCRIPTIT_WORKSPACE": "  "}, None),
    ],
)
def test_the_environment_names_a_home_for_the_whole_process(env, choice) -> None:
    assert home.extract_home_options(["session", "list"], env) == (["session", "list"], choice)


def test_an_option_wins_over_the_environment() -> None:
    env = {"SCRIPTIT_WORKSPACE": "Support"}
    _, choice = home.extract_home_options(["--organization-sessions", "session", "list"], env)
    assert choice == home.HomeChoice("organization", None, "--organization-sessions")


def test_both_variables_set_is_refused() -> None:
    env = {"SCRIPTIT_WORKSPACE": "Support", "SCRIPTIT_ORGANIZATION_SESSIONS": "1"}
    with pytest.raises(home.HomeOptionError, match="both set") as exc:
        home.extract_home_options(["session", "list"], env)
    assert exc.value.rest == ["session", "list"]


def test_an_organization_the_variable_names_wrong_says_how_to_select_the_selected_one(
    backend,
) -> None:
    backend()
    with pytest.raises(errors.RemoteError, match="SCRIPTIT_ORGANIZATION_SESSIONS=1") as exc:
        _client(home.HomeChoice("organization", "true", "SCRIPTIT_ORGANIZATION_SESSIONS"))
    assert exc.value.type == "home_not_found"


def test_main_routes_the_command_without_its_home_options(monkeypatch) -> None:
    from scriptit_cli import main as main_mod

    seen = []
    monkeypatch.setattr(
        main_mod.sys, "argv", ["scriptit", "--workspace", "Support", "trigger", "list"]
    )
    monkeypatch.setattr(
        main_mod, "remote_dispatch_if_applicable", lambda argv: seen.append(argv) or 0
    )
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    assert exc.value.code == 0
    assert seen == [["trigger", "list"]]
    assert home.selected() == home.HomeChoice("workspace", "Support", "--workspace")


def _main_fails(monkeypatch, capsys, *argv: str) -> Tuple[int, str, str]:
    """Run ``scriptit argv`` to its exit: the code, stdout and stderr."""
    from scriptit_cli import main as main_mod

    monkeypatch.setattr(main_mod.sys, "argv", ["scriptit", *argv])
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    out, err = capsys.readouterr()
    return exc.value.code, out, err


def test_main_reports_a_bad_home_option_as_a_client_commands_json_document(
    monkeypatch, capsys
) -> None:
    code, out, _ = _main_fails(monkeypatch, capsys, "--workspace=", "session", "list", "--json")
    assert code == 2
    assert json.loads(out)["error"]["type"] == "invalid_argument"


@pytest.mark.parametrize(
    "argv",
    [
        ("--workspace=", "trigger", "list", "--json"),
        ("--workspace", "a", "--workspace", "b", "exec", "--", "ls"),
    ],
)
def test_main_reports_a_bad_home_option_of_a_forwarded_command_on_stderr(
    monkeypatch, capsys, argv
) -> None:
    """A forwarded verb's stdout, and exec's, are the sandbox's: the failure
    is the one stderr line the client writes for them."""
    code, out, err = _main_fails(monkeypatch, capsys, *argv)
    assert code == 2
    assert out == ""
    assert json.loads(err.strip().splitlines()[-1])["error"]["type"] == "invalid_argument"


def test_main_reports_a_bad_home_option_without_a_command_in_words(monkeypatch, capsys) -> None:
    code, out, err = _main_fails(monkeypatch, capsys, "--workspace", "--json")
    assert code == 2
    assert out == ""
    assert "needs a workspace id or name" in err


# ---------------------------------------------------------------------------
# Finding it
# ---------------------------------------------------------------------------


def test_a_workspace_is_found_by_name_and_every_later_request_names_it(backend) -> None:
    fake = backend()
    client = _client(home.HomeChoice("workspace", "support", "--workspace"))

    assert client.home == home.Home(
        type="workspace",
        id="ws_support",
        name="Support",
        organization_id="org_acme",
        service_account_id="svc-support",
        access="operate",
    )
    lookups = list(fake.calls)
    assert all(home.SERVICE_ACCOUNT_HEADER not in headers for *_, headers in lookups)

    client.list_sandboxes()
    assert fake.calls[-1][3][home.SERVICE_ACCOUNT_HEADER] == "svc-support"


def test_a_workspace_id_finds_it_too(backend) -> None:
    backend()
    client = _client(home.HomeChoice("workspace", "ws_support", "--workspace"))
    assert client.service_account_id == "svc-support"


def test_a_workspace_outside_the_selected_organization_is_found_in_the_others(backend) -> None:
    fake = backend()
    client = _client(home.HomeChoice("workspace", "Legal", "--workspace"))
    assert client.home is not None
    assert (client.home.organization_id, client.service_account_id, client.home.access) == (
        "org_nw",
        "svc-legal",
        "watch",
    )
    # The Personal account has no shared workspaces to look in.
    searched = [params for method, path, params, _ in fake.calls if path == "/api/v1/workspaces/"]
    assert searched == [None, {"organization_id": "org_nw"}]


def test_a_name_two_workspaces_share_asks_for_an_id(backend) -> None:
    twin = _workspace("ws_support_2", "Support", "org_acme", {"id": "svc-2", "access": "operate"})
    backend(workspaces={None: [SUPPORT, twin]})
    with pytest.raises(errors.RemoteError) as exc:
        _client(home.HomeChoice("workspace", "Support", "--workspace"))
    assert exc.value.type == "invalid_argument"
    assert "ws_support" in str(exc.value) and "ws_support_2" in str(exc.value)


def test_an_id_in_another_organization_wins_over_a_name_in_the_selected_one(backend) -> None:
    """A workspace named like another workspace's id does not take its place."""
    impostor = _workspace(
        "ws_acme", "ws_legal", "org_acme", {"id": "svc-acme", "access": "operate"}
    )
    backend(workspaces={None: [impostor], "org_nw": [LEGAL]})
    client = _client(home.HomeChoice("workspace", "ws_legal", "--workspace"))
    assert client.service_account_id == "svc-legal"


def test_a_name_is_the_selected_organizations_own_workspace_first(backend) -> None:
    """A workspace of the same name shared from another organization appears
    in the selected organization's listing too; the selected one's own wins."""
    shared = _workspace("ws_nw_support", "Support", "org_nw", {"id": "svc-nw", "access": "operate"})
    other = _workspace(
        "ws_nw_support_2", "Support", "org_nw", {"id": "svc-nw2", "access": "operate"}
    )
    backend(workspaces={None: [shared, SUPPORT], "org_nw": [shared, other]})
    client = _client(home.HomeChoice("workspace", "Support", "--workspace"))
    assert client.service_account_id == "svc-support"


def test_another_companys_listing_failing_leaves_a_selected_match_standing(
    backend, monkeypatch
) -> None:
    fake = backend()
    answer = fake.request

    def request(method, url, headers=None, params=None, **kwargs):
        if (params or {}).get("organization_id") == "org_nw":
            raise remote.requests.ConnectionError("timed out")
        return answer(method, url, headers=headers, params=params, **kwargs)

    monkeypatch.setattr(fake, "request", request)
    client = _client(home.HomeChoice("workspace", "Support", "--workspace"))
    assert client.service_account_id == "svc-support"
    # Without a match in the selected organization, the failure is the answer.
    with pytest.raises(errors.RemoteError, match="timed out"):
        _client(home.HomeChoice("workspace", "Legal", "--workspace"))


def test_a_name_only_elsewhere_still_asks_for_an_id_when_two_share_it(backend) -> None:
    first = _workspace("ws_nw_a", "Ops", "org_nw", {"id": "svc-a", "access": "operate"})
    second = _workspace("ws_nw_b", "Ops", "org_nw", {"id": "svc-b", "access": "operate"})
    backend(workspaces={None: [SUPPORT], "org_nw": [first, second]})
    with pytest.raises(errors.RemoteError) as exc:
        _client(home.HomeChoice("workspace", "Ops", "--workspace"))
    assert exc.value.type == "invalid_argument"
    assert "ws_nw_a" in str(exc.value) and "ws_nw_b" in str(exc.value)


def test_a_workspace_without_shared_sessions_says_so(backend) -> None:
    backend()
    with pytest.raises(errors.RemoteError, match="no workspace sessions") as exc:
        _client(home.HomeChoice("workspace", "Drafts", "--workspace"))
    assert exc.value.type == "home_unavailable"


def test_an_unknown_workspace_is_not_found(backend) -> None:
    backend()
    with pytest.raises(errors.RemoteError) as exc:
        _client(home.HomeChoice("workspace", "Nope", "--workspace"))
    assert exc.value.type == "home_not_found"


def test_organization_alone_is_the_selected_one(backend) -> None:
    backend()
    client = _client(home.HomeChoice("organization", None, "--organization-sessions"))
    assert client.home is not None
    assert (client.home.type, client.home.id, client.service_account_id) == (
        "organization",
        "org_acme",
        "svc-org",
    )


def test_a_command_named_like_an_organization_is_still_the_command(backend) -> None:
    """A member of an organization named Session runs `--organization-sessions
    session list` in the selected organization's sessions."""
    backend(organizations=[ACME, {**NORTHWIND, "name": "Session", "slug": "session"}])
    _, choice = home.extract_home_options(["--organization-sessions", "session", "list"], {})
    assert choice is not None
    client = _client(choice)
    assert client.service_account_id == "svc-org"


def test_a_selected_personal_account_has_no_organization_sessions(backend) -> None:
    backend(organizations=[{**PERSONAL, "is_active": True}, {**ACME, "is_active": False}])
    with pytest.raises(errors.RemoteError, match="Personal account") as exc:
        _client(home.HomeChoice("organization", None, "--organization-sessions"))
    assert exc.value.type == "home_unavailable"


def test_an_organization_whose_sessions_the_person_may_not_view_says_so(backend) -> None:
    backend()
    with pytest.raises(errors.RemoteError, match="Northwind") as exc:
        _client(home.HomeChoice("organization", "northwind", "--organization-sessions"))
    assert exc.value.type == "home_unavailable"


# ---------------------------------------------------------------------------
# A home's first use
# ---------------------------------------------------------------------------


def test_an_unstarted_home_has_no_sessions_for_a_command_that_starts_none(backend) -> None:
    fake = backend()
    with pytest.raises(errors.RemoteError) as exc:
        _client(home.HomeChoice("workspace", "Fresh", "--workspace"))
    assert exc.value.type == "home_not_started"
    assert "--workspace ws_fresh session new" in str(exc.value)
    assert not [call for call in fake.calls if call[0] == "PUT"]


def test_a_watcher_is_not_told_to_start_a_home(backend) -> None:
    backend()
    with pytest.raises(errors.RemoteError) as exc:
        _client(home.HomeChoice("workspace", "Watched", "--workspace"))
    assert "session new" not in str(exc.value)


def test_a_command_that_starts_a_session_creates_the_service_account(backend) -> None:
    fake = backend()
    client = _client(home.HomeChoice("workspace", "Fresh", "--workspace"), unstarted_home="start")
    put = [call for call in fake.calls if call[0] == "PUT"]
    assert [call[1] for call in put] == ["/api/v1/workspaces/ws_fresh/service-account"]
    assert home.SERVICE_ACCOUNT_HEADER not in put[0][3]
    assert client.service_account_id == "svc-new"


def test_starting_the_organization_uses_its_own_route(backend) -> None:
    unstarted = {**ACME, "service_account": {"id": None, "access": "operate"}}
    fake = backend(organizations=[unstarted])
    _client(
        home.HomeChoice("organization", None, "--organization-sessions"), unstarted_home="start"
    )
    assert [call[1] for call in fake.calls if call[0] == "PUT"] == [
        "/api/v1/organizations/org_acme/service-account"
    ]


def test_describe_reports_an_unstarted_home_as_it_is(backend) -> None:
    backend()
    client = _client(
        home.HomeChoice("workspace", "Fresh", "--workspace"), unstarted_home="describe"
    )
    assert client.home is not None
    assert client.home.describe() == {
        "id": None,
        "access": "operate",
        "home": {"type": "workspace", "id": "ws_fresh", "name": "Fresh"},
    }
    assert client.service_account_id is None


# ---------------------------------------------------------------------------
# Working in it
# ---------------------------------------------------------------------------


def test_a_home_keeps_its_own_sandbox_and_anchor_session(backend) -> None:
    backend()
    person = remote.RemoteClient()
    workspace = _client(home.HomeChoice("workspace", "Support", "--workspace"))
    organization = _client(home.HomeChoice("organization", None, "--organization-sessions"))
    assert len({person.state_key, workspace.state_key, organization.state_key}) == 3

    remote.update_state(person.state_key, session_id="ses_mine")
    assert remote.load_state(workspace.state_key) == {}


def test_session_paths_are_under_the_service_accounts_root(backend, monkeypatch) -> None:
    backend()
    client = _client(home.HomeChoice("workspace", "Support", "--workspace"))
    monkeypatch.setattr(
        remote.RemoteClient, "_own_user_id", lambda self: pytest.fail("the person's root")
    )
    assert client.session_dir("ses_1") == "/workspaces/user_svc-support/.sessions/ses_1"


def test_session_links_open_under_the_service_accounts_prefix(backend) -> None:
    backend()
    client = _client(home.HomeChoice("workspace", "Support", "--workspace"))
    assert commands._session_urls(client, "ses_1") == {
        "session_url": f"{APP}/app/a/svc-support/s/ses_1"
    }


def test_auth_status_names_the_home(backend, monkeypatch, capsys) -> None:
    from scriptit_cli import auth, output

    backend()
    monkeypatch.setattr(
        auth, "load_credentials", lambda profile=None: {"api_url": API, "profile": "default"}
    )
    monkeypatch.setattr(auth, "get_fresh_id_token", lambda creds=None: "tok")
    monkeypatch.setattr(
        auth.requests, "get", lambda *a, **k: _Response({"id": "u_me", "email": None})
    )
    home.select(home.HomeChoice("workspace", "Fresh", "--workspace"))
    output.set_json_mode(True)
    auth.AuthCommands().status()
    result = json.loads(capsys.readouterr().out)
    assert result["user"]["id"] == "u_me"
    assert result["service_account"] == {
        "id": None,
        "access": "operate",
        "home": {"type": "workspace", "id": "ws_fresh", "name": "Fresh"},
    }
