"""Workstation-side commands for remote sandbox access.

``fs`` wraps the platform's file API; ``session`` manages the sticky anchor
session that remote shell commands run in; ``context`` fetches the complete
agent context; ``sandbox`` surfaces lifecycle state. These are client
conveniences — every other verb passes through and runs inside the sandbox.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, Optional

from scriptit_cli import MIN_SANDBOX_CLI_VERSION
from scriptit_cli.analytics import analytics
from scriptit_cli.client import detect_client
from scriptit_cli.errors import ScriptItError
from scriptit_cli.output import emit, fail, fail_with
from scriptit_cli.remote import ENV_SESSION, RemoteClient, api_refusal, update_state


def _session_urls(client: RemoteClient, session_id: Optional[str]) -> Dict[str, Optional[str]]:
    if not client.app_url or not session_id:
        return {"session_url": None}
    # A service account's sessions live under its own prefix in the app.
    account = f"/a/{client.service_account_id}" if client.service_account_id else ""
    return {"session_url": f"{client.app_url}/app{account}/s/{session_id}"}


def _account_fields(client: RemoteClient) -> Dict[str, Any]:
    """The service account a result's session belongs to, when the invocation
    named one."""
    account = client.service_account
    return {"service_account": account.describe()} if account is not None else {}


def _print_account(client: RemoteClient) -> None:
    account = client.service_account
    if account is not None:
        print(f"as:      {account.label()}; you {account.access}")


def _fetch_context_bundle(
    client: RemoteClient,
    sandbox_id: str,
    session_id: str,
) -> Dict[str, Any]:
    # The sandbox assembles the briefing from its own state (integrations,
    # skills, its CLI version, mounted workspaces); this side contributes
    # only what the sandbox cannot know — which session, the app origin the
    # client logged into, and the client's compatibility floor.
    context_data: Dict[str, Any] = {
        "session_id": session_id,
        **_session_urls(client, session_id),
        "minimum_sandbox_version": MIN_SANDBOX_CLI_VERSION,
    }
    return client.agent_context(sandbox_id, context_data)


def _client_or_exit() -> RemoteClient:
    try:
        return RemoteClient()
    except ScriptItError as exc:
        fail_with(exc)


def _run(fn, *args: Any, **kwargs: Any) -> Any:
    # OSError covers local-file failures (push of a missing file, pull into
    # an unwritable path) — formatted like transport errors, no traceback.
    try:
        return fn(*args, **kwargs)
    except ScriptItError as exc:
        fail_with(exc)
    except OSError as exc:
        fail(str(exc), type="file_error")


def show_context() -> None:
    """Fetch and print the complete external-agent context for this session."""
    client = _client_or_exit()
    sandbox_id = _run(client.ensure_sandbox)
    session_id, _, _ = client.anchor()
    if not session_id:
        fail("no current session; run `scriptit session new` first", type="invalid_argument")
    if not _run(client.session_exists, sandbox_id, session_id):
        fail(
            f"session {session_id} not found in sandbox {sandbox_id}",
            type="session_not_found",
            session_id=session_id,
        )
    attributed_client = _run(client.ensure_session_attribution, sandbox_id, session_id)
    if attributed_client:
        update_state(client.state_key, client=attributed_client)
    bundle = _run(_fetch_context_bundle, client, sandbox_id, session_id)
    emit(bundle, lambda: print(bundle["markdown"]))


class FsCommands:
    """Files in your sandbox. A relative path starts where `exec` runs, the
    current session's directory (workspaces/<wid>/..., data_files/...)."""

    def read(self, path: str) -> None:
        """Print a sandbox file to stdout (bytes pass through unmodified)."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        path = _run(client.resolve_fs_path, sandbox_id, path)
        data: bytes = _run(client.fs_read, sandbox_id, path)
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    def write(self, path: str, content: str) -> None:
        """Write text content to a sandbox file (creates parent dirs)."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        path = _run(client.resolve_fs_path, sandbox_id, path)
        _run(client.fs_write, sandbox_id, path, content)
        emit(
            {"path": path, "bytes": len(content.encode("utf-8"))},
            lambda: print(f"Wrote {path}"),
        )

    def push(self, local: str, remote: str) -> None:
        """Upload a local file into the sandbox (binary-safe, ≤30MB)."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        remote = _run(client.resolve_fs_path, sandbox_id, remote)
        _run(client.fs_upload, sandbox_id, remote, local)
        emit(
            {"local": local, "remote": remote},
            lambda: print(f"Pushed {local} -> {remote}"),
        )

    def pull(self, remote: str, local: str) -> None:
        """Download a sandbox file to a local path (parents auto-created).

        A directory destination gets the remote basename appended, so
        ``scriptit fs pull /remote/report.txt .`` lands ``./report.txt``.
        """
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        remote = _run(client.resolve_fs_path, sandbox_id, remote)
        data: bytes = _run(client.fs_read, sandbox_id, remote)
        # A trailing slash names a directory even before it exists.
        if os.path.isdir(local) or local.endswith(("/", os.sep)):
            local = os.path.join(local, os.path.basename(remote.rstrip("/")))

        def _write_local() -> None:
            parent = os.path.dirname(local)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(local, "wb") as f:
                f.write(data)

        # An unwritable or invalid destination is an ordinary error, not a
        # traceback — the same treatment the remote half already gets.
        _run(_write_local)
        emit(
            {"remote": remote, "local": local, "bytes": len(data)},
            lambda: print(f"Pulled {remote} -> {local} ({len(data)} bytes)"),
        )


_ANCHOR_SOURCES = {
    "env": f"{ENV_SESSION} environment variable",
    "state": "sticky anchor for this login",
    "none": "none yet",
}


class SessionCommands:
    """The anchor session remote commands run in (visible in the app UI)."""

    def new(self) -> None:
        """Create a fresh anchor session and make it current."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        session_id = _run(client.create_session, sandbox_id)
        update_state(
            client.state_key,
            sandbox_id=sandbox_id,
            session_id=session_id,
            client=detect_client(),
        )
        # The funnel's first real step: a harness that gets this far has a
        # working credential and a live sandbox to drive.
        analytics.track("cli_session_created")

        def _human() -> None:
            account = client.service_account
            where = f" as {account.label()}" if account is not None else ""
            print(f"Anchor session{where}: {session_id} (sandbox {sandbox_id})")

        payload: Dict[str, Any] = {
            "session_id": session_id,
            "sandbox_id": sandbox_id,
            **_account_fields(client),
        }
        emit(payload, _human)

    def current(self) -> None:
        """Show the current anchor session, where it came from, and its app URL."""
        client = _client_or_exit()
        session_id, sandbox_id, source = client.anchor()
        # Carried here as well as in `context`: this is the command an agent
        # runs when it already has a session and just needs to know which, and
        # a link it cannot get here is a link it will try to build itself.
        link = _session_urls(client, session_id)

        def _human() -> None:
            if not session_id:
                print("No anchor session yet — one is created on first use.")
                return
            print(f"session: {session_id}")
            print(f"sandbox: {sandbox_id}")
            print(f"source:  {_ANCHOR_SOURCES[source]}")
            _print_account(client)
            if link["session_url"]:
                print(f"app:     {link['session_url']}")

        emit(
            {
                "session_id": session_id,
                "sandbox_id": sandbox_id,
                "anchor_source": source,
                **link,
                **_account_fields(client),
            },
            _human,
        )

    def use(self, session_id: str) -> None:
        """Point remote commands at an existing session id."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        if not _run(client.session_exists, sandbox_id, session_id):
            fail(
                f"session {session_id} not found in sandbox {sandbox_id}",
                type="session_not_found",
                session_id=session_id,
            )
        attributed_client = _run(client.ensure_session_attribution, sandbox_id, session_id)
        update_state(
            client.state_key,
            sandbox_id=sandbox_id,
            session_id=session_id,
            client=attributed_client,
        )

        def _human() -> None:
            print(f"Anchor session set to {session_id}")

        payload: Dict[str, Any] = {
            "session_id": session_id,
            "sandbox_id": sandbox_id,
        }
        emit(payload, _human)

    def list(self, page_size: int = 20) -> None:
        """List recent sessions in the sandbox."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        resp = _run(
            client.request,
            "GET",
            f"/api/v1/sandbox/{sandbox_id}/proxy/sessions/list",
            params={"pageSize": page_size},
            timeout=60,
        )
        if resp.status_code != 200:
            fail_with(api_refusal("sessions list failed", resp))
        sessions = resp.json().get("sessions") or []
        current, _, _ = client.anchor()

        def _human() -> None:
            for entry in sessions:
                sid = entry.get("id") or entry.get("sessionId")
                title = (entry.get("title") or "").strip() or "(untitled)"
                print(f"{sid}  {title}{' *' if sid == current else ''}")

        emit({"current": current, "sessions": sessions}, _human)


class SandboxCommands:
    """Sandbox lifecycle, as seen from outside."""

    def status(self) -> None:
        """Show your sandboxes and their states."""
        client = _client_or_exit()
        sandboxes = _run(client.list_sandboxes)
        rows = []
        for sb in sandboxes:
            sid = sb.get("sandbox_id")
            resp = _run(
                client.request,
                "GET",
                f"/api/v1/sandbox/{sid}/status",
                wake_on_503=False,
                timeout=30,
            )
            rows.append(
                {
                    "sandbox_id": sid,
                    "state": resp.json().get("state", "unknown")
                    if resp.status_code == 200
                    else "unknown",
                    "is_active": bool(sb.get("is_active")),
                    "workspaces": [
                        w.get("name") or w.get("workspace_id", "?")
                        for w in (sb.get("accessible_workspaces") or [])
                    ],
                }
            )

        def _human() -> None:
            if not rows:
                print("No sandbox yet — one is created on first use.")
                return
            for row in rows:
                active = " (active)" if row["is_active"] else ""
                names = ", ".join(row["workspaces"]) or "-"
                print(f"{row['sandbox_id']}  {row['state']}{active}  workspaces: {names}")

        emit({"sandboxes": rows}, _human)

    def wake(self) -> None:
        """Wake the active sandbox (resume if paused) and wait until ready."""
        client = _client_or_exit()
        sandbox_id = _run(client.ensure_sandbox)
        emit(
            {"sandbox_id": sandbox_id, "state": "ready"},
            lambda: print(f"Sandbox {sandbox_id} is ready."),
        )
