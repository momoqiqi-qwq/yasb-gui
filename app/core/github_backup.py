"""GitHub Contents API backups for the user's YASB configuration.

The repository and scheduling preferences are stored in ``settings.json``.  A
personal access token is deliberately kept in a separate Windows DPAPI
protected file so it never appears in preferences, URLs, archives, or logs.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.constants import APP_DATA_DIR, APP_VERSION
from core.logger import error, warning
from core.preferences import get_preferences

BACKUP_ROOT = ".yasb-gui/backups"
DEFAULT_BRANCH = "main"
DEFAULT_APP_NAME = "YASB-GUI"
TOKEN_FILENAME = "github-token.dpapi"


@dataclass(frozen=True)
class GitHubBackupEntry:
    """A remote backup file returned by the GitHub Contents API."""

    name: str
    path: str
    sha: str = ""
    size: int = 0
    download_url: str = ""

    @property
    def display_size(self) -> str:
        if self.size < 1024:
            return f"{self.size} B"
        if self.size < 1024 * 1024:
            return f"{self.size / 1024:.1f} KB"
        return f"{self.size / (1024 * 1024):.1f} MB"

    def __str__(self) -> str:
        return f"{self.name}  ({self.display_size})"


class GitHubBackupError(RuntimeError):
    """An actionable GitHub backup error without secret material."""


class GitHubBackupService:
    """Create, upload, inspect, and remove private GitHub configuration backups."""

    _timer_lock = threading.Lock()
    _timer: threading.Timer | None = None

    def __init__(self, config_manager=None):
        self.config_manager = config_manager
        self._last_backup: datetime | None = None

    @property
    def last_backup(self) -> datetime | None:
        return self._last_backup

    @property
    def token_path(self) -> Path:
        return Path(APP_DATA_DIR) / TOKEN_FILENAME

    @property
    def device_name(self) -> str:
        return os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "device"

    @property
    def device_slug(self) -> str:
        value = re.sub(r"[^A-Za-z0-9_-]+", "-", self.device_name).strip("-")
        return value or "device"

    @property
    def app_name(self) -> str:
        """Return a stable, GitHub-safe application name for the default repo."""
        value = re.sub(r"[^A-Za-z0-9._-]+", "-", DEFAULT_APP_NAME).strip("-")
        return value or DEFAULT_APP_NAME

    @property
    def default_repository_name(self) -> str:
        return f"Backup-{self.app_name}"

    @property
    def default_repository_hint(self) -> str:
        return f"{self.default_repository_name} (Private)"

    def set_config_manager(self, manager) -> None:
        self.config_manager = manager

    # ---- Token storage -------------------------------------------------

    def has_token(self) -> bool:
        return bool(self.read_token())

    def read_token(self) -> str | None:
        try:
            if not self.token_path.is_file():
                return None
            return self._dpapi_unprotect(self.token_path.read_bytes()).decode("utf-8")
        except Exception as exc:
            # Do not include token bytes or the token path in the log message.
            warning(f"Unable to read protected GitHub token: {type(exc).__name__}")
            return None

    def save_token(self, token: str | None) -> None:
        if not token or not token.strip():
            self.delete_token()
            return
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        protected = self._dpapi_protect(token.strip().encode("utf-8"))
        self.token_path.write_bytes(protected)

    def delete_token(self) -> None:
        try:
            self.token_path.unlink(missing_ok=True)
        except OSError as exc:
            warning(f"Unable to delete protected GitHub token: {type(exc).__name__}")

    # ---- Repository and API helpers -----------------------------------

    @staticmethod
    def parse_repository(repository: str) -> tuple[str, str]:
        """Parse accepted GitHub URL forms and reject non-GitHub hosts."""
        value = (repository or "").strip()
        if value.startswith("git@github.com:"):
            value = "https://github.com/" + value[len("git@github.com:") :]
        if "://" not in value:
            value = "https://github.com/" + value.lstrip("/")
        if value.lower().endswith(".git"):
            value = value[:-4]
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "github.com":
            raise GitHubBackupError("Repository must be an HTTPS GitHub URL.")
        if parsed.query or parsed.fragment:
            raise GitHubBackupError("Repository URL must not contain a query or fragment.")
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
            raise GitHubBackupError("Repository must contain an owner and repository name.")
        return parts[0], parts[1]

    @staticmethod
    def repository_url(owner: str, repository: str) -> str:
        return f"https://github.com/{owner}/{repository}.git"

    @staticmethod
    def normalize_branch(branch: str | None) -> str:
        value = (branch or "").strip()
        if not value or any(part in ("", ".", "..") for part in value.split("/")):
            return DEFAULT_BRANCH
        return value[:255]

    @staticmethod
    def _api_repo(owner: str, repository: str) -> str:
        return "https://api.github.com/repos/" + urllib.parse.quote(owner) + "/" + urllib.parse.quote(repository)

    @classmethod
    def _api_contents(cls, owner: str, repository: str, path: str) -> str:
        encoded = "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))
        return f"{cls._api_repo(owner, repository)}/contents/{encoded}"

    @staticmethod
    def _request(method: str, url: str, token: str, payload: dict[str, Any] | None = None) -> Any:
        # The token is only ever put in an in-memory request header.
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"YASB-GUI/{APP_VERSION}",
            "Authorization": f"Bearer {token}",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
                message = json.loads(body).get("message", body)
            except Exception:
                message = "GitHub returned an error."
            raise GitHubBackupError(f"GitHub request failed ({exc.code}): {message}") from None
        except urllib.error.URLError as exc:
            raise GitHubBackupError(f"Unable to reach GitHub: {exc.reason}") from None

    def _require_token(self, token: str | None = None) -> str:
        value = (token or self.read_token() or "").strip()
        if not value:
            raise GitHubBackupError("A GitHub Personal Access Token is required.")
        return value

    def _settings_repository(self) -> str:
        return get_preferences().get("github_backup_repository", "") or ""

    def is_connected(self) -> bool:
        return bool(self._settings_repository().strip() and self.has_token())

    def verify_connection(self, repository: str, branch: str | None = None, token: str | None = None) -> str:
        owner, repo = self.parse_repository(repository)
        value = self._require_token(token)
        data = self._request("GET", self._api_repo(owner, repo), value)
        if not isinstance(data, dict):
            raise GitHubBackupError("GitHub returned an invalid repository response.")
        if data.get("private") is False:
            raise GitHubBackupError("The backup repository must be private.")
        selected_branch = self.normalize_branch(branch or data.get("default_branch"))
        return f"{data.get('full_name', f'{owner}/{repo}')} @ {selected_branch}"

    def connect(self, repository: str, branch: str | None, token: str, create_if_missing: bool = False) -> str:
        """Verify and persist a connection, optionally creating the default private repo."""
        token = self._require_token(token)
        prefs = get_preferences()
        repository = (repository or "").strip()

        if create_if_missing and not repository:
            data = self._request("GET", "https://api.github.com/user", token)
            owner = str(data.get("login", "")).strip() if isinstance(data, dict) else ""
            if not owner:
                raise GitHubBackupError("GitHub did not return the current user.")
            repo_name = self.default_repository_name
            repo_url = self._api_repo(owner, repo_name)
            try:
                existing = self._request("GET", repo_url, token)
            except GitHubBackupError as exc:
                if "(404)" not in str(exc):
                    raise
                existing = None
            if existing is None:
                existing = self._request(
                    "POST",
                    "https://api.github.com/user/repos",
                    token,
                    {
                        "name": repo_name,
                        "private": True,
                        "description": "Private YASB GUI configuration backups",
                    },
                )
            if not isinstance(existing, dict) or existing.get("private") is False:
                raise GitHubBackupError("The default backup repository is not private.")
            owner = str(existing.get("owner", {}).get("login") or owner)
            repository = self.repository_url(owner, repo_name)
            branch = existing.get("default_branch") or DEFAULT_BRANCH
        else:
            if not repository:
                raise GitHubBackupError("Enter a GitHub repository or use the default private repository.")
            owner, repo = self.parse_repository(repository)
            details = self._request("GET", self._api_repo(owner, repo), token)
            if not isinstance(details, dict) or details.get("private") is False:
                raise GitHubBackupError("The backup repository must be private.")
            repository = self.repository_url(owner, repo)
            branch = self.normalize_branch(branch or details.get("default_branch"))

        # Persist only after the API verification/create flow has succeeded.
        prefs.set("github_backup_repository", repository)
        prefs.set("github_backup_branch", self.normalize_branch(branch))
        self.save_token(token)
        return f"{repository} @ {self.normalize_branch(branch)}"

    def disconnect(self) -> None:
        prefs = get_preferences()
        prefs.set("github_backup_repository", "")
        prefs.set("github_backup_branch", DEFAULT_BRANCH)
        prefs.set("github_auto_backup_enabled", False)
        self.delete_token()
        self._cancel_timer()

    # ---- Local archive and remote contents -----------------------------

    def _config_directory(self) -> Path:
        if self.config_manager is None:
            raise GitHubBackupError("The YASB configuration manager is not available.")
        path = Path(self.config_manager._config_dir).resolve()
        if not path.is_dir():
            raise GitHubBackupError("The YASB configuration directory does not exist.")
        return path

    def _create_archive(self, output: Path) -> None:
        root = self._config_directory()
        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for source in sorted(root.rglob("*")):
                if source.is_file() and not source.is_symlink():
                    archive.write(source, source.relative_to(root).as_posix())

    def backup_now(self) -> GitHubBackupEntry:
        owner, repo = self.parse_repository(self._settings_repository())
        branch = self.normalize_branch(get_preferences().get("github_backup_branch", DEFAULT_BRANCH))
        token = self._require_token()
        temporary = Path(os.environ.get("TEMP", os.environ.get("TMP", "."))) / (
            f"yasb-github-{uuid.uuid4().hex}.zip"
        )
        try:
            self._create_archive(temporary)
            encoded = base64.b64encode(temporary.read_bytes()).decode("ascii")
            stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
            remote_path = f"{BACKUP_ROOT}/{self.device_slug}/YASB_{stamp}.zip"
            data = self._request(
                "PUT",
                self._api_contents(owner, repo, remote_path),
                token,
                {"message": f"YASB backup {stamp}", "content": encoded, "branch": branch},
            )
            self._last_backup = datetime.now()
            content = data.get("content", {}) if isinstance(data, dict) else {}
            return GitHubBackupEntry(
                name=Path(remote_path).name,
                path=remote_path,
                sha=str(content.get("sha", "")),
                size=temporary.stat().st_size,
                download_url=str(content.get("download_url", "")),
            )
        finally:
            temporary.unlink(missing_ok=True)

    def list_backups(self) -> list[GitHubBackupEntry]:
        owner, repo = self.parse_repository(self._settings_repository())
        branch = self.normalize_branch(get_preferences().get("github_backup_branch", DEFAULT_BRANCH))
        token = self._require_token()
        path = f"{BACKUP_ROOT}/{self.device_slug}"
        url = self._api_contents(owner, repo, path) + "?ref=" + urllib.parse.quote(branch, safe="")
        try:
            data = self._request("GET", url, token)
        except GitHubBackupError as exc:
            if "(404)" in str(exc):
                return []
            raise
        if not isinstance(data, list):
            return []
        result = []
        for item in data:
            if not isinstance(item, dict) or item.get("type") != "file":
                continue
            result.append(
                GitHubBackupEntry(
                    name=str(item.get("name", "")),
                    path=str(item.get("path", "")),
                    sha=str(item.get("sha", "")),
                    size=int(item.get("size") or 0),
                    download_url=str(item.get("download_url", "")),
                )
            )
        return sorted(result, key=lambda entry: entry.name, reverse=True)

    def download_backup(self, entry: GitHubBackupEntry, destination: Path) -> None:
        token = self._require_token()
        if not entry or not entry.path:
            raise GitHubBackupError("The selected backup has no valid GitHub path.")
        owner, repo = self.parse_repository(self._settings_repository())
        branch = self.normalize_branch(get_preferences().get("github_backup_branch", DEFAULT_BRANCH))
        url = self._api_contents(owner, repo, entry.path) + "?ref=" + urllib.parse.quote(branch, safe="")
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github.raw+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": f"YASB-GUI/{APP_VERSION}",
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                destination.write_bytes(response.read())
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            raise GitHubBackupError(f"GitHub download failed: {type(exc).__name__}") from None

    def delete_remote_backups(self) -> int:
        owner, repo = self.parse_repository(self._settings_repository())
        branch = self.normalize_branch(get_preferences().get("github_backup_branch", DEFAULT_BRANCH))
        token = self._require_token()
        deleted = 0
        for entry in self.list_backups():
            self._request(
                "DELETE",
                self._api_contents(owner, repo, entry.path),
                token,
                {"message": f"Delete YASB backup {entry.name}", "sha": entry.sha, "branch": branch},
            )
            deleted += 1
        return deleted

    # ---- Automatic scheduling -----------------------------------------

    def notify_local_save(self) -> None:
        prefs = get_preferences()
        if not prefs.get("github_auto_backup_enabled", False) or not self.is_connected():
            return
        minutes = prefs.get("github_auto_backup_interval_minutes", 60)
        try:
            minutes = min(1440, max(1, int(minutes)))
        except (TypeError, ValueError):
            minutes = 60
        self._cancel_timer()
        with self._timer_lock:
            self._timer = threading.Timer(minutes * 60, self._run_scheduled_backup)
            self._timer.daemon = True
            self._timer.start()

    def _run_scheduled_backup(self) -> None:
        try:
            if get_preferences().get("github_auto_backup_enabled", False) and self.is_connected():
                self.backup_now()
        except Exception as exc:
            # Never expose request details or token material in an automatic log.
            error(f"Automatic GitHub backup failed: {type(exc).__name__}")

    def _cancel_timer(self) -> None:
        with self._timer_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    # ---- Windows DPAPI -------------------------------------------------

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    @classmethod
    def _dpapi_protect(cls, plain: bytes) -> bytes:
        if os.name != "nt":
            raise GitHubBackupError("Windows DPAPI is required to protect the GitHub token.")
        return cls._dpapi_call(plain, protect=True)

    @classmethod
    def _dpapi_unprotect(cls, protected: bytes) -> bytes:
        if os.name != "nt":
            raise GitHubBackupError("Windows DPAPI is required to read the GitHub token.")
        return cls._dpapi_call(protected, protect=False)

    @classmethod
    def _dpapi_call(cls, data: bytes, protect: bool) -> bytes:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        source = ctypes.create_string_buffer(data)
        input_blob = cls._DataBlob(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
        output_blob = cls._DataBlob()
        if protect:
            ok = crypt32.CryptProtectData(
                ctypes.byref(input_blob),
                "YASB GUI GitHub token",
                None,
                None,
                None,
                0,
                ctypes.byref(output_blob),
            )
        else:
            ok = crypt32.CryptUnprotectData(
                ctypes.byref(input_blob), None, None, None, None, 0, ctypes.byref(output_blob)
            )
        if not ok:
            raise GitHubBackupError(f"Windows DPAPI failed ({ctypes.get_last_error()}).")
        try:
            return ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(output_blob.pbData)


_service: GitHubBackupService | None = None


def get_github_backup_service(config_manager=None) -> GitHubBackupService:
    """Return the process-wide service used by settings and save hooks."""
    global _service
    if _service is None:
        _service = GitHubBackupService(config_manager)
    elif config_manager is not None:
        _service.set_config_manager(config_manager)
    return _service

