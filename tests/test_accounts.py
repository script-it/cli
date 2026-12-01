"""Working as a service account, named by its id, and listing the accounts."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

import pytest

from scriptit_cli import accounts, commands, errors, remote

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
BILLING = _workspace("ws_billing", "Billing", "org_acme", {"id": "svc-billing", "access": "watch"})
FRESH = _workspace("ws_fresh", "Fresh", "org_acme", {"id": None, "access": "operate"})
DRAFTS = _workspace("ws_drafts", "Drafts", "org_acme", None)
# Northwind's workspace, shared with Acme's members too.
LEGAL = _workspace("ws_legal", "Legal", "org_nw", {"id": "svc-legal", "access": "watch"})

SERVICE_ACCOUNTS = {
    "svc-support": {
        "service_account_id": "svc-support",
        "organization_id": "org_acme",
        "workspace_id": "ws_support",
        "name": "Support",
        "access": "operate",
        "icon": None,
    },
    "svc-org": {
        "service_account_id": "svc-org",
        "organization_id": "org_acme",
        "workspace_id": None,
        "name": "Acme",
        "access": "watch",
        "icon": None,
    },
}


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
    """The routes an account lookup reads, recording each request's headers."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, Optional[dict], Dict[str, str]]] = []

    def request(self, method, url, headers=None, params=None, **_):
        path = url[len(API) :]
        self.calls.append((method, path, params, dict(headers or {})))
        if (method, path) == ("GET", "/api/v1/organizations"):
            return _Response([ACME, NORTHWIND, PERSONAL])
        if (method, path) == ("GET", "/api/v1/workspaces/"):
            organization_id = (params or {}).get("organization_id")
            if organization_id == "org_acme":
                return _Response([SUPPORT, LEGAL, FRESH, DRAFTS, BILLING])
            if organization_id == "org_nw":
                return _Response([LEGAL])
            return _Response([])
        if method == "GET" and path.startswith("/api/v1/service-accounts/"):
            found = SERVICE_ACCOUNTS.get(path.rsplit("/", 1)[1])
            if found is None:
                return _Response(
                    {
                        "type": "about:blank",
                        "title": "Not Found",
                        "status": 404,
                        "detail": "Those sessions are not available to you.",
                        "code": "service_account_not_found",
                    },
                    status=404,
                )
            return _Response(found)
        if path == "/api/v1/sandbox/list":
            return _Response({"sandboxes": []})
        return _Response({"detail": "unexpected"}, status=404)


@pytest.fixture
def backend(monkeypatch):
    def install() -> _Backend:
        fake = _Backend()
        monkeypatch.setattr(
            remote,
            "load_credentials",
            lambda profile=None: {"api_url": API, "app_url": APP, "profile": "default"},
        )
        monkeypatch.setattr(remote, "get_fresh_id_token", lambda creds=None: "tok")
        monkeypatch.setattr(remote.requests, "Session", lambda: fake)
        return fake

    return install


def _client(service_account_id: str, **kwargs) -> remote.RemoteClient:
    accounts.select(accounts.Choice(service_account_id, accounts.OPTION))
    return remote.RemoteClient(**kwargs)


# ---------------------------------------------------------------------------
# Naming one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "rest", "choice"),
    [
        (
            ["--service-account", "svc-1", "exec", "--", "ls"],
            ["exec", "--", "ls"],
            accounts.Choice("svc-1", "--service-account"),
        ),
        (
            ["--service-account=svc-1", "trigger", "list"],
            ["trigger", "list"],
            accounts.Choice("svc-1", "--service-account"),
        ),
        (
            ["trigger", "enable", "--service-account", "x"],
            ["trigger", "enable", "--service-account", "x"],
            None,
        ),
        (
            ["exec", "--", "scriptit", "--service-account", "x"],
            ["exec", "--", "scriptit", "--service-account", "x"],
            None,
        ),
    ],
)
def test_the_option_is_read_only_before_the_command(argv, rest, choice) -> None:
    """After the command every argument is the command's own: a forwarded
    verb's options reach the sandbox's CLI untouched."""
    assert accounts.extract_options(argv, {}) == (rest, choice)


@pytest.mark.parametrize(
    ("argv", "rest"),
    [
        (["--service-account"], []),
        (["--service-account", "--json", "session", "list"], ["--json", "session", "list"]),
        (["--service-account=", "trigger", "list", "--json"], ["trigger", "list", "--json"]),
        (
            ["--service-account", "a", "--service-account", "b", "exec", "--", "ls"],
            ["exec", "--", "ls"],
        ),
    ],
)
def test_an_option_set_wrong_is_refused_with_the_command_after_it(argv, rest) -> None:
    with pytest.raises(accounts.OptionError) as exc:
        accounts.extract_options(argv, {})
    assert exc.value.type == "invalid_argument"
    assert exc.value.rest == rest


@pytest.mark.parametrize(
    ("env", "choice"),
    [
        (
            {"SCRIPTIT_SERVICE_ACCOUNT": "svc-1"},
            accounts.Choice("svc-1", "SCRIPTIT_SERVICE_ACCOUNT"),
        ),
        ({"SCRIPTIT_SERVICE_ACCOUNT": "  "}, None),
        ({}, None),
    ],
)
def test_the_environment_names_one_for_the_whole_process(env, choice) -> None:
    assert accounts.extract_options(["session", "list"], env) == (["session", "list"], choice)


def test_the_option_wins_over_the_environment() -> None:
    _, choice = accounts.extract_options(
        ["--service-account", "svc-2", "session", "list"], {"SCRIPTIT_SERVICE_ACCOUNT": "svc-1"}
    )
    assert choice == accounts.Choice("svc-2", "--service-account")


def test_main_routes_the_command_without_the_option(monkeypatch) -> None:
    from scriptit_cli import main as main_mod

    seen = []
    monkeypatch.setattr(
        main_mod.sys, "argv", ["scriptit", "--service-account", "svc-1", "trigger", "list"]
    )
    monkeypatch.setattr(
        main_mod, "remote_dispatch_if_applicable", lambda argv: seen.append(argv) or 0
    )
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    assert exc.value.code == 0
    assert seen == [["trigger", "list"]]
    assert accounts.selected() == accounts.Choice("svc-1", "--service-account")


def _main_fails(monkeypatch, capsys, *argv: str) -> Tuple[int, str, str]:
    """Run ``scriptit argv`` to its exit: the code, stdout and stderr."""
    from scriptit_cli import main as main_mod

    monkeypatch.setattr(main_mod.sys, "argv", ["scriptit", *argv])
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    out, err = capsys.readouterr()
    return exc.value.code, out, err


def test_main_reports_a_bad_option_as_a_client_commands_json_document(monkeypatch, capsys) -> None:
    code, out, _ = _main_fails(
        monkeypatch, capsys, "--service-account=", "session", "list", "--json"
    )
    assert code == 2
    assert json.loads(out)["error"]["type"] == "invalid_argument"


@pytest.mark.parametrize(
    "argv",
    [
        ("--service-account=", "trigger", "list", "--json"),
        ("--service-account", "a", "--service-account", "b", "exec", "--", "ls"),
    ],
)
def test_main_reports_a_bad_option_of_a_forwarded_command_on_stderr(
    monkeypatch, capsys, argv
) -> None:
    """A forwarded verb's stdout, and exec's, are the sandbox's: the failure
    is the one stderr line the client writes for them."""
    code, out, err = _main_fails(monkeypatch, capsys, *argv)
    assert code == 2
    assert out == ""
    assert json.loads(err.strip().splitlines()[-1])["error"]["type"] == "invalid_argument"


@pytest.mark.parametrize(
    "argv",
    [
        ("session", "new", "--service-account", "svc-1"),
        ("session", "--service-account=svc-1", "new"),
        ("fs", "push", "a.txt", "--service-account", "svc-1"),
    ],
)
def test_the_option_after_a_client_command_is_refused_before_it_runs(
    monkeypatch, capsys, argv
) -> None:
    """Fire would run the command as the person, then complain about the
    argument it could not use."""
    from scriptit_cli import main as main_mod

    monkeypatch.setattr(main_mod, "_route", lambda argv: pytest.fail("the command ran"))
    code, _, err = _main_fails(monkeypatch, capsys, *argv)
    assert code == 2
    assert "--service-account goes before the command" in err


def test_the_option_inside_execs_options_is_refused_on_stderr(monkeypatch, capsys) -> None:
    """Without the refusal, exec would run `--service-account x -- ls` in
    the person's sandbox."""
    from scriptit_cli import main as main_mod

    monkeypatch.setattr(main_mod, "_route", lambda argv: pytest.fail("the command ran"))
    code, out, err = _main_fails(monkeypatch, capsys, "exec", "--service-account", "x", "--", "ls")
    assert code == 2
    assert out == ""
    assert json.loads(err.strip().splitlines()[-1])["error"]["type"] == "invalid_argument"


def test_the_option_in_a_payload_or_a_forwarded_verb_is_left_alone() -> None:
    from scriptit_cli import main as main_mod

    for argv in (
        ["exec", "--", "scriptit", "--service-account", "x"],
        ["trigger", "enable", "--service-account", "x"],
    ):
        assert main_mod._misplaced_option(argv) is None


def test_main_reports_a_bad_option_without_a_command_in_words(monkeypatch, capsys) -> None:
    code, out, err = _main_fails(monkeypatch, capsys, "--service-account", "--json")
    assert code == 2
    assert out == ""
    assert "needs a service account id" in err


# ---------------------------------------------------------------------------
# Working as it
# ---------------------------------------------------------------------------


def test_a_service_account_is_read_as_the_person_and_every_later_request_names_it(
    backend,
) -> None:
    fake = backend()
    client = _client("svc-support")

    assert client.service_account == accounts.ServiceAccount(
        id="svc-support",
        name="Support",
        organization_id="org_acme",
        workspace_id="ws_support",
        access="operate",
    )
    assert client.service_account.label() == "Support (workspace sessions)"
    lookups = list(fake.calls)
    assert [path for _, path, _, _ in lookups] == ["/api/v1/service-accounts/svc-support"]
    assert all(accounts.SERVICE_ACCOUNT_HEADER not in headers for *_, headers in lookups)

    client.list_sandboxes()
    assert fake.calls[-1][3][accounts.SERVICE_ACCOUNT_HEADER] == "svc-support"


def test_the_organizations_own_is_its_organization_sessions(backend) -> None:
    backend()
    client = _client("svc-org")
    assert client.service_account is not None
    assert client.service_account.label() == "Acme (organization sessions)"
    assert client.service_account.describe() == {
        "id": "svc-org",
        "name": "Acme",
        "access": "watch",
        "home": {"type": "organization", "id": "org_acme", "organization_id": "org_acme"},
    }


def test_an_id_the_person_does_not_reach_says_how_to_list_them(backend) -> None:
    backend()
    with pytest.raises(errors.RemoteError) as exc:
        _client("svc-nope")
    assert "scriptit auth accounts" in str(exc.value)
    assert "--service-account" in str(exc.value)


def test_one_the_person_may_only_watch_starts_no_sandbox(backend) -> None:
    fake = backend()
    client = _client("svc-org")

    with pytest.raises(errors.RemoteError) as exc:
        client.ensure_sandbox()

    assert exc.value.type == "service_account_watch_only"
    assert "only watch Acme (organization sessions)" in str(exc.value)
    assert not [call for call in fake.calls if call[1].startswith("/api/v1/sandbox")]


def test_a_service_account_keeps_its_own_sandbox_and_anchor_session(backend) -> None:
    backend()
    person = remote.RemoteClient()
    support = _client("svc-support")
    organization = _client("svc-org")
    assert len({person.state_key, support.state_key, organization.state_key}) == 3

    remote.update_state(person.state_key, session_id="ses_mine")
    assert remote.load_state(support.state_key) == {}


def test_session_paths_are_under_the_service_accounts_root(backend, monkeypatch) -> None:
    backend()
    client = _client("svc-support")
    monkeypatch.setattr(
        remote.RemoteClient, "_own_user_id", lambda self: pytest.fail("the person's root")
    )
    assert client.session_dir("ses_1") == "/workspaces/user_svc-support/.sessions/ses_1"


def test_session_links_open_under_the_service_accounts_prefix(backend) -> None:
    backend()
    client = _client("svc-support")
    assert commands._session_urls(client, "ses_1") == {
        "session_url": f"{APP}/app/a/svc-support/s/ses_1"
    }


def _signed_in(monkeypatch) -> None:
    from scriptit_cli import auth

    monkeypatch.setattr(
        auth, "load_credentials", lambda profile=None: {"api_url": API, "profile": "default"}
    )
    monkeypatch.setattr(auth, "get_fresh_id_token", lambda creds=None: "tok")
    monkeypatch.setattr(
        auth.requests, "get", lambda *a, **k: _Response({"id": "u_me", "email": None})
    )


def test_auth_status_names_the_service_account(backend, monkeypatch, capsys) -> None:
    from scriptit_cli import auth, output

    backend()
    _signed_in(monkeypatch)
    accounts.select(accounts.Choice("svc-support", accounts.OPTION))
    output.set_json_mode(True)
    auth.AuthCommands().status()
    result = json.loads(capsys.readouterr().out)
    assert result["user"]["id"] == "u_me"
    assert result["service_account"]["id"] == "svc-support"
    assert result["service_account"]["home"]["type"] == "workspace"


# ---------------------------------------------------------------------------
# Listing them
# ---------------------------------------------------------------------------


def test_accounts_lists_each_organization_with_its_started_service_accounts(backend) -> None:
    backend()
    listed = accounts.list_accounts(remote.RemoteClient())

    assert [entry["id"] for entry in listed] == ["org_acme", "org_nw", "org_me"]
    acme, northwind, personal = listed
    assert acme["selected"] is True and acme["personal"] is False
    # The organization's own first, then its workspaces by name. Fresh and
    # Drafts have no service account yet; Legal is listed under Northwind,
    # whose workspace it is.
    assert [(entry["id"], entry["access"]) for entry in acme["service_accounts"]] == [
        ("svc-org", "operate"),
        ("svc-billing", "watch"),
        ("svc-support", "operate"),
    ]
    assert acme["service_accounts"][2] == {
        "id": "svc-support",
        "name": "Support",
        "access": "operate",
        "home": {"type": "workspace", "id": "ws_support", "organization_id": "org_acme"},
    }
    assert [entry["id"] for entry in northwind["service_accounts"]] == ["svc-legal"]
    assert personal["personal"] is True and personal["service_accounts"] == []


def test_auth_accounts_lists_them_as_the_person_even_while_working_as_one(
    backend, monkeypatch, capsys
) -> None:
    from scriptit_cli import auth, output

    fake = backend()
    accounts.select(accounts.Choice("svc-support", accounts.OPTION))
    output.set_json_mode(True)
    auth.AuthCommands().accounts()

    result = json.loads(capsys.readouterr().out)
    assert result["working_as"] == "svc-support"
    assert [entry["id"] for entry in result["organizations"]] == ["org_acme", "org_nw", "org_me"]
    assert all(accounts.SERVICE_ACCOUNT_HEADER not in headers for *_, headers in fake.calls)


def test_auth_accounts_does_not_report_an_unlisted_id_as_where_it_works(backend, capsys) -> None:
    from scriptit_cli import auth, output

    backend()
    accounts.select(accounts.Choice("svc-typo", accounts.ENV_SERVICE_ACCOUNT))
    output.set_json_mode(True)
    auth.AuthCommands().accounts()

    out, err = capsys.readouterr()
    assert json.loads(out)["working_as"] is None
    assert "SCRIPTIT_SERVICE_ACCOUNT names svc-typo" in err


def test_auth_accounts_marks_the_selected_organization_in_words(backend, capsys) -> None:
    from scriptit_cli import auth

    backend()
    auth.AuthCommands().accounts()

    out = capsys.readouterr().out
    assert "Acme (org_acme): your own account [selected, working as]" in out
    assert "  Support (workspace sessions)  svc-support  operate" in out
    assert "scriptit --service-account <id> <command>" in out
