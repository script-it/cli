"""The accounts a person works as: their own, and service accounts.

A shared workspace of a company, and the company itself, each have a service
account once their first session starts: an account nobody signs in as,
whose sandbox, sessions, triggers and connections belong to the workspace or
the organization rather than to one person. These are the app's workspace
sessions and organization sessions. People work in them with their own
credential: every request names the service account in the
``X-Scriptit-Service-Account`` header, and Script.it reads what the person
may do there (operate, or only watch) on every request.

``scriptit auth accounts`` lists them as the app's account menu does: each
organization the person belongs to and, under it, the service accounts they
reach there, each with its workspace or organization. A global option before
the command names one by its id for one invocation::

    scriptit auth accounts
    scriptit --service-account svc-123 session new
    scriptit --service-account svc-123 exec -- ls

``SCRIPTIT_SERVICE_ACCOUNT`` names one the same way for a whole process, such
as an agent harness's environment. An option on the command line wins over
it. Nothing is stored: without either, commands work in the person's own
account.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from scriptit_cli.errors import RemoteError

SERVICE_ACCOUNT_HEADER = "X-Scriptit-Service-Account"
ENV_SERVICE_ACCOUNT = "SCRIPTIT_SERVICE_ACCOUNT"
OPTION = "--service-account"

_LIST_HINT = "`scriptit auth accounts` lists the accounts you can work as"


@dataclass(frozen=True)
class Choice:
    """The service account an invocation names, before it is read."""

    id: str
    # Where it was named: the option, or the environment variable.
    source: str


@dataclass(frozen=True)
class ServiceAccount:
    """A service account as the person reaches it."""

    id: str
    # Its home's name: the workspace's, or the organization's.
    name: str
    organization_id: str
    # The shared workspace it is the service account of, or None for the
    # organization's own.
    workspace_id: Optional[str]
    # ``operate`` or ``watch``.
    access: str

    @property
    def home_type(self) -> str:
        return "workspace" if self.workspace_id else "organization"

    def label(self) -> str:
        """The service account as the app's account menu names it:
        ``Support (workspace sessions)``."""
        return f"{self.name} ({self.home_type} sessions)"

    def describe(self) -> Dict[str, Any]:
        """The service account in a command's JSON result."""
        return {
            "id": self.id,
            "name": self.name,
            "access": self.access,
            "home": {
                "type": self.home_type,
                "id": self.workspace_id or self.organization_id,
                "organization_id": self.organization_id,
            },
        }


_choice: Optional[Choice] = None


def select(choice: Optional[Choice]) -> None:
    """Name the service account this invocation works as (``main`` calls it once)."""
    global _choice
    _choice = choice


def selected() -> Optional[Choice]:
    return _choice


class OptionError(RemoteError):
    """The service account option or variable set wrong, before any command ran.

    ``rest`` is the command line after the options: the failure is reported
    as that command's own would be, so a forwarded verb's or ``exec``'s goes
    to stderr.
    """

    type = "invalid_argument"

    def __init__(self, message: str, rest: List[str]) -> None:
        super().__init__(message)
        self.rest = list(rest)


def extract_options(argv: List[str], env: Dict[str, str]) -> Tuple[List[str], Optional[Choice]]:
    """Take ``--service-account <id>`` off the front of ``argv``.

    Only what precedes the command is read: once a command is named, every
    later argument is its own, so a forwarded verb's options reach the
    sandbox untouched. Without the option, ``SCRIPTIT_SERVICE_ACCOUNT`` names
    the service account. A failure is an ``OptionError`` carrying the command
    line after the options.
    """
    args = list(argv)
    choice: Optional[Choice] = None
    while args:
        head, has_value, value = args[0].partition("=")
        if head != OPTION:
            break
        if not has_value:
            if len(args) < 2 or args[1].startswith("-"):
                raise OptionError(f"{OPTION} needs a service account id; {_LIST_HINT}", args[1:])
            value, args = args[1], args[2:]
        else:
            args = args[1:]
        if not value.strip():
            raise OptionError(f"{OPTION} needs a service account id; {_LIST_HINT}", args)
        if choice is not None:
            raise OptionError(f"name one service account: {OPTION}, once", args)
        choice = Choice(value.strip(), OPTION)
    if choice is None:
        named = env.get(ENV_SERVICE_ACCOUNT, "").strip()
        if named:
            choice = Choice(named, ENV_SERVICE_ACCOUNT)
    return args, choice


def read(client: Any, choice: Choice) -> ServiceAccount:
    """The service account ``choice`` names, as the person reaches it.

    ``client`` must not be working as a service account yet: the lookup is
    the person's.
    """
    try:
        body = client.api_json(
            "GET", f"/api/v1/service-accounts/{choice.id}", f"reading service account {choice.id}"
        )
    except RemoteError as exc:
        raise RemoteError(
            f"{exc} ({choice.source}); {_LIST_HINT}", type=exc.type, **exc.members
        ) from exc
    if not isinstance(body, dict) or not body.get("organization_id"):
        raise RemoteError(f"reading service account {choice.id}: unexpected response")
    return ServiceAccount(
        id=str(body.get("service_account_id") or choice.id),
        name=str(body.get("name") or choice.id),
        organization_id=str(body["organization_id"]),
        workspace_id=body.get("workspace_id") or None,
        access=str(body.get("access") or "watch"),
    )


# ---------------------------------------------------------------------------
# Listing them
# ---------------------------------------------------------------------------


def _rows(body: Any, what: str) -> List[Dict[str, Any]]:
    if not isinstance(body, list):
        raise RemoteError(f"{what}: unexpected response")
    return [row for row in body if isinstance(row, dict)]


def _started(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A home row's service account, when it exists."""
    descriptor = row.get("service_account")
    if isinstance(descriptor, dict) and descriptor.get("id"):
        return descriptor
    return None


def list_accounts(client: Any) -> List[Dict[str, Any]]:
    """The accounts the person can work as, by organization: their own
    account in each, and under it the service accounts that exist of the
    homes they reach there, the organization's own first.

    A home whose sessions nobody has started has no service account, so it is
    not listed; its first session in the app starts it.
    """
    listed = []
    for organization in _rows(
        client.api_json("GET", "/api/v1/organizations", "listing your organizations"),
        "listing your organizations",
    ):
        organization_id = str(organization["organization_id"])
        service_accounts = []
        own = _started(organization)
        if own is not None:
            service_accounts.append(
                ServiceAccount(
                    id=str(own["id"]),
                    name=str(organization.get("name") or organization_id),
                    organization_id=organization_id,
                    workspace_id=None,
                    access=str(own.get("access") or "watch"),
                )
            )
        if (
            organization.get("organization_type") == "company"
            and organization.get("status") != "archived"
        ):
            workspaces = _rows(
                client.api_json(
                    "GET",
                    "/api/v1/workspaces/",
                    "listing workspaces",
                    params={"organization_id": organization_id},
                ),
                "listing workspaces",
            )
            for row in sorted(workspaces, key=lambda row: str(row.get("name") or "").casefold()):
                descriptor = _started(row)
                # A workspace shared in from another organization is listed
                # under the organization it belongs to.
                if descriptor is None or row.get("organization_id") != organization_id:
                    continue
                service_accounts.append(
                    ServiceAccount(
                        id=str(descriptor["id"]),
                        name=str(row.get("name") or row["workspace_id"]),
                        organization_id=organization_id,
                        workspace_id=str(row["workspace_id"]),
                        access=str(descriptor.get("access") or "watch"),
                    )
                )
        listed.append(
            {
                "id": organization_id,
                "name": organization.get("name"),
                "personal": bool(organization.get("is_personal")),
                "selected": bool(organization.get("is_active")),
                "service_accounts": [account.describe() for account in service_accounts],
            }
        )
    return listed
