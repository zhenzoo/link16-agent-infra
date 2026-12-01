"""Portable entry for SOP-153 table/PRD review-diff lint across all 4 Link16 runtimes."""
import os
import runpy
import sys
from pathlib import Path

root = os.environ.get("LINK16_AGENT_INFRA_ROOT")
roots = [Path(root)] if root else list(Path(__file__).resolve().parents)
if not root and os.environ.get("VIBECODING_ROOT"):
    post = Path(os.environ["VIBECODING_ROOT"]) / "Post"
    roots += [post / "link16-agent-infra", post / "tools/link16-agent-infra"]
entry = next(
    (p / "feishu/table_review_lint.py" for p in roots if (p / "feishu/table_review_lint.py").is_file()),
    None,
)
if entry is None:
    sys.exit("找不到本机 Link16 表格评审检查器（feishu/table_review_lint.py），请核对 LINK16_AGENT_INFRA_ROOT")
sys.path.insert(0, str(entry.parent))
runpy.run_path(str(entry), run_name="__main__")
