#!/usr/bin/env python3
"""Public/private GitHub mirrors and independently restorable tar.zst archives."""
from __future__ import annotations

# Edit these settings, then rerun --install on the machine running the backups.
GITHUB_USER = "HungLo2020"
from pathlib import Path
BACKUP_DESTINATION = Path("/srv/storage/OneDrive/Apps/Programming")
WORK_DIRECTORY = Path.home() / ".local/state/github-backups"
TOKEN_FILE = Path.home() / ".config/github-backups/token"
BITWARDEN_ITEM = "Github Backups"

import argparse
import calendar
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

UTC = timezone.utc
ARCHIVE_TIME_FORMAT = "%Y-%m-%d_%H-%M-%S_UTC"
ARCHIVE_PATTERN = re.compile(r"^backup_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_UTC|\d{8}T\d{12}Z)\.tar\.zst$")
UNIT = "github-public-backups"
SYSTEMD_DIRECTORY = Path("/etc/systemd/system")

# The GitHub job is an orchestration layer. Archive creation and checksum
# publication are delegated to the generic Zip Backup Manager engine next to
# this script, both in the repository and in the installed runtime directory.
BACKEND_DIRECTORY = Path(__file__).resolve().parent
if str(BACKEND_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIRECTORY))
from zip_backups import ArchiveSpec, ZipBackupManager


def run(args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run([str(arg) for arg in args], **kwargs)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def shift_months(date, months):
    year, month = divmod(date.year * 12 + date.month - 1 + months, 12)
    month += 1
    return date.replace(year=year, month=month, day=min(date.day, calendar.monthrange(year, month)[1]))


def retention_key(created, now):
    """Calendar-aligned slots, with age controlling the sampling density."""
    if created >= now - timedelta(days=1):
        return ("recent", created.isoformat())
    if created >= now - timedelta(days=7):
        return ("daily", created.date(), created.hour // 12)
    if created >= shift_months(now, -1):
        year, week, _ = created.isocalendar()
        seconds = created.weekday() * 86400 + created.hour * 3600 + created.minute * 60 + created.second
        return ("weekly", year, week, int(seconds // (7 * 86400 / 4)))
    if created >= shift_months(now, -12):
        return ("monthly", created.year, created.month)
    if created >= shift_months(now, -60):
        return ("yearly", created.year)
    # Five-year periods anchored at years divisible by five; two 30-month slots.
    return ("five-year", created.year // 5, ((created.year % 5) * 12 + created.month - 1) // 30)


def retained_archives(archives, now):
    selected = {}
    for created, path in sorted(archives):
        selected[retention_key(created, now)] = path
    keep = set(selected.values())
    if archives:
        keep.add(max(archives)[1])
    return keep


def prune(destination, now):
    archives = []
    for path in destination.glob("backup_*.tar.zst"):
        match = ARCHIVE_PATTERN.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            try:
                time_format = ARCHIVE_TIME_FORMAT if match[1].endswith("_UTC") else "%Y%m%dT%H%M%S%fZ"
                created = datetime.strptime(match[1], time_format).replace(tzinfo=UTC)
                archives.append((created, path))
            except ValueError:
                continue
    keep = retained_archives(archives, now)
    ZipBackupManager().prune_paths(archives, keep)


def checked_token(value):
    token = value.strip() if isinstance(value, str) else ""
    if not re.fullmatch(r"[A-Za-z0-9_]{1,4096}", token):
        raise RuntimeError("Invalid Github backup token; refresh it with --install --refresh-token")
    return token


def read_token(path=None):
    """Read only a private, user-owned regular file; never consult Bitwarden."""
    path = TOKEN_FILE if path is None else Path(path)
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise RuntimeError("Github token cache is missing; run --install as the backup user") from None
    with os.fdopen(descriptor, "r", encoding="utf-8") as source:
        details = os.fstat(source.fileno())
        parent = path.parent.lstat()
        if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid()
                or details.st_mode & 0o077 or not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.getuid() or parent.st_mode & 0o077):
            raise RuntimeError("Github token cache must be user-owned with directory mode 0700 and file mode 0600")
        return checked_token(source.read(4097))


def write_token(path, token):
    """Publish a credential atomically, without a world-readable staging file."""
    token = checked_token(token)
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid():
        raise RuntimeError("Unsafe Github token cache directory")
    path.parent.chmod(0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".token-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(token + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def bitwarden_token():
    # Only setup imports this helper. The installed copy sits next to this file.
    if str(BACKEND_DIRECTORY.parent) not in sys.path:
        sys.path.append(str(BACKEND_DIRECTORY.parent))
    from bitwarden import BitwardenClient
    password_file = Path(os.environ.get("GITHUB_BACKUPS_BW_PASSWORD_FILE",
                         str(Path.home() / "Documents/Repos/LinuxScripts/.bw_master_password"))).expanduser()
    client = BitwardenClient(password_file=password_file)
    client.ensure_session()
    # Desktop/browser additions may not exist in the CLI's local vault yet.
    client.run(("bw", "sync"))
    item = client.item(BITWARDEN_ITEM)
    return checked_token((item.get("login") or {}).get("password", ""))


class GitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.username or target.password:
            raise RuntimeError("Refusing unsafe GitHub redirect")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected is not None and target.netloc != urllib.parse.urlsplit(request.full_url).netloc:
            redirected.remove_header("Authorization")
        return redirected


class GitHub:
    """Authenticated API access, with pagination and bounded network retries."""
    def __init__(self, token=None):
        self.token = token
        self.opener = urllib.request.build_opener(GitHubRedirectHandler())

    def request(self, url, *, download=None):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "api.github.com":
            raise RuntimeError("Refusing unexpected GitHub API URL")
        for attempt in range(5):
            try:
                headers = {"User-Agent": "LinuxScripts-github-backups",
                           "Accept": "application/octet-stream" if download is not None else "application/vnd.github+json"}
                if self.token:
                    headers["Authorization"] = f"Bearer {self.token}"
                request = urllib.request.Request(url, headers=headers)
                with self.opener.open(request, timeout=60) as response:
                    if download is not None:
                        with download.open("wb") as output:
                            shutil.copyfileobj(response, output, 1024 * 1024)
                        return None, response.headers
                    return json.load(response), response.headers
            except urllib.error.HTTPError as error:
                error.close()
                if error.code in (403, 429) and (error.headers.get("X-RateLimit-Remaining") == "0" or error.headers.get("Retry-After")):
                    delay = max(1, int(error.headers.get("Retry-After", "0")), int(error.headers.get("X-RateLimit-Reset", "0")) - int(time.time()) + 2)
                    print(f"GitHub rate limit: waiting {delay}s; existing backups are untouched.", flush=True)
                    while delay > 0:
                        pause = min(delay, 60)
                        time.sleep(pause)
                        delay -= pause
                    continue
                if error.code in (401, 403, 404):
                    raise RuntimeError(f"GitHub access failed (HTTP {error.code}); check token expiration, All repositories access, and Contents/Issues read permissions; refresh with --install --refresh-token") from None
                if error.code < 500 or attempt == 4:
                    raise
            except (OSError, TimeoutError):
                if attempt == 4:
                    raise
            time.sleep(2 ** attempt)
        raise RuntimeError(f"GitHub request could not complete: {url}")

    def pages(self, endpoint):
        url = "https://api.github.com" + endpoint + ("&" if "?" in endpoint else "?") + "per_page=100"
        items = []
        while url:
            page, headers = self.request(url)
            if not isinstance(page, list):
                raise RuntimeError(f"Expected a GitHub list: {url}")
            items.extend(page)
            links = re.findall(r'<([^>]+)>; rel="next"', headers.get("Link", ""))
            url = links[0] if links else None
            if url and urllib.parse.urlparse(url).netloc != "api.github.com":
                raise RuntimeError("Unexpected pagination host")
        return items


def git_environment():
    env = os.environ.copy()
    for name in list(env):
        if name.startswith("GIT_"):
            del env[name]
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, HOME="/nonexistent")
    return env


def git_prefix(token_file=None):
    prefix = ["git", "-c", "credential.helper=", "-c", "core.askPass=", "-c", "protocol.file.allow=never"]
    if token_file is not None:
        helper = "!" + shlex.join([sys.executable, str(Path(__file__).resolve()),
                                 "--credential-file", str(token_file), "--git-credential"])
        prefix.extend(("-c", "credential.helper=" + helper))
    return prefix


def git_credential(operation, path):
    """Git's private helper protocol. Store/erase never modify our cache."""
    if operation != "get":
        return
    fields = {}
    for line in sys.stdin:
        if not line.strip():
            break
        key, separator, value = line.rstrip("\n").partition("=")
        if separator:
            fields[key] = value
    if fields.get("protocol") == "https" and fields.get("host") == "github.com":
        token = read_token(path)
        sys.stdout.write(f"username=x-access-token\npassword={token}\n\n")


def update_mirror(url, mirror, token_file=None):
    prefix = git_prefix(token_file)
    if mirror.exists():
        run([*prefix, "--git-dir", mirror, "fetch", "--prune", url, "+refs/*:refs/*"], env=git_environment(), timeout=21600)
    else:
        with tempfile.TemporaryDirectory(prefix="clone-", dir=mirror.parent) as directory:
            candidate = Path(directory) / "repository.git"
            run([*prefix, "clone", "--mirror", url, candidate], env=git_environment(), timeout=21600)
            candidate.replace(mirror)
    # A remote default branch can change without changing any branch contents.
    result = run([*prefix, "ls-remote", "--symref", url, "HEAD"], env=git_environment(), capture_output=True, text=True, timeout=120)
    for line in result.stdout.splitlines():
        if line.startswith("ref: ") and line.endswith("\tHEAD"):
            run(["git", "--git-dir", mirror, "symbolic-ref", "HEAD", line[5:].split("\t")[0]], env=git_environment())
    run(["git", "--git-dir", mirror, "fsck", "--full"], env=git_environment(), stdout=subprocess.DEVNULL, timeout=21600)


def update_metadata(api, owner, repo, directory):
    """Stage a complete metadata snapshot before replacing the previous one."""
    endpoint = f"/repos/{owner}/{repo['name']}"
    with tempfile.TemporaryDirectory(prefix="metadata-", dir=directory) as temporary:
        staged = Path(temporary)
        # Authenticated responses may contain a temporary clone credential.
        atomic_json(staged / "repository.json", {key: value for key, value in repo.items() if key != "temp_clone_token"})
        issues = api.pages(endpoint + "/issues?state=all") if repo.get("has_issues", True) else []
        comments = api.pages(endpoint + "/issues/comments") if repo.get("has_issues", True) else []
        atomic_json(staged / "issues.json", issues)
        atomic_json(staged / "issue-comments.json", comments)
        releases = api.pages(endpoint + "/releases")
        assets_root = directory / "release-assets"
        assets_root.mkdir(exist_ok=True)
        manifest = []
        for release in releases:
            assets = api.pages(endpoint + f"/releases/{release['id']}/assets")
            release["assets"] = assets
            for asset in assets:
                if Path(asset["name"]).name != asset["name"] or asset["name"] in (".", ".."):
                    raise RuntimeError("Unsafe release asset filename")
                identity = hashlib.sha256(json.dumps([asset["id"], asset["updated_at"], asset["size"], asset.get("digest")]).encode()).hexdigest()
                relative = Path(identity) / asset["name"]
                target = assets_root / relative
                if not target.is_file():
                    target.parent.mkdir(exist_ok=True)
                    partial = target.with_name(target.name + ".partial")
                    try:
                        api.request(f"https://api.github.com{endpoint}/releases/assets/{int(asset['id'])}", download=partial)
                        if partial.stat().st_size != asset["size"]:
                            raise RuntimeError(f"Incomplete release asset: {asset['name']}")
                        digest = asset.get("digest")
                        if digest and digest.startswith("sha256:") and file_digest(partial) != digest[7:]:
                            raise RuntimeError(f"Release checksum mismatch: {asset['name']}")
                        partial.replace(target)
                    finally:
                        partial.unlink(missing_ok=True)
                manifest.append({"release_id": release["id"], "asset": asset, "path": str(relative)})
        atomic_json(staged / "releases.json", releases)
        atomic_json(staged / "assets.json", manifest)
        # Serialized under the job lock. A failed collection leaves old metadata intact.
        current = directory / "metadata"
        previous = directory / "metadata.previous"
        if previous.exists():
            shutil.rmtree(previous)
        if current.exists():
            current.rename(previous)
        staged.rename(current)
        if previous.exists():
            shutil.rmtree(previous)


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def publish_release_assets(directory, destination):
    """Store each release asset once beside the archives instead of inside every archive.

    Asset paths are content identities (asset id, update time, size, digest), so an
    existing published file never changes and is never copied again. Assets are
    never deleted here, keeping old archives' assets.json manifests restorable.
    """
    source_root = directory / "release-assets"
    target_root = destination / "release-assets"
    manifest = json.loads((directory / "metadata/assets.json").read_text())
    for entry in manifest:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts or len(relative.parts) != 2:
            raise RuntimeError(f"Unsafe release asset path: {relative}")
        size = int(entry["asset"]["size"])
        target = target_root / relative
        if target.is_file() and target.stat().st_size == size:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        try:
            shutil.copyfile(source_root / relative, partial)
            if partial.stat().st_size != size:
                raise RuntimeError(f"Incomplete published release asset: {relative}")
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)


def create_archive(directory, destination, now):
    name = "backup_" + now.astimezone(UTC).strftime(ARCHIVE_TIME_FORMAT) + ".tar.zst"
    manager = ZipBackupManager()
    return manager.create_tar_zst(
        ArchiveSpec(
            source_root=directory,
            # Release assets are published once by publish_release_assets().
            members=("repository.git", "metadata"),
            destination=destination,
            prefix="backup",
            timestamp_format=ARCHIVE_TIME_FORMAT,
            checksum_name=name,
        ),
        now=now,
    )


@contextlib.contextmanager
def job_lock(work):
    work.mkdir(parents=True, exist_ok=True)
    with (work / "job.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another GitHub backup or installation is running") from None
        yield


def discover_repositories(api):
    account, _ = api.request("https://api.github.com/user")
    if not isinstance(account, dict) or account.get("login", "").lower() != GITHUB_USER.lower():
        raise RuntimeError(f"Github token must authenticate as {GITHUB_USER}")
    repos = api.pages("/user/repos?visibility=all&affiliation=owner")
    owned = []
    for repo in repos:
        if repo["owner"]["login"].lower() != GITHUB_USER.lower():
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo["name"]) or repo["name"] in (".", ".."):
            raise RuntimeError("Unsafe repository name")
        int(repo["id"])
        owned.append(repo)
    return owned


def missing_repositories(repos):
    """Report lost coverage, including caches created by the public-only job."""
    discovered = {str(int(repo["id"])) for repo in repos}
    missing = []
    for directory in (WORK_DIRECTORY / GITHUB_USER).glob("*"):
        metadata = directory / "metadata/repository.json"
        if directory.name.isdigit() and directory.name not in discovered and metadata.is_file():
            retired = directory / "retired.json"
            if retired.is_file() and str(int(json.loads(retired.read_text())["repository_id"])) == directory.name:
                continue
            previous = json.loads(metadata.read_text())
            missing.append(f"{previous.get('name', directory.name)} (no longer accessible; existing backups preserved)")
    return missing


def retire_repository(name):
    """Acknowledge an intentional removal without moving/deleting any backups."""
    validate_settings()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in (".", ".."):
        raise RuntimeError("Invalid repository name")
    with job_lock(WORK_DIRECTORY):
        matches = []
        for directory in (WORK_DIRECTORY / GITHUB_USER).glob("*"):
            metadata = directory / "metadata/repository.json"
            if directory.name.isdigit() and metadata.is_file():
                repo = json.loads(metadata.read_text())
                if repo.get("name", "").lower() == name.lower():
                    matches.append((directory, repo))
        if len(matches) != 1:
            raise RuntimeError("Expected exactly one cached repository matching that name; no changes made")
        directory, repo = matches[0]
        atomic_json(directory / "retired.json", {"repository_id": int(directory.name),
                    "name": repo["name"], "retired_at": datetime.now(UTC).isoformat()})
    print(f"Retired {GITHUB_USER}/{repo['name']} from missing-repository monitoring; all mirrors and archives remain in place.")


def validate_access(api, repos, token_file):
    """Read-only preflight: no mirrors, archives, pruning, or service changes."""
    if not shutil.which("git"):
        raise RuntimeError("Install required command: git")
    missing = missing_repositories(repos)
    if missing:
        raise RuntimeError("Backup coverage missing: " + ", ".join(missing))
    for repo in repos:
        endpoint = f"https://api.github.com/repos/{GITHUB_USER}/{repo['name']}"
        api.request(endpoint + "/releases?per_page=1")
        if repo.get("has_issues", True):
            api.request(endpoint + "/issues?state=all&per_page=1")
            api.request(endpoint + "/issues/comments?per_page=1")
        run([*git_prefix(token_file), "ls-remote", f"https://github.com/{GITHUB_USER}/{repo['name']}.git", "HEAD"],
            env=git_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)


def prepare_token(refresh=False):
    """Validate a candidate before changing the cache or stopping a timer."""
    if not refresh and TOKEN_FILE.exists():
        token = read_token()
        print("Using locally cached Github token; Bitwarden is not required.", flush=True)
    else:
        print(f"Reading Bitwarden item {BITWARDEN_ITEM!r} for setup only.", flush=True)
        token = bitwarden_token()
    api = GitHub(token)
    repos = discover_repositories(api)
    with tempfile.TemporaryDirectory(prefix="github-auth-") as directory:
        candidate = Path(directory) / "token"
        write_token(candidate, token)
        validate_access(api, repos, candidate)
    print(f"Verified Git/API access to {len(repos)} owned repositories.", flush=True)
    return token


def check_access():
    validate_settings()
    api = GitHub(read_token())
    repos = discover_repositories(api)
    validate_access(api, repos, TOKEN_FILE)
    private = sum(bool(repo.get("private")) for repo in repos)
    print(f"Verified {len(repos)} repositories ({private} private) for {GITHUB_USER}; no backups or services changed.")


def backup():
    validate_settings()
    for executable in ("git", "tar", "zstd"):
        if not shutil.which(executable):
            raise RuntimeError(f"Install required command: {executable}")
    with job_lock(WORK_DIRECTORY):
        api = GitHub(read_token())
        # Complete discovery before acting; never delete repos missing from this list.
        repos = discover_repositories(api)
        failed = missing_repositories(repos)
        for missing in failed:
            print(f"FAILED {missing}", file=sys.stderr, flush=True)
        for repo in repos:
            directory = WORK_DIRECTORY / GITHUB_USER / str(int(repo["id"]))
            directory.mkdir(parents=True, exist_ok=True)
            try:
                # Reappearing repositories resume normal coverage monitoring.
                (directory / "retired.json").unlink(missing_ok=True)
                print(f"Backing up {GITHUB_USER}/{repo['name']}", flush=True)
                update_mirror(f"https://github.com/{GITHUB_USER}/{repo['name']}.git", directory / "repository.git", TOKEN_FILE)
                update_metadata(api, GITHUB_USER, repo, directory)
                now = datetime.now(UTC)
                atomic_json(directory / "metadata/backup.json", {"completed_at": now.isoformat(), "scope": "Git mirror, issues and issue comments, releases; uploaded release assets are stored once in the sibling release-assets directory at the paths in assets.json; no LFS payloads or submodule repositories"})
                destination = BACKUP_DESTINATION / GITHUB_USER / repo["name"]
                publish_release_assets(directory, destination)
                create_archive(directory, destination, now)
                prune(destination, now)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                failed.append(repo["name"])
                print(f"FAILED {repo['name']}: {error}", file=sys.stderr, flush=True)
        if failed:
            raise RuntimeError("Backup incomplete for: " + ", ".join(failed))


def validate_settings():
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", GITHUB_USER):
        raise RuntimeError("Invalid GitHub account name")
    for path in (WORK_DIRECTORY, BACKUP_DESTINATION):
        if not path.is_absolute():
            raise RuntimeError("Backup and working directories must be absolute paths")
    if BACKUP_DESTINATION == WORK_DIRECTORY or WORK_DIRECTORY in BACKUP_DESTINATION.parents or BACKUP_DESTINATION in WORK_DIRECTORY.parents:
        raise RuntimeError("Working mirrors and archive destinations must be separate directories")
    if not TOKEN_FILE.is_absolute():
        raise RuntimeError("Token cache path must be absolute")
    for root in (WORK_DIRECTORY, BACKUP_DESTINATION):
        if TOKEN_FILE.resolve() == root.resolve() or root.resolve() in TOKEN_FILE.resolve().parents:
            raise RuntimeError("Token cache must be outside working mirrors and archive destinations")


def unit_contents(user, script):
    escaped = str(script).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')
    service = f'''[Unit]
Description=Public and private GitHub repository backups
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User={user}
UMask=0077
ExecStart=/usr/bin/python3 "{escaped}" --run
TimeoutStartSec=infinity
'''
    timer = f'''[Unit]
Description=Back up public and private GitHub repositories every six hours

[Timer]
OnCalendar=*-*-* 00,06,12,18:00:00
Persistent=true
Unit={UNIT}.service

[Install]
WantedBy=timers.target
'''
    return service, timer


def atomic_bytes(path, contents, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".install-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(contents)
            os.fchmod(output.fileno(), mode)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install(refresh_token=False):
    validate_settings()
    if os.geteuid() == 0:
        raise RuntimeError("Run --install as the backup user, not root; sudo is used only for systemd setup")
    if TOKEN_FILE.is_symlink():
        raise RuntimeError("Refusing a symlink as the Github token cache")
    # All authentication and network checks happen while the old job is intact.
    token = prepare_token(refresh_token)
    user = pwd.getpwuid(os.getuid()).pw_name
    installed = Path.home() / ".local/lib/github-backups/GitHubBackups.py"
    bitwarden_source = BACKEND_DIRECTORY / "bitwarden.py"
    if not bitwarden_source.exists():
        bitwarden_source = BACKEND_DIRECTORY.parent / "bitwarden.py"
    runtime = {
        installed: Path(__file__).read_bytes(),
        installed.with_name("zip_backups.py"): (BACKEND_DIRECTORY / "zip_backups.py").read_bytes(),
        installed.with_name("bitwarden.py"): bitwarden_source.read_bytes(),
    }
    for path, contents in runtime.items():
        compile(contents, str(path), "exec")
    service, timer = unit_contents(user, installed)
    units = {SYSTEMD_DIRECTORY / (UNIT + ".service"): service.encode(),
             SYSTEMD_DIRECTORY / (UNIT + ".timer"): timer.encode()}
    # Snapshot before stopping anything; rollback also restores the old credential.
    snapshots = {}
    for path in (*runtime, *units, TOKEN_FILE):
        snapshots[path] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.exists() else None
    states = {}
    for suffix in ("timer", "service"):
        unit = UNIT + "." + suffix
        states[suffix] = {}
        for prop in ("LoadState", "ActiveState", "UnitFileState"):
            states[suffix][prop] = run(["systemctl", "show", unit, "--property=" + prop, "--value"],
                                       capture_output=True, text=True).stdout.strip()
    run(["sudo", "-v"])
    enable_attempted = False
    try:
        for suffix, state in states.items():
            if state["LoadState"] != "not-found":
                run(["sudo", "systemctl", "stop", UNIT + "." + suffix])
        with job_lock(WORK_DIRECTORY):
            if refresh_token or not TOKEN_FILE.exists():
                write_token(TOKEN_FILE, token)
            for path, contents in runtime.items():
                atomic_bytes(path, contents)
            with tempfile.TemporaryDirectory(prefix="github-units-") as directory:
                for path, contents in units.items():
                    staged = Path(directory) / path.name
                    staged.write_bytes(contents)
                    run(["sudo", "install", "-m", "0644", staged, path])
            run(["sudo", "systemctl", "daemon-reload"])
        enable_attempted = True
        run(["sudo", "systemctl", "enable", "--now", UNIT + ".timer"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        try:
            # Stop any partial deployment before restoring its executable files.
            for suffix in states:
                run(["sudo", "systemctl", "stop", UNIT + "." + suffix],
                    check=False, capture_output=True)
            if enable_attempted and states["timer"]["UnitFileState"] not in ("enabled", "enabled-runtime"):
                run(["sudo", "systemctl", "disable", UNIT + ".timer"])
            with tempfile.TemporaryDirectory(prefix="github-rollback-") as directory:
                for index, (path, snapshot) in enumerate(snapshots.items()):
                    if path in units:
                        if snapshot is None:
                            run(["sudo", "rm", "-f", "--", path])
                        else:
                            staged = Path(directory) / str(index)
                            staged.write_bytes(snapshot[0])
                            run(["sudo", "install", "-m", f"{snapshot[1]:04o}", staged, path])
                    elif snapshot is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_bytes(path, *snapshot)
            run(["sudo", "systemctl", "daemon-reload"])
            for suffix, state in states.items():
                if state["ActiveState"] in ("active", "activating"):
                    run(["sudo", "systemctl", "start", UNIT + "." + suffix])
            print("Installation failed; restored previous files, credential, and active jobs.", file=sys.stderr)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            print(f"Installation rollback could not finish; inspect systemctl status {UNIT}.timer before retrying.", file=sys.stderr)
        raise
    print(f"Installed six-hour timer for {user}; archive destination: {BACKUP_DESTINATION / GITHUB_USER}")
    print(f"Token cached at {TOKEN_FILE}; scheduled backups do not use Bitwarden.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true", help="install/update this user's systemd job (uses sudo)")
    action.add_argument("--run", action="store_true", help="perform one backup pass")
    action.add_argument("--check", action="store_true", help="verify cached credentials and Git/API access without changing backups or services")
    action.add_argument("--retire-repository", metavar="NAME", help="acknowledge an intentionally removed repository, preserving its mirrors and archives")
    action.add_argument("--git-credential", choices=("get", "store", "erase"), help=argparse.SUPPRESS)
    parser.add_argument("--credential-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--refresh-token", action="store_true", help="with --install, validate and replace the cached token from Bitwarden")
    args = parser.parse_args()
    if args.refresh_token and not args.install:
        parser.error("--refresh-token requires --install")
    if args.credential_file is not None and not args.git_credential:
        parser.error("--credential-file is only for the Git credential helper")
    try:
        if args.git_credential:
            git_credential(args.git_credential, args.credential_file or TOKEN_FILE)
        elif args.install:
            install(args.refresh_token)
        elif args.check:
            check_access()
        elif args.retire_repository:
            retire_repository(args.retire_repository)
        else:
            backup()
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
