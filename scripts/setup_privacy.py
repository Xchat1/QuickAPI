"""Enable QuickAPI's commit checks and neutral identity in this repository."""

import subprocess
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    repository = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if repository.returncode or Path(repository.stdout.strip()).resolve() != root:
        raise SystemExit("请在已初始化的 QuickAPI Git 仓库中运行此脚本。")

    settings = {
        "user.name": "QuickAPI",
        "user.email": "quickapi@example.invalid",
        "user.useConfigOnly": "true",
        "commit.gpgSign": "false",
        "core.hooksPath": ".githooks",
    }
    for key, value in settings.items():
        subprocess.run(["git", "config", "--local", key, value], cwd=root, check=True)
    print("本仓库已启用提交检查，提交身份为 QuickAPI <quickapi@example.invalid>。")


if __name__ == "__main__":
    main()
