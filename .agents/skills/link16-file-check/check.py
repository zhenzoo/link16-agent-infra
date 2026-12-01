"""Portable entry for all registered Link16 agent runtimes."""
import os
from pathlib import Path
import runpy
import sys

root = os.environ.get("LINK16_AGENT_INFRA_ROOT")
roots = [Path(root)] if root else list(Path(__file__).resolve().parents)
if not root and os.environ.get("VIBECODING_ROOT"):
    post = Path(os.environ["VIBECODING_ROOT"]) / "Post"
    roots += [post / "link16-agent-infra", post / "tools/link16-agent-infra"]
entry = next((p / "feishu/file_verification.py" for p in roots if (p / "feishu/file_verification.py").is_file()), None)
if entry is None:
    sys.exit("找不到本机 Link16 文件检查器，请核对 LINK16_AGENT_INFRA_ROOT")
sys.path.insert(0, str(entry.parent))
runpy.run_path(str(entry), run_name="__main__")
