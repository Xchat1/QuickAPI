"""Inspect Git's proposed snapshot and identity without displaying matched values."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from privacy_content import scan

ROOT = Path(__file__).resolve().parent.parent
IDENTITY = "QuickAPI <quickapi@example.invalid>"
LICENSE_DIGEST = "ac98a9043f9911a08ebb8ffdd1a994166c2344e860c6b6916b6fd44f63f3d663"
# Review the rendered demo and its metadata before updating either fingerprint.
SCREENSHOTS = {
    "docs/images/models.png": "ec4b54d191b2acb3c26c19538d7dfa04392c283f65b08d87d9debc17499920c2",
    "docs/images/responses.png": "fbc4d1c860293b327ac39915a53d63afbc278388511f0371a396e17d28345945",
}
PUBLIC_FILES = {
    ".gitignore",
    ".githooks/pre-commit",
    ".githooks/commit-msg",
    ".githooks/pre-push",
    ".githooks/pre-merge-commit",
    ".githooks/applypatch-msg",
    ".githooks/pre-applypatch",
    "LICENSE",
    "MANIFEST.in",
    "README.md",
    "pyproject.toml",
    "config.example.yaml",
}
PUBLIC_SOURCE = re.compile(
    r"(?:quickapi/[a-z_][a-z0-9_]*\.py|quickapi/static/[a-z0-9_-]+\.(?:html|css|js)"
    r"|scripts/[a-z_][a-z0-9_]*\.py|tests/test_[a-z0-9_]+\.py)"
)
SECRET_FIELDS = {
    "api_key",
    "id_token",
    "outpost_token",
    "access_token",
    "refresh_token",
    "password",
    "client_secret",
    "actor_arn",
    "outpost_id",
    "ws_host",
}


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout


def read_yaml(data: bytes):
    try:
        import yaml
    except ImportError:
        raise ValueError("需要在项目虚拟环境安装项目依赖 PyYAML") from None
    try:
        value = yaml.safe_load(data)
    except yaml.YAMLError:
        raise ValueError("配置 YAML 无法解析") from None
    if not isinstance(value, dict):
        raise TypeError("配置应为 YAML 映射")
    return value


def fields(data):
    if isinstance(data, dict):
        for key, value in data.items():
            yield key, value
            yield from fields(value)
    elif isinstance(data, list):
        for value in data:
            yield from fields(value)


def private_terms() -> set[str]:
    file = Path(
        os.fsdecode(git("rev-parse", "--git-path", "quickapi-private-terms")).strip()
    )
    if not file.is_absolute():
        file = ROOT / file
    terms = set()
    if file.is_file():
        terms.update(
            word.strip() for word in file.read_text().splitlines() if word.strip()
        )
    path = Path(os.environ.get("QUICKAPI_CONFIG") or ROOT / "config.yaml").expanduser()
    if path.is_file():
        settings = read_yaml(path.read_bytes())
        for key, value in fields(settings):
            if not isinstance(value, str) or not value:
                continue
            if key in SECRET_FIELDS and len(value) >= 6:
                terms.add(value)
            if key == "session_file":
                session = Path(value).expanduser()
                if not session.is_absolute():
                    session = ROOT / session
                if session.is_file() and session.stat().st_size <= 1024 * 1024:
                    for field, item in fields(json.loads(session.read_bytes())):
                        if (
                            field in SECRET_FIELDS
                            and isinstance(item, str)
                            and len(item) >= 6
                        ):
                            terms.add(item)
    for key, value in os.environ.items():
        if len(value) >= 12 and key.endswith(
            ("_API_KEY", "_ACCESS_TOKEN", "_SECRET_ACCESS_KEY", "_CLIENT_SECRET")
        ):
            terms.add(value)
    return {term.casefold() for term in terms}


def has_private_term(value: str, terms: set[str]) -> bool:
    folded = value.casefold()
    return any(term in folded for term in terms)


def inspect_text(value: str, terms: set[str]) -> set[str]:
    problems = scan(value)
    if has_private_term(value, terms):
        problems.add("本地私密标识或已知凭据")
    return problems


def inspect_files(
    records: bytes, terms: set[str], seen: set[bytes], *, index=False
) -> list[str]:
    errors = []
    for row in records.split(b"\0"):
        if not row or row in seen:
            continue
        seen.add(row)
        head, raw_path = row.split(b"\t", 1)
        if index:
            mode, oid, stage = head.decode("ascii").split()
            regular = stage == "0"
        else:
            mode, kind, oid = head.decode("ascii").split()
            regular = kind == "blob"
        path = os.fsdecode(raw_path)
        if inspect_text(path, terms) or not (
            path in PUBLIC_FILES or path in SCREENSHOTS or PUBLIC_SOURCE.fullmatch(path)
        ):
            errors.append("含有未批准公开的文件名或路径")
            continue
        if mode not in {"100644", "100755"} or not regular:
            errors.append(f"{path}：仅允许已解决冲突的普通文件")
            continue
        if int(git("cat-file", "-s", oid)) > 4 * 1024 * 1024:
            errors.append(f"{path}：文件过大，需要单独审查")
            continue
        blob = git("cat-file", "blob", oid)
        digest = hashlib.sha256(blob).hexdigest()
        if path in SCREENSHOTS:
            if digest != SCREENSHOTS[path]:
                errors.append(f"{path}：截图内容与审查记录不一致")
            continue
        if path == "LICENSE" and digest == LICENSE_DIGEST:
            continue
        if b"\0" in blob:
            errors.append(f"{path}：禁止未经审查的二进制文件")
            continue
        try:
            value = blob.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"{path}：文件不是 UTF-8 文本")
            continue
        problems = inspect_text(value, terms)
        if path == "config.example.yaml":
            local_fields = SECRET_FIELDS | {
                "agent_path",
                "session_file",
                "proxy",
                "outpost_url",
                "accounts",
                "root",
                "cwd",
            }
            if any(
                key in local_fields and setting
                for key, setting in fields(read_yaml(blob))
            ):
                problems.add("配置样例含非空的本机或认证字段")
        errors.extend(f"{path}：{problem}" for problem in sorted(problems))
    return errors


def inspect_object(kind: str, oid: str, terms: set[str]) -> set[str]:
    raw = git("cat-file", kind, oid).decode("utf-8")
    headers, separator, message = raw.partition("\n\n")
    required = {"author", "committer"} if kind == "commit" else {"tagger"}
    found = set()
    problems = inspect_text(message, terms)
    allowed = required | (
        {"tree", "parent", "encoding"}
        if kind == "commit"
        else {"object", "type", "tag"}
    )
    for line in headers.splitlines():
        field, _, value = line.partition(" ")
        if field not in allowed:
            problems.add("对象含签名或未审查的元数据")
        if field in required:
            found.add(field)
            if value.rsplit(" ", 2)[0] != IDENTITY:
                problems.add("历史提交或标签含非项目署名")
        if field not in required:
            problems.update(inspect_text(value, terms))
    if not separator or found != required:
        problems.add("对象缺少可验证的署名")
    if kind == "tag" and re.search(r"-----BEGIN .*SIGNATURE-----", message):
        problems.add("标签含签名元数据")
    return problems


def inspect_push(terms: set[str]) -> set[str]:
    problems = set()
    commits = set()
    seen_files = set()
    for line in sys.stdin:
        _, oid, ref, _ = line.split()
        if not oid.strip("0"):
            continue
        if not ref.startswith(("refs/heads/", "refs/tags/")) or inspect_text(
            ref, terms
        ):
            problems.add("目标引用名称未经审查或含私密标识")
            continue
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            problems.add("请在具有完整历史的仓库中验证推送")
            continue
        kind = git("cat-file", "-t", oid).strip()
        if kind == b"tag":
            problems.update(inspect_object("tag", oid, terms))
            # Each annotated tag can carry its own message and identity.
            if (
                b"\ntype commit\n"
                not in git("cat-file", "tag", oid).partition(b"\n\n")[0] + b"\n"
            ):
                problems.add("标签须直接指向提交")
                continue
        elif kind != b"commit":
            problems.add("仅允许推送已检查的提交和标签")
            continue
        commits.update(git("rev-list", oid).decode("ascii").splitlines())
    for commit in commits:
        problems.update(inspect_object("commit", commit, terms))
        tree = git("ls-tree", "--full-tree", "-rz", commit)
        problems.update(inspect_files(tree, terms, seen_files))
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--message", type=Path)
    mode.add_argument("--push", action="store_true")
    args = parser.parse_args()
    try:
        for key in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            ident = git("var", key).decode("utf-8").rsplit(" ", 2)[0]
            if ident != IDENTITY:
                print(
                    "提交已拦截：Git 作者或提交者须使用本仓库的项目署名。",
                    file=sys.stderr,
                )
                return 1
        terms = private_terms()
        if args.push:
            problems = sorted(inspect_push(terms))
        elif args.message:
            problems = sorted(
                inspect_text(args.message.read_text(encoding="utf-8"), terms)
            )
        else:
            problems = inspect_files(
                git("ls-files", "--stage", "-z"), terms, set(), index=True
            )
    except (
        OSError,
        ValueError,
        TypeError,
        subprocess.CalledProcessError,
        RecursionError,
    ):
        print(
            "提交已拦截：无法读取 Git、配置或待检查的数据，请核对项目环境。",
            file=sys.stderr,
        )
        return 1
    for problem in dict.fromkeys(problems):
        print(f"提交已拦截：{problem}", file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
