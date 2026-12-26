"""独立运行时验证 develop 只在统一 CI 中自动构建。"""

from pathlib import Path

import yaml


def validate_develop_workflow() -> bool:
    """保留无写权限的手动构建入口，禁止重复的推送触发器。"""
    root = Path(__file__).resolve().parents[3] / ".github/workflows"
    manual = yaml.safe_load((root / "develop-automation.yml").read_text("utf-8"))
    ci = yaml.safe_load((root / "ci.yml").read_text("utf-8"))
    assert set(manual[True]) == {"workflow_dispatch"}
    assert manual["permissions"] == {"contents": "read"}
    assert set(manual["jobs"]) == {"build"}
    assert "develop" in ci[True]["push"]["branches"]
    for workflow in (manual, ci):
        assert (
            workflow["jobs"]["build"]["uses"]
            == "./.github/workflows/reusable-build.yml"
        )
    return True


if __name__ == "__main__":
    validate_develop_workflow()
    print("develop 构建工作流校验通过")
