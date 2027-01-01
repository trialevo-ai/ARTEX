"""Copy one public Git tree into a private review branch. No checkout or package installs."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

SOURCE = "trialevo-ai/ARTEX"
SOURCE_ID = 1517399847
SYNC_ID = 475993586
BRANCH = "import/artex-source"
PREFIX = "third_party/ARTEX"
START = "<!-- artex-snapshot:start -->"
END = "<!-- artex-snapshot:end -->"
SHA = r"[a-f0-9]{40}"
BOT = "github-actions[bot]"
APP_BOT = None


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


def run(args, *, cwd=None, token=None, data=b"", retry=False):
    # Do not inherit credentials, runner commands, or arbitrary Git settings.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_TERMINAL_PROMPT": "0",
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GIT_AUTHOR_NAME": BOT,
        "GIT_COMMITTER_NAME": BOT,
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    }
    if token:
        env["GH_TOKEN"] = token
    for delay in (2, 6, 0):
        try:
            result = subprocess.run(
                args, input=data, cwd=cwd, env=env, capture_output=True, timeout=120, check=False
            )
            if not result.returncode:
                return result.stdout
            code = re.search(rb"HTTP [0-9]{3}", result.stderr)
            reason = code.group().decode() if code else "command failed"
        except subprocess.TimeoutExpired:
            reason = "timeout"
        if not retry or not delay or re.match(r"HTTP 40[0134]", reason):
            # Never print Git output, request payloads, PR links or private paths.
            raise RuntimeError("Remote operation failed: " + reason)
        time.sleep(delay)


def api(path, method="GET", data=None):
    public = path.startswith("repos/" + SOURCE + "/")
    if public:
        check(method == "GET", "Unexpected source write")
        token = os.environ["SOURCE_TOKEN"]
    else:
        check(path.startswith("repos/" + DEST + "/") or path == "repos/" + DEST, "Unexpected destination")
        token = os.environ["TARGET_TOKEN"]
    argv = ["gh", "api", "--hostname", "github.com", "--method", method, path]
    if data is not None:
        argv.extend(["--input", "-"])
    return json.loads(
        run(argv, token=token, data=json.dumps(data).encode() if data else b"", retry=method == "GET")
    )


def current(repo, ref="main"):
    sha = api(f"repos/{repo}/git/ref/heads/{ref}")["object"]["sha"]
    check(re.fullmatch(SHA, sha), "Invalid Git reference")
    return sha


def verified_source():
    runs = api(f"repos/{SOURCE}/actions/workflows/{SYNC_ID}/runs?branch=main&per_page=1")["workflow_runs"]
    check(runs, "Missing fork sync")
    sync = runs[0]
    run_id = int(sync["id"])
    requested = os.environ.get("SYNC_RUN_ID")
    check(str(run_id) == requested, "A newer sync superseded this request")
    check(
        sync["workflow_id"] == SYNC_ID
        and sync["head_branch"] == "main"
        and sync["event"] in ("schedule", "workflow_dispatch")
        and sync["repository"]["id"] == sync["head_repository"]["id"] == SOURCE_ID,
        "Unexpected fork sync",
    )
    created = datetime.fromisoformat(sync["created_at"])
    now = datetime.now(UTC)
    check(timedelta(0) <= now - created <= timedelta(days=1, hours=1), "Stale sync")
    check(sync["status"] == "completed" and sync["conclusion"] == "success", "Fork sync did not succeed")
    sha = current(SOURCE)
    commit = api(f"repos/{SOURCE}/git/commits/{sha}")
    tree = commit["tree"]["sha"]
    check(commit["sha"] == sha and re.fullmatch(SHA, tree), "Invalid source revision")
    if sha != sync["head_sha"]:
        parents = [p["sha"] for p in commit["parents"]]
        check(
            len(parents) == 2
            and parents[0] == sync["head_sha"]
            and commit["message"].strip() == "Merge BaaRai/ARTEX main at " + parents[1]
            and commit["committer"]["name"] == BOT
            and created
            <= datetime.fromisoformat(commit["committer"]["date"])
            <= datetime.fromisoformat(sync["updated_at"]),
            "Fork moved outside the verified sync",
        )
    return sha, tree, run_id


def find_import():
    matches = []
    page = 1
    while True:
        pulls = api(f"repos/{DEST}/pulls?base=main&state=all&per_page=100&page={page}")
        for pr in pulls:
            if (pr["head"]["repo"] or {}).get("id") == DEST_ID and re.fullmatch(
                BRANCH + r"(?:-[0-9]+)?", pr["head"]["ref"]
            ):
                matches.append(pr)
        if len(pulls) < 100:
            break
        page += 1
    opened = [pr for pr in matches if pr["state"] == "open"]
    check(len(opened) <= 1, "Multiple open snapshot PRs")
    if opened:
        pr = opened[0]
        check(
            not pr.get("auto_merge") and pr["user"]["login"] in (INITIAL_OWNER, BOT, APP_BOT),
            "Review PR ownership and auto-merge",
        )
        return pr, pr["head"]["ref"], None
    check(matches, "Original import PR missing")
    last = max(matches, key=lambda x: x["number"])
    return None, BRANCH + "-" + str(last["number"]), last


def git(folder, *args, data=b"", private=False):
    cmd = ["git", "-c", "core.hooksPath=" + str(folder / "no-hooks")]
    if private:
        cmd += ["-c", "credential.helper=!gh auth git-credential"]
    return run(
        [*cmd, *args],
        cwd=folder,
        data=data,
        token=os.environ["TARGET_TOKEN"] if private else None,
        retry=args[0] in ("fetch", "ls-remote"),
    )


def oid(folder, rev):
    return git(folder, "rev-parse", "--verify", rev).decode().strip()


def entries(folder, tree):
    records = git(folder, "ls-tree", "-z", tree).split(b"\0")
    return {row.split(b"\t", 1)[1]: row for row in records if row}


def insert_tree(folder, rows, name, tree):
    rows[name] = b"040000 tree " + tree.encode() + b"\t" + name
    return git(folder, "mktree", "-z", data=b"\0".join(rows.values()) + b"\0").decode().strip()


def assemble(folder, base, source_tree):
    # Construct exactly two directory objects. All other entries, including
    # hidden files, paths and executable bits, keep their original Git IDs.
    root = entries(folder, base)
    sub = {}
    if b"third_party" in root:
        check(root[b"third_party"].startswith(b"040000 tree "), "third_party is not a directory")
        sub = entries(folder, base + ":third_party")
    if b"ARTEX" in sub:
        check(sub[b"ARTEX"].startswith(b"040000 tree "), "ARTEX is not a directory")
    nested = insert_tree(folder, sub, b"ARTEX", source_tree)
    result = insert_tree(folder, root, b"third_party", nested)
    check(oid(folder, result + ":" + PREFIX) == source_tree, "Snapshot tree differs")
    changed = git(
        folder, "diff-tree", "-r", "--no-renames", "--no-commit-id", "--name-only", "-z", base, result
    ).split(b"\0")
    check(all(path.startswith(b"third_party/ARTEX/") for path in changed if path), "Out-of-scope change")
    return result


def managed_head(folder, head):
    if head == INITIAL:
        return None, oid(folder, head + ":" + PREFIX)
    message = git(folder, "show", "--no-patch", "--format=%B", head).decode().strip()
    match = re.fullmatch(
        rf"Mirror ARTEX source ([0-9a-f]{{12}}) \[skip ci\]\n\nARTEX-Source: ({SHA})\nARTEX-Tree: ({SHA})\n[A-Za-z0-9]+-Base: ({SHA})",
        message,
    )
    check(match, "Unrecognized commit on import branch. Preserving human edits")
    short, source, tree, base = match.groups()
    check(
        short == source[:12] and oid(folder, head + "^{tree}") == assemble(folder, base, tree),
        "Import branch contains changes outside the managed snapshot",
    )
    return source, tree


def new_commit(folder, base, prior, source, source_tree, tree):
    parents = ["-p", prior or base]
    if prior and oid(folder, prior) != base:
        common = git(folder, "merge-base", prior, base).decode().strip()
        if common != base:
            parents.extend(["-p", base])
    msg = (
        f"Mirror ARTEX source {source[:12]} [skip ci]\n\nARTEX-Source: {source}\n"
        f"ARTEX-Tree: {source_tree}\n{BASE_LABEL}-Base: {base}\n"
    )
    return git(folder, "commit-tree", tree, *parents, data=msg.encode()).decode().strip()


def description(source, tree, head, run, count):
    return f"""{START}
## Nightly ARTEX source snapshot

This PR tracks the [fork](https://github.com/{SOURCE}/tree/{source}) after a [successful sync](https://github.com/{SOURCE}/actions/runs/{run}). It contains {count:,} tracked files under [third_party/ARTEX](https://github.com/{DEST}/tree/{head}/{PREFIX}). The snapshot retains the license, hidden files and file modes.

- Fork commit — `{source}`
- Matching source and destination Git tree — `{tree}`

The importer reads Git objects without checking out, installing, building or executing ARTEX. Workflow files stay nested and the import commit requests `[skip ci]`. The job updates this PR when the source tree changes. The job never approves or merges the PR. Existing destination files outside the snapshot remain unchanged.
{END}"""


def with_notes(old, block):
    text = (old or "").replace("\r\n", "\n")
    if START in text or END in text:
        check(
            text.count(START) == text.count(END) == 1 and text.index(START) < text.index(END),
            "Broken snapshot markers in PR description",
        )
        return text[: text.index(START)] + block + text[text.index(END) + len(END) :]
    if not text.strip():
        return block
    return block + "\n\n" + text


def snapshot(folder, publish):
    verified = verified_source()
    source, source_tree, run_id = verified
    print("Verified public fork sync", run_id, "at", source)
    target = api(f"repos/{DEST}")
    check(
        target["id"] == DEST_ID and target["private"] and target["default_branch"] == "main",
        "Unexpected destination",
    )
    pr, branch, closed = find_import()
    if (
        closed
        and not closed["merged_at"]
        and START in (closed["body"] or "")
        and source_tree in closed["body"]
    ):
        print("This snapshot was already closed. No writes.")
        return
    base = current(DEST)
    git(folder, "init", "--bare", "-q")
    fetch = ["fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--quiet"]
    src_url, dst_url = (f"https://github.com/{name}.git" for name in (SOURCE, DEST))
    # Keep the public fetch anonymous. It finishes before any private object arrives.
    git(folder, *fetch, "--depth=1", src_url, "refs/heads/main:refs/heads/source")
    check(
        oid(folder, "refs/heads/source") == source and oid(folder, source + "^{tree}") == source_tree,
        "Source changed during import",
    )
    ref = "refs/heads/" + branch
    found = git(folder, "ls-remote", "--heads", dst_url, ref, private=True).split()
    prior = found[0].decode() if found else None
    check(not pr or prior == pr["head"]["sha"], "Import branch changed during retrieval")
    refs = ["refs/heads/main:refs/heads/base"]
    if prior:
        refs.append(ref + ":refs/heads/previous")
    git(folder, *fetch, dst_url, *refs, private=True)
    check(oid(folder, "refs/heads/base") == base, "Destination moved during fetch")
    tree = assemble(folder, base, source_tree)
    if tree == oid(folder, base + "^{tree}"):
        print("Main already has this source tree. No writes.")
        return
    previous = None
    if prior:
        check(oid(folder, "refs/heads/previous") == prior, "Branch changed during fetch")
        _, previous = managed_head(folder, prior)
    unchanged = previous == source_tree
    head = prior if unchanged else new_commit(folder, base, prior, source, source_tree, tree)
    check(oid(folder, head + ":" + PREFIX) == source_tree, "Snapshot differs from the public source")
    count = git(folder, "ls-tree", "-rz", source_tree).count(b"\0")
    print("Verified", count, "entries at public source tree", source_tree)
    if unchanged and pr and START in (pr["body"] or "") and source_tree in pr["body"] and head in pr["body"]:
        print("Snapshot is current. No writes.")
        return
    if not publish:
        print("Preview only. No writes.")
        return
    check(verified_source() == verified and current(DEST) == base, "Inputs moved before publication")
    latest, latest_branch, _ = find_import()
    check(latest_branch == branch and bool(pr) == bool(latest), "PR state changed")
    block = description(source, source_tree, head, run_id, count)
    if latest:
        check(
            latest["number"] == pr["number"] and latest["head"]["sha"] == prior,
            "Another writer changed this PR",
        )
        body = with_notes(latest["body"], block)
    if not unchanged:
        git(folder, "push", "--no-follow-tags", dst_url, head + ":" + ref, private=True)
    check(current(DEST, branch) == head, "Published branch tip differs")
    if latest:
        number = int(latest["number"])
        if body != latest["body"]:
            api(f"repos/{DEST}/pulls/{number}", "PATCH", {"body": body})
    else:
        created = api(
            f"repos/{DEST}/pulls",
            "POST",
            {"base": "main", "head": branch, "body": block, "title": "Refresh ARTEX source snapshot"},
        )
        number = int(created["number"])
    result = api(f"repos/{DEST}/pulls/{number}")
    check(
        result["state"] == "open" and result["head"]["sha"] == head and result["base"]["ref"] == "main",
        "Unexpected PR state",
    )
    print("Source-only PR verified.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def exchange(stage, url, bearer, *, method="GET", payload=None):
    # Never pass either token as a command argument or log a response body.
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": "Bearer " + bearer,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "source-snapshot-workflow",
        },
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return json.load(response) if response.status != 204 else None
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{stage} failed (HTTP {error.code})") from None
    except (OSError, ValueError):
        raise RuntimeError(stage + " failed") from None


@contextmanager
def installation_token():
    global APP_BOT
    endpoint = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    url = urllib.parse.urlsplit(endpoint)
    check(url.scheme == "https" and url.hostname, "Invalid Actions issuer endpoint")
    audience = urllib.parse.urlencode({"audience": "https://github.com/login/oauth"})
    assertion = exchange(
        "Actions identity", endpoint + ("&" if url.query else "?") + audience,
        os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
    )["value"]
    print("::add-mask::" + assertion, flush=True)
    client = os.environ["APP_CLIENT_ID"].strip()
    check(re.fullmatch(r"[A-Za-z0-9_.-]{8,100}", client), "Missing app client ID")
    query = "?" + urllib.parse.urlencode({"client_id": client})
    base = "https://api.github.com"
    installation = exchange(
        "App federation", base + "/orgs/trialevo-ai/installation" + query, assertion
    )
    check(
        installation["account"]["login"] == "trialevo-ai"
        and installation["repository_selection"] == "selected"
        and not installation.get("suspended_at"),
        "Expected a selected-repository installation",
    )
    APP_BOT = installation["app_slug"] + "[bot]"
    permissions = {"contents": "write", "pull_requests": "write"}
    allowed = {**permissions, "metadata": "read"}
    check(installation["permissions"] in (permissions, allowed), "Unexpected app permissions")
    reply = exchange(
        "Installation token",
        base + f"/app/installations/{int(installation['id'])}/access_tokens" + query,
        assertion, method="POST",
        payload={"repository_ids": [DEST_ID], "permissions": permissions},
    )
    token = reply["token"]
    print("::add-mask::" + token, flush=True)
    try:
        check(reply["permissions"] in (permissions, allowed), "Unexpected token permissions")
        access = exchange("Scope check", base + "/installation/repositories", token)
        check(
            access["total_count"] == 1
            and access["repositories"][0]["id"] == DEST_ID
            and access["repositories"][0]["private"],
            "Expected access to one private destination",
        )
        print("Verified a fresh single-repository installation token.")
        os.environ["TARGET_TOKEN"] = token
        yield
    finally:
        os.environ.pop("TARGET_TOKEN", None)
        exchange("Token revocation", base + "/installation/token", token, method="DELETE")
        print("Revoked the installation token.")


def main():
    global DEST, DEST_ID, INITIAL, INITIAL_OWNER, BASE_LABEL
    settings = json.loads(os.environ.get("TARGET_SETTINGS") or "{}")
    DEST = settings.get("repository", "")
    DEST_ID = settings.get("id")
    INITIAL = settings.get("initial", "")
    INITIAL_OWNER = settings.get("owner", "")
    BASE_LABEL = settings.get("label", "Destination")
    check(
        re.fullmatch(r"trialevo-ai/[A-Za-z0-9_.-]+", DEST)
        and DEST != SOURCE
        and isinstance(DEST_ID, int)
        and re.fullmatch(r"[A-Za-z0-9]+", BASE_LABEL)
        and re.fullmatch(SHA, INITIAL),
        "Invalid destination settings",
    )
    with tempfile.TemporaryDirectory() as tmp, installation_token():
        snapshot(Path(tmp), os.environ.get("PUBLISH") == "true")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
    except Exception:  # noqa: BLE001 - keep private response details out of public logs.
        sys.exit("Snapshot verification failed. Check credentials, repository state and sync metadata.")
