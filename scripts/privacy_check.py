"""Metadata and content guard. Findings never include matched secret values."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import gzip
import io
import re
import zlib
import subprocess
import sys

from privacy_config import read_denylist

EMAIL = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
TRAILER = re.compile(r"^(?:Co-authored-by|Signed-off-by|Reviewed-by|Acked-by|Tested-by|Reported-by|Suggested-by|Helped-by):\s*(.*)$", re.I | re.M)
PATH = re.compile(r"(?:[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/]([^\\/\s<>\"']+)|/(?:Users|home)/([^/\s<>\"']+))")
SAMPLE_DOMAINS = {"example.com", "example.org", "example.net", "example.test", "example.invalid", "localhost.invalid"}
GITHUB_SYSTEM_EMAIL = "noreply" + "@" + "github.com"
# One-time exceptions for exact GitHub-generated squash commits from PRs #47, #69 and #71.
# Each SHA, one-parent shape, owner author identity, GitHub committer identity,
# and exact subject are pinned; normal content/tree scanning still applies.
LEGACY_GITHUB_SQUASH_SHA = "4c06195b0078034d33e41f76a2d5ee4f03a222cc"
LEGACY_GITHUB_SQUASH_SUBJECT = "fix(RogueSurvivor): 按确认方案调整四地图三曲歌单 (#47)"
PR69_GITHUB_SQUASH_SHA = "efca06ddda2761b6fca98fdab4660ba177593085"
PR69_GITHUB_SQUASH_SUBJECT = "青雀麻将 v1.3.1：大厅重设计、比赛轮转与再战/退出 (#69)"
PR71_GITHUB_SQUASH_SHA = "d4b9b237a12a3e3e88e84fd1b324fafb3f6d5bdc"
PR71_GITHUB_SQUASH_SUBJECT = "Add resource preloading to RogueSurvivor (#71)"
# One immutable pre-existing regression-test blob contains a deliberately synthetic
# non-system address. Keep that historical fixture readable without exempting
# other addresses, paths, future edits, or explicit private-denylist matches.
LEGACY_SYNTHETIC_EMAIL_FIXTURES = {
    "71de45b4c7a8aa914b359f97e98fed56d8b3b534": (
        "tests/test_privacy_check.py", {"person" + "@" + "github.com"},
    ),
}
ARCHIVE_SUFFIXES = (".bundle", ".pack", ".zip", ".tar", ".tgz", ".7z", ".rar", ".xz", ".bz2", ".zst", ".lz4")
ARCHIVE_MAGIC = (b"# v2 git bundle", b"# v3 git bundle", b"PACK\x00\x00\x00", b"PK\x03\x04",
                 b"PK\x05\x06", b"PK\x07\x08", b"7z\xbc\xaf\x27\x1c",
                 b"Rar!\x1a\x07", b"\xfd7zXZ\x00", b"BZh", b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18")
GZIP_MAGIC = b"\x1f\x8b"

SAMPLE_USERS = {"alice", "bob", "user", "username", "example", "exampleuser", "public", "default", "runner", "agent"}
PATTERNS = {
    "github-credential": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,})\b"),
    "service-credential": re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b"),
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "account-link": re.compile(r"https?://(?:chatgpt\.com|chat\.openai\.com)/(?:c|share)/[A-Za-z0-9-]{12,}"),
}
ASSIGNMENT = re.compile(r"\b(?:password|passwd|api[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*['\"]([^'\"\r\n]{8,})['\"]", re.I)


def git(*args):
    result = subprocess.run(["git", "--no-replace-objects", *args], capture_output=True)
    if result.returncode:
        raise ValueError("Git operation failed")
    return result.stdout


def config(key):
    result = subprocess.run(["git", "config", "--local", "--get", key], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def findings(text, email, terms=(), synthetic_emails=()):
    hits = []
    for match in EMAIL.finditer(text):
        domain = match[0].lower().rsplit("@", 1)[-1]
        if match[0] != email and domain not in SAMPLE_DOMAINS and match[0] != GITHUB_SYSTEM_EMAIL and match[0] not in synthetic_emails:
            hits.append(("nonanonymous-email", text.count("\n", 0, match.start()) + 1))
    for term in terms:
        if not term:
            continue
        for match in re.finditer(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text, re.I):
            hits.append(("known-private-identity", text.count("\n", 0, match.start()) + 1))
    for match in PATH.finditer(text):
        if (match[1] or match[2]).lower() not in SAMPLE_USERS:
            hits.append(("personal-absolute-path", text.count("\n", 0, match.start()) + 1))
    for category, pattern in PATTERNS.items():
        hits.extend((category, text.count("\n", 0, m.start()) + 1) for m in pattern.finditer(text))
    for match in ASSIGNMENT.finditer(text):
        value = match[1].lower()
        if not any(marker in value for marker in ("example", "placeholder", "dummy", "your_", "your-", "${", "not-a-secret", "changeme", "<", "test-only")):
            hits.append(("possible-hardcoded-secret", text.count("\n", 0, match.start()) + 1))
    return sorted(set(hits))


def identity_ok(identity, email):
    return identity.startswith(f"ngwglai <{email}> ")


def is_legacy_github_squash(sha, author, author_email, committer, committer_email, parents, message, expected_email):
    """Recognize only the individually pinned GitHub squash commits."""
    subjects = {
        LEGACY_GITHUB_SQUASH_SHA: LEGACY_GITHUB_SQUASH_SUBJECT,
        PR69_GITHUB_SQUASH_SHA: PR69_GITHUB_SQUASH_SUBJECT,
        PR71_GITHUB_SQUASH_SHA: PR71_GITHUB_SQUASH_SUBJECT,
    }
    subject = subjects.get(sha)
    return (
        subject is not None
        and len(parents.split()) == 1
        and author == "ngwglai"
        and author_email == expected_email
        and committer == "GitHub"
        and committer_email == GITHUB_SYSTEM_EMAIL
        and message.startswith(subject + "\n")
    )


class Check:
    def __init__(self, email, terms=(), max_bytes=5 * 1024 * 1024):
        self.email, self.terms, self.max_bytes = email, terms, max_bytes
        self.issues, self.seen_blobs, self.seen_commits = [], set(), set()
        self.seen_blob_contexts = set()

    def location(self, value):
        if findings(value, self.email, self.terms):
            return "redacted-path-" + hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()[:12]
        return re.sub(r"[\x00-\x1f\x7f]", "?", value)

    def add(self, kind, location, line=None):
        self.issues.append({"kind": kind, "location": self.location(location), "line": line})

    def text(self, value, location, message=False, synthetic_emails=()):
        for kind, line in findings(value, self.email, self.terms, synthetic_emails):
            self.add(kind, location, line)
        if message:
            for trailer in TRAILER.finditer(value):
                if trailer[1].strip() != f"ngwglai <{self.email}>":
                    self.add("noncanonical-identity-trailer", location, value.count("\n", 0, trailer.start()) + 1)

    def blob(self, oid, path):
        self.text(path, "tracked-path:" + path)
        if path.lower().endswith(ARCHIVE_SUFFIXES) or re.search(
            r"(?:^|/)(?:privacy-private|privacy-backups|\.privacy-migration-backups)(?:/|$)", path
        ):
            self.add("private-history-backup", path)
            return
        fixture = LEGACY_SYNTHETIC_EMAIL_FIXTURES.get(oid)
        synthetic = fixture[1] if fixture and fixture[0] == path else ()
        context = (oid, bool(synthetic), path.lower().endswith(".gz"))
        if context in self.seen_blob_contexts:
            return
        self.seen_blob_contexts.add(context)
        self.seen_blobs.add(oid)
        size = int(git("cat-file", "-s", oid))
        if size > self.max_bytes:
            self.add("unscanned-large-blob", path)
            return
        raw = git("cat-file", "blob", oid)
        if raw.startswith(ARCHIVE_MAGIC) or raw[257:262] == b"ustar":
            self.add("private-history-backup", path)
            return
        if raw.startswith(GZIP_MAGIC) or path.lower().endswith(".gz"):
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as archive:
                    expanded = archive.read(self.max_bytes + 1)
                decoded = expanded.decode("utf-8")
                if not raw.startswith(GZIP_MAGIC) or len(expanded) > self.max_bytes or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", decoded):
                    raise ValueError("gzip payload is not bounded plain text")
            except (OSError, EOFError, ValueError, zlib.error):
                self.add("unscanned-archive", path)
                return
            if expanded.startswith(ARCHIVE_MAGIC) or expanded[257:262] == b"ustar":
                self.add("private-history-backup", path)
                return
            self.text(decoded, path)

        self.text(raw.decode("utf-8", "replace"), path, synthetic_emails=synthetic)

    def prospective(self):
        for key in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            if not identity_ok(git("var", key).decode(), self.email):
                self.add("noncanonical-" + key.lower(), "prospective-commit")

    def staged(self):
        for path in git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z").split(b"\0"):
            if not path:
                continue
            name = path.decode("utf-8", "surrogateescape")
            oid = git("rev-parse", ":" + name).decode().strip()
            mode = git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", name).split(b" ", 1)[0]
            if mode == b"160000":
                self.text(name, "tracked-path:" + name)
            else:
                self.blob(oid, name)

    def commits(self, revisions):
        if git("rev-parse", "--is-shallow-repository").strip() == b"true":
            raise ValueError("commit scans require complete ancestry")
        grafts = Path(git("rev-parse", "--git-path", "info/grafts").decode().strip())
        if grafts.exists() and grafts.stat().st_size:
            raise ValueError("grafted history cannot establish complete ancestry")
        if any(value.startswith("-") for value in revisions):
            raise ValueError("revision cannot be an option")
        for sha in git("rev-list", *revisions, "--").decode().splitlines():
            if sha in self.seen_commits:
                continue
            self.seen_commits.add(sha)
            fields = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%P%x00%B", sha).decode("utf-8", "replace").split("\0", 5)
            author, ae, committer, ce, parents, message = fields
            where = "commit:" + sha[:12]
            if author != "ngwglai" or ae != self.email:
                self.add("noncanonical-author", where)
            platform_merge = (
                len(parents.split()) >= 2
                and author == "ngwglai"
                and ae == self.email
                and committer == "GitHub"
                and ce == GITHUB_SYSTEM_EMAIL
                and re.match(r"^Merge pull request #[0-9]+ from ngwglai/", message)
            )
            legacy_platform_squash = is_legacy_github_squash(
                sha, author, ae, committer, ce, parents, message, self.email,
            )
            if (committer != "ngwglai" or ce != self.email) and not (platform_merge or legacy_platform_squash):
                self.add("noncanonical-committer", where)
            self.text(author + " <" + ae + ">\n" + committer + " <" + ce + ">", where)
            self.text(message, where, message=True)
            self.tree(sha)

    def tree(self, oid):
        for entry in git("ls-tree", "-r", "-z", oid).split(b"\0"):
            if not entry:
                continue
            info, path = entry.split(b"\t", 1)
            _, kind, child = info.split()
            name = path.decode("utf-8", "surrogateescape")
            if kind == b"blob":
                self.blob(child.decode(), name)
            else:
                self.text(name, "tracked-path:" + name)

    def object(self, oid, location):
        """Peel every annotated tag, including tags to trees/blobs and nested tags."""
        while True:
            kind = git("cat-file", "-t", oid).strip()
            if kind != b"tag":
                break
            content = git("cat-file", "tag", oid).decode("utf-8", "replace")
            headers, _, message = content.partition("\n\n")
            tagger = next((line[7:] for line in headers.splitlines() if line.startswith("tagger ")), "")
            if not identity_ok(tagger, self.email):
                self.add("noncanonical-tagger", location)
            self.text(headers, location)
            self.text(message, location, message=True)
            oid = next(line[7:] for line in headers.splitlines() if line.startswith("object "))
        if kind == b"tree":
            self.tree(oid)
        elif kind == b"blob":
            self.blob(oid, location)
        elif kind != b"commit":
            raise ValueError("unsupported Git object")
        return oid, kind

    def history(self):
        if git("rev-parse", "--is-shallow-repository").strip() == b"true":
            raise ValueError("full history requires an unshallow repository")
        refs = git("for-each-ref", "--format=%(refname)").decode().splitlines()
        # Detached HEAD is not a ref; Actions explicitly checks out PR head SHAs.
        if subprocess.run(["git", "rev-parse", "--verify", "HEAD"], capture_output=True).returncode == 0:
            refs.append("HEAD")
        commits = []
        for ref in refs:
            self.text(ref, "ref:" + ref)
            oid, kind = self.object(ref, "ref:" + ref)
            if kind == b"commit":
                commits.append(oid)
        if commits:
            self.commits(commits)

    def pre_push(self, rows):
        for row in rows:
            fields = row.split()
            if len(fields) != 4 or not all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", fields[i]) for i in (1, 3)):
                raise ValueError("invalid pre-push input")
            local_ref, local_sha, remote_ref, remote_sha = fields
            if len(local_sha) != len(remote_sha):
                raise ValueError("inconsistent object format")
            if set(local_sha) == {"0"}:
                continue
            self.text(local_ref, "push-local-ref")
            self.text(remote_ref, "push-remote-ref")
            oid, kind = self.object(local_sha, "push-object:" + local_sha[:12])
            if kind != b"commit":
                continue
            known = subprocess.run(["git", "--no-replace-objects", "cat-file", "-e", remote_sha + "^{commit}"], capture_output=True).returncode == 0
            if known:
                self.commits([remote_sha + ".." + oid])
            else:
                # Only a locally available old ID supplied by Git establishes a baseline.
                self.commits([oid])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="check staged blobs and effective future commit identities")
    parser.add_argument("--all-history", action="store_true", help="check commits/blobs reachable from every local ref and annotated tags")
    parser.add_argument("--commits", action="append", default=[], metavar="REVISION_RANGE")
    parser.add_argument("--message-file", type=Path)
    parser.add_argument("--pre-push", action="store_true", help="consume Git pre-push stdin and check outgoing ancestry")
    parser.add_argument("--remote-name", help=argparse.SUPPRESS)
    parser.add_argument("--denylist", type=Path, help="private JSON file with a terms list; never commit this file")
    parser.add_argument("--max-bytes", type=int, default=5 * 1024 * 1024, help="larger blobs fail as unscanned")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        email = config("privacy.email")
        if not email or not re.fullmatch(r"[^\s<>@]+@users\.noreply\.github\.com", email) or config("privacy.name") != "ngwglai":
            raise ValueError("confirmed local identity missing")
        if args.max_bytes < 1:
            raise ValueError("invalid read limit")
        denylist = args.denylist or (Path(config("privacy.denylist")) if config("privacy.denylist") else None)
        terms = []
        if denylist:
            bare = git("rev-parse", "--is-bare-repository").strip() == b"true"
            root = Path(git("rev-parse", "--absolute-git-dir" if bare else "--show-toplevel").decode().strip()).resolve()
            common = git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
            _, _, data = read_denylist(denylist, [root, common])
            terms = data["terms"]
        check = Check(email, terms, args.max_bytes)
        if not any((args.staged, args.all_history, args.commits, args.message_file, args.pre_push)):
            args.staged = True
        if args.staged or args.message_file:
            check.prospective()
        if args.staged:
            check.staged()
        if args.message_file:
            if args.message_file.stat().st_size > args.max_bytes:
                raise ValueError("message exceeds read limit")
            check.text(args.message_file.read_text(encoding="utf-8", errors="replace"), "commit-message", message=True)
        if args.all_history:
            check.history()
        if args.commits:
            check.commits(args.commits)
        if args.pre_push:
            check.pre_push(sys.stdin)
        summary = {"ok": not check.issues, "private_denylist_loaded": denylist is not None, "commits_checked": len(check.seen_commits), "blobs_checked": len(check.seen_blobs),
                   "counts": dict(Counter(issue["kind"] for issue in check.issues)), "findings": check.issues}
        if args.json:
            print(json.dumps(summary, ensure_ascii=True))
        else:
            print("Private denylist: loaded." if denylist else "Private denylist: absent; public rules only (private names not covered).")
            print(f"Privacy check: {'PASS' if summary['ok'] else 'FAIL'}; {len(check.seen_commits)} commits, {len(check.seen_blobs)} unique blobs, {len(check.issues)} findings.")
            for issue in check.issues[:100]:
                print(f"{issue['kind']}: {issue['location']}" + (f":{issue['line']}" if issue['line'] else ""))
            if len(check.issues) > 100:
                print("Additional findings omitted; use --json for redacted structured locations.")
        return 0 if summary["ok"] else 1
    except (OSError, ValueError, TypeError, KeyError, UnicodeError, StopIteration):
        print("Privacy check could not complete. Check local identity initialization, Git refs, private denylist and read limits. No input values logged.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
