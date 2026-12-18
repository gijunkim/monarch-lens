"""Keep the public example reproducible without a live ledger."""

import json
import runpy
from pathlib import Path


def test_readme_cashflow_demo(capsys, tmp_path):
    example = Path(__file__).resolve().parents[2] / "examples" / "cashflow.py"
    runpy.run_path(str(example), run_name="__main__")
    report = json.loads(capsys.readouterr().out)
    assert report["income"] == "4000.00"
    assert report["gross_expenses"] == "3050.00"
    assert report["expense_offsets"] == "50.00"
    assert report["expenses"] == "3000.00"
    assert report["savings"] == "1000.00"
    assert report["savings_rate"] == "0.2500"
    assert report["status"] == "provisional"
    assert not (tmp_path / ".private").exists()
