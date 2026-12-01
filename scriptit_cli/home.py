"""Working as a shared workspace's sessions, or an organization's.

A shared workspace of a company, and the company itself, each have a service
account: an account nobody signs in as, whose sandbox, sessions, triggers and
connections belong to the workspace or the organization rather than to one
person. These are the app's workspace sessions and organization sessions.
People work in them with their own credential: every request names the
service account in the ``X-Scriptit-Service-Account`` header, and Script.it
reads what the person may do there (operate, or only watch) on every request.

A global option before the command names the home for one invocation::

    scriptit --workspace Support exec -- ls
    scriptit --organization-sessions session list
    scriptit --organization-sessions=Acme trigger list

``--organization-sessions`` alone is the sessions of the organization selected
for the account in the app, and the word after it is the command; an
organization is named only after ``=``. ``SCRIPTIT_WORKSPACE`` and
``SCRIPTIT_ORGANIZATION_SESSIONS`` name a home the same way for a whole
process, such as an agent harness's environment: ``1`` in the latter is the
selected organization's sessions, and any other value an organization's id or
name. An option on the command line wins over both. Nothing is stored: without
either, commands work in the person's own account.

A home's service account is created at its first use. A command that starts a
session there (``exec``, a forwarded verb, ``session new``) creates it through
the home's own route, as the app does; any other command answers that the home
has no sessions yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from scriptit_cli.errors import RemoteError

SERVICE_ACCOUNT_HEADER = "X-Scriptit-Service-Account"

ENV_WORKSPACE = "SCRIPTIT_WORKSPACE"
ENV_ORGANIZATION = "SCRIPTIT_ORGANIZATION_SESSIONS"

WORKSPACE = "workspace"
ORGANIZATION = "organization"

_WORKSPACE_FLAG = "--workspace"
_ORGANIZATION_FLAG = "--organization-sessions"

# The value of SCRIPTIT_ORGANIZATION_SESSIONS that is the selected
# organization's sessions; any other value names an organization.
_ENV_SELECTED = "1"


@dataclass(frozen=True)
class HomeChoice:
    """The home an invocation names, before it is looked up."""

    type: str
    # A workspace's or organization's id or name. None for the organization
    # selected for the account.
    name: Optional[str]
    # Where it was named: the option, or the environment variable.
    source: str


@dataclass(frozen=True)
class Home:
    """A home as the person reaches it."""

    type: str
    # The workspace's id, or the organization's.
    id: str
    name: str
    organization_id: str
    # Null until the home's first use creates its service account.
    service_account_id: Optional[str]
    # ``operate`` or ``watch``.
    access: str

    def label(self) -> str:
        """The home as the app's account menu names it: ``Support (workspace
        sessions)``."""
        return f"{self.name} ({self.type} sessions)"

    def describe(self) -> Dict[str, Any]:
        """The home in a command's JSON result."""
        return {
            "id": self.service_account_id,
            "access": self.access,
            "home": {"type": self.type, "id": self.id, "name": self.name},
        }


_choice: Optional[HomeChoice] = None


def select(choice: Optional[HomeChoice]) -> None:
    """Name the home this invocation works in (``main`` calls it once)."""
    global _choice
    _choice = choice


def selected() -> Optional[HomeChoice]:
    return _choice


def _invalid(message: str) -> RemoteError:
    return RemoteError(message, type="invalid_argument")


class HomeOptionError(RemoteError):
    """A home option or variable set wrong, before any command ran.

    ``rest`` is the command line after the options: the failure is reported
    as that command's own would be, so a forwarded verb's or ``exec``'s goes
    to stderr.
    """

    type = "invalid_argument"

    def __init__(self, message: str, rest: List[str]) -> None:
        super().__init__(message)
        self.rest = list(rest)


def _from_environment(env: Dict[str, str], rest: List[str]) -> Optional[HomeChoice]:
    workspace = env.get(ENV_WORKSPACE, "").strip()
    organization = env.get(ENV_ORGANIZATION, "").strip()
    if workspace and organization:
        raise HomeOptionError(f"{ENV_WORKSPACE} and {ENV_ORGANIZATION} are both set; set one", rest)
    if workspace:
        return HomeChoice(WORKSPACE, workspace, ENV_WORKSPACE)
    if organization:
        name = None if organization == _ENV_SELECTED else organization
        return HomeChoice(ORGANIZATION, name, ENV_ORGANIZATION)
    return None


def extract_home_options(
    argv: List[str], env: Dict[str, str]
) -> Tuple[List[str], Optional[HomeChoice]]:
    """Take the home options off the front of ``argv``.

    Only what precedes the command is read: once a command is named, every
    later argument is its own, so a forwarded verb's ``--workspace`` reaches
    the sandbox untouched. A bare ``--organization-sessions`` takes no value:
    the word after it is the command. Without an option, the environment
    names the home. A failure is a ``HomeOptionError`` carrying the command
    line after the options.
    """
    args = list(argv)
    choice: Optional[HomeChoice] = None
    while args:
        token = args[0]
        head, has_value, value = token.partition("=")
        if head == _WORKSPACE_FLAG:
            if not has_value:
                if len(args) < 2 or args[1].startswith("-"):
                    raise HomeOptionError(
                        f"{_WORKSPACE_FLAG} needs a workspace id or name", args[1:]
                    )
                value, args = args[1], args[2:]
            else:
                args = args[1:]
            named = HomeChoice(WORKSPACE, value.strip(), _WORKSPACE_FLAG)
        elif head == _ORGANIZATION_FLAG:
            args = args[1:]
            named = HomeChoice(
                ORGANIZATION, value.strip() if has_value else None, _ORGANIZATION_FLAG
            )
        else:
            break
        if named.type == WORKSPACE and not named.name:
            raise HomeOptionError(f"{_WORKSPACE_FLAG} needs a workspace id or name", args)
        if has_value and named.type == ORGANIZATION and not named.name:
            raise HomeOptionError(f"{_ORGANIZATION_FLAG}= needs an organization id or name", args)
        if choice is not None:
            raise HomeOptionError(
                f"name one home: {_WORKSPACE_FLAG} or {_ORGANIZATION_FLAG}, once", args
            )
        choice = named
    if choice is None:
        choice = _from_environment(env, args)
    return args, choice


# ---------------------------------------------------------------------------
# Looking a home up
# ---------------------------------------------------------------------------


def _rows(body: Any, what: str) -> List[Dict[str, Any]]:
    if not isinstance(body, list):
        raise RemoteError(f"{what}: unexpected response")
    return [row for row in body if isinstance(row, dict)]


def _named(row: Dict[str, Any], wanted: str, *name_keys: str) -> bool:
    folded = wanted.casefold()
    return any(isinstance(row.get(key), str) and row[key].casefold() == folded for key in name_keys)


def _pick(
    rows: List[Dict[str, Any]], wanted: str, id_key: str, *name_keys: str
) -> List[Dict[str, Any]]:
    """The rows ``wanted`` names: the one with that id, else those of that name."""
    by_id = [row for row in rows if row.get(id_key) == wanted]
    if by_id:
        return by_id[:1]
    return [row for row in rows if _named(row, wanted, *name_keys)]


def _home(type_: str, row: Dict[str, Any], id_key: str, organization_id: str) -> Home:
    descriptor = row["service_account"]
    return Home(
        type=type_,
        id=str(row[id_key]),
        name=str(row.get("name") or row[id_key]),
        organization_id=organization_id,
        service_account_id=descriptor.get("id") or None,
        access=str(descriptor.get("access") or "watch"),
    )


def _reachable(row: Dict[str, Any]) -> bool:
    return isinstance(row.get("service_account"), dict)


def _organization_home(organizations: List[Dict[str, Any]], choice: HomeChoice) -> Home:
    wanted = choice.name
    if wanted is None:
        selected_org = next((row for row in organizations if row.get("is_active")), None)
        if selected_org is None:
            raise RemoteError(
                "no organization is selected for your account; name one with "
                f"{_ORGANIZATION_FLAG}=<id or name>",
                type="home_not_found",
            )
        if selected_org.get("is_personal"):
            raise RemoteError(
                "your selected account is your Personal account, which has no "
                f"organization sessions; name a company with {_ORGANIZATION_FLAG}=<id or name>",
                type="home_unavailable",
            )
        found = [selected_org]
    else:
        found = _pick(organizations, wanted, "organization_id", "name", "slug")
        if not found:
            hint = (
                f"; {ENV_ORGANIZATION}={_ENV_SELECTED} is your selected organization's sessions"
                if choice.source == ENV_ORGANIZATION
                else ""
            )
            raise RemoteError(
                f"you are not a member of an organization named {wanted!r}{hint}",
                type="home_not_found",
            )
        if len(found) > 1:
            names = ", ".join(f"{row.get('name')} ({row.get('organization_id')})" for row in found)
            raise _invalid(f"{wanted!r} names more than one organization: {names}; name one by id")
    organization = found[0]
    if not _reachable(organization):
        raise RemoteError(
            f"{organization.get('name')} has no organization sessions you may join: "
            "organization sessions are off for it, or you may not view them",
            type="home_unavailable",
        )
    return _home(
        ORGANIZATION, organization, "organization_id", str(organization["organization_id"])
    )


def _workspace_home(client: Any, organizations: List[Dict[str, Any]], wanted: str) -> Home:
    """The workspace ``wanted`` names.

    An id names its workspace in whichever of the person's organizations it
    is. A name names a workspace the person may work in: one of the selected
    organization's own first, else one shared with it from another
    organization or one of the person's other companies.
    """
    organization_names = {row.get("organization_id"): row.get("name") for row in organizations}
    selected_id = next(
        (row.get("organization_id") for row in organizations if row.get("is_active")), None
    )

    def listing(organization_id: Optional[str]) -> List[Dict[str, Any]]:
        params = {"organization_id": organization_id} if organization_id else None
        return _rows(
            client.api_json("GET", "/api/v1/workspaces/", "listing workspaces", params=params),
            "listing workspaces",
        )

    # The selected organization's listing also holds the workspaces shared
    # with the person from other organizations.
    rows = listing(None)
    if not any(row.get("workspace_id") == wanted for row in rows):
        local = any(
            _reachable(row)
            and _named(row, wanted, "name")
            and row.get("organization_id") == selected_id
            for row in rows
        )
        for organization in organizations:
            if (
                organization.get("is_active")
                or organization.get("organization_type") != "company"
                or organization.get("status") == "archived"
            ):
                continue
            try:
                rows += listing(str(organization["organization_id"]))
            except RemoteError:
                # With a match of the selected organization's own, another
                # company's listing could only find ``wanted`` as an id
                # there; one that cannot be read leaves the match standing.
                if not local:
                    raise

    found = [row for row in rows if row.get("workspace_id") == wanted][:1] or [
        row for row in rows if _named(row, wanted, "name")
    ]
    reachable: Dict[str, Dict[str, Any]] = {}
    for row in found:
        if _reachable(row):
            reachable.setdefault(str(row["workspace_id"]), row)
    own = {
        workspace_id: row
        for workspace_id, row in reachable.items()
        if row.get("organization_id") == selected_id
    }
    candidates = own or reachable
    if len(candidates) > 1:
        names = ", ".join(
            f"{row.get('name')} in {organization_names.get(row.get('organization_id')) or row.get('organization_id')} "
            f"({workspace_id})"
            for workspace_id, row in candidates.items()
        )
        raise _invalid(f"{wanted!r} names more than one workspace: {names}; name one by id")
    if candidates:
        row = next(iter(candidates.values()))
        return _home(WORKSPACE, row, "workspace_id", str(row.get("organization_id") or ""))
    if found:
        raise RemoteError(
            f"{found[0].get('name')} has no workspace sessions: it is private or "
            "a Personal account's, workspace sessions are off for its organization, or you "
            "may not watch its sessions",
            type="home_unavailable",
        )
    raise RemoteError(f"you have no workspace named {wanted!r}", type="home_not_found")


def resolve(client: Any, choice: HomeChoice) -> Home:
    """Look ``choice`` up as the person: ``client`` must not be working in a
    service account yet, since workspace listings follow the request's
    account."""
    organizations = _rows(
        client.api_json("GET", "/api/v1/organizations", "listing your organizations"),
        "listing your organizations",
    )
    if choice.type == ORGANIZATION:
        return _organization_home(organizations, choice)
    return _workspace_home(client, organizations, str(choice.name))


def ensure_service_account(client: Any, home: Home) -> str:
    """The home's service account, created now if this is its first use."""
    path = (
        f"/api/v1/workspaces/{home.id}/service-account"
        if home.type == WORKSPACE
        else f"/api/v1/organizations/{home.id}/service-account"
    )
    body = client.api_json("PUT", path, f"starting {home.label()}")
    service_account_id = body.get("service_account_id") if isinstance(body, dict) else None
    if not isinstance(service_account_id, str) or not service_account_id:
        raise RemoteError(f"starting {home.label()}: no service account in the response")
    return service_account_id


def not_started(home: Home) -> RemoteError:
    message = f"{home.name} has no {home.type} sessions yet"
    if home.access == "operate":
        flag = (
            f"--workspace {home.id}"
            if home.type == WORKSPACE
            else f"{_ORGANIZATION_FLAG}={home.organization_id}"
        )
        message += f"; `scriptit {flag} session new` starts its first"
    return RemoteError(
        message,
        type="home_not_started",
        home={"type": home.type, "id": home.id, "name": home.name},
    )
