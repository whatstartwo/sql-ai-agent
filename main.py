"""
AI Agent for SQL Query Plan Analysis (Python + OpenAI v1 SDK)

Features
--------
Input:
  - Schema (DDL text or file)
  - Statistics clone dump (text or JSON notes)
  - Query plans in XML (estimated or actual)

Output:
  - Operator cost distribution & summary tables
  - Red flags (potential performance issues) extracted heuristically
  - Multi-plan comparison & regression summary
  - Recommendations to improve performance (LLM-backed)
  - Workload understanding for a set of queries (patterns & bottlenecks)

Usage
-----
# 1) Install deps (in your virtualenv)
#    pip install "openai>=1.0.0" lxml pandas python-dotenv tabulate
#
# 2) Set your key in .env (next to this file):
#    OPENAI_API_KEY=sk-...
#
# 3) Run examples:
#    python sql_ai_agent.py --plans path/to/plan1.xml path/to/plan2.xml \
#       --schema path/to/schema.sql --stats path/to/stats.txt --out outdir
#
#    Or analyze a folder of plans:
#    python sql_ai_agent.py --plan-dir ./plans --out outdir
#
# Notes
# -----
# - This script does *not* require DB access; it analyzes artifacts you provide.
# - It combines deterministic heuristics + LLM reasoning to produce guidance.
# - Works with SQL Server-style XML showplans (Estimated/Actual). Non-critical
#   nodes/attributes may be ignored gracefully.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
from lxml import etree
from dotenv import load_dotenv
from tabulate import tabulate
from openai import OpenAI

# ------------------------------
# Utilities
# ------------------------------

def read_text(path: Optional[str]) -> str:
    if not path:
        return ""
    p = Path(path)
    return p.read_text(encoding="utf-8", errors="ignore")


def list_plan_files(plan_dir: Optional[str], plan_paths: List[str]) -> List[Path]:
    files: List[Path] = []
    if plan_dir:
        for ext in ("*.xml", "*.XML", ".sqlplan"):
            files.extend(sorted(Path(plan_dir).glob(ext)))
    for p in plan_paths:
        files.append(Path(p))
    # de-dupe and keep only existing
    seen = set()
    out: List[Path] = []
    for f in files:
        if f.exists() and f not in seen:
            out.append(f)
            seen.add(f)
    return out


# ------------------------------
# Plan Parsing
# ------------------------------

class PlanParser:
    """Parses SQL Server XML Showplan into a flat operator table.

    Produces a pandas.DataFrame with columns:
      plan_id, node_id, physical_op, logical_op, est_rows, est_io_cost, est_cpu_cost,
      est_subtree_cost, actual_rows, actual_execs, table, index, predicate, warnings,
      parallel, dop, parent_node_id, estimated_row_size, node_estimate_rows
    """

    NS = {"p": "http://schemas.microsoft.com/sqlserver/2004/07/showplan"}

    def __init__(self, plan_path: Path, plan_id: Optional[str] = None):
        self.path = plan_path
        self.plan_id = plan_id or plan_path.stem
        self.tree = etree.parse(str(plan_path))

    def _text(self, node, attr, default=None):
        return node.get(attr) if node is not None and node.get(attr) is not None else default

    def _findall(self, xpath: str):
        return self.tree.findall(xpath, namespaces=self.NS)

    def parse(self) -> pd.DataFrame:
        rows: List[Dict] = []

        # Extract DOP / parallel flags from QueryPlan if present
        qp = self.tree.find(".//p:QueryPlan", namespaces=self.NS)
        dop = None
        if qp is not None:
            dop = qp.get("DegreeOfParallelism") or qp.get("CachedPlanSize")  # keep DOP if present

        # RelOp nodes capture operators
        for relop in self._findall(".//p:RelOp"):
            node = relop
            node_id = self._text(node, "NodeId")
            phys = self._text(node, "PhysicalOp", "")
            logi = self._text(node, "LogicalOp", "")
            est_rows = self._text(node, "EstimateRows")
            est_io = self._text(node, "EstimateIO")
            est_cpu = self._text(node, "EstimateCPU")
            est_sub = self._text(node, "EstimatedTotalSubtreeCost")
            par = self._text(node, "Parallel", "false")
            est_row_size = self._text(node, "EstimatedRowSize")

            # Actuals (if Actual plan)
            runtime = node.find(".//p:RunTimeInformation/p:RunTimeCountersPerThread", namespaces=self.NS)
            actual_rows = runtime.get("ActualRows") if runtime is not None else None
            actual_execs = runtime.get("ActualExecutions") if runtime is not None else None

            # Table/Index targets (Seek/Scan)
            obj = node.find(".//p:Object", namespaces=self.NS)
            table = obj.get("Table") if obj is not None else None
            index = obj.get("Index") if obj is not None else None

            # Predicate (try to capture simple scalar string)
            pred_el = node.find(".//p:Predicate", namespaces=self.NS)
            predicate = etree.tostring(pred_el, encoding=str) if pred_el is not None else None

            warn_el = node.find(".//p:Warnings", namespaces=self.NS)
            warnings = etree.tostring(warn_el, encoding=str) if warn_el is not None else None

            parent = None  # Could be filled by traversing ancestors if needed

            rows.append({
                "plan_id": self.plan_id,
                "node_id": safe_float(node_id),
                "physical_op": phys,
                "logical_op": logi,
                "est_rows": safe_float(est_rows),
                "est_io_cost": safe_float(est_io),
                "est_cpu_cost": safe_float(est_cpu),
                "est_subtree_cost": safe_float(est_sub),
                "actual_rows": safe_float(actual_rows),
                "actual_execs": safe_float(actual_execs),
                "table": table,
                "index": index,
                "predicate": predicate,
                "warnings": warnings,
                "parallel": par == "true",
                "dop": safe_float(dop),
                "parent_node_id": safe_float(parent),
                "estimated_row_size": safe_float(est_row_size),
                "node_estimate_rows": safe_float(est_rows),
            })

        df = pd.DataFrame(rows)
        # Fill NaNs for sorts
        for c in ("est_rows", "est_io_cost", "est_cpu_cost", "est_subtree_cost", "actual_rows", "actual_execs"):
            if c in df.columns:
                df[c] = df[c].fillna(0.0).infer_objects(copy=False)

        return df


def safe_float(x):
    try:
        if x is None:
            return None
        # handle things like "1.23e-05" or "1,234.56"
        return float(str(x).replace(",", ""))
    except Exception:
        return None


# ------------------------------
# Heuristics & Summaries
# ------------------------------

def operator_cost_distribution(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate estimated subtree cost by physical operator and return sorted table."""
    if df.empty:
        return df
    grp = (
        df.groupby(["plan_id", "physical_op"], dropna=False)["est_subtree_cost"]
          .sum()
          .reset_index()
          .sort_values(["plan_id", "est_subtree_cost"], ascending=[True, False])
    )
    grp["share_pct"] = grp.groupby("plan_id")["est_subtree_cost"].transform(
    lambda s: 100 * s / (s.sum() or 1)
)

    return grp


def detect_red_flags(df: pd.DataFrame) -> List[str]:
    issues: List[str] = []
    if df.empty:
        return ["Plan is empty or failed to parse."]

    # 1) High-cost single operators
    top = df.sort_values("est_subtree_cost", ascending=False).head(5)
    for _, r in top.iterrows():
        if (r.get("est_subtree_cost") or 0) > 1.0:  # threshold adjustable
            issues.append(
                f"High subtree cost operator: {r['physical_op']} (Node {int(r['node_id']) if pd.notna(r['node_id']) else '?'}) est_subtree_cost={r['est_subtree_cost']:.4f}"
            )

    # 2) Potential misestimation: actual >> estimated (if actuals present)
    if (df["actual_rows"] > 0).any():
        mis = df[(df["est_rows"] > 0) & (df["actual_rows"] > 0) & ((df["actual_rows"] / df["est_rows"]) > 10)]
        for _, r in mis.iterrows():
            issues.append(
                f"Cardinality underestimation: {r['physical_op']} node={int(r['node_id']) if pd.notna(r['node_id']) else '?'} est_rows={r['est_rows']:.2f} actual_rows={r['actual_rows']:.2f} ratio={(r['actual_rows']/r['est_rows']):.1f}x"
            )

    # 3) Scans on large row estimates
    scans = df[(df["physical_op"].str.contains("Scan", na=False)) & (df["est_rows"] > 1e6)]
    for _, r in scans.iterrows():
        issues.append(
            f"Large scan: {r['physical_op']} on {r.get('table') or '?'} est_rows≈{int(r['est_rows'])}"
        )

    # 4) Warnings
    for _, r in df.dropna(subset=["warnings"]).iterrows():
        # crude extraction for spills, no join predicate, residuals, etc.
        warn_text = str(r["warnings"]).lower()
        if "spill" in warn_text:
            issues.append(f"Spill warning on node {int(r['node_id']) if pd.notna(r['node_id']) else '?'} ({r['physical_op']}).")
        if "no join predicate" in warn_text:
            issues.append(f"Cross join detected at node {int(r['node_id']) if pd.notna(r['node_id']) else '?'}.")

    # 5) Parallelism present but small DOP / skew hints
    if (df["parallel"]).any():
        issues.append("Parallel plan detected. Verify DOP, exchange skew, and repartition costs.")

    return issues or ["No obvious red flags from heuristic pass."]


def compare_plans(dfs: List[pd.DataFrame]) -> pd.DataFrame:
    """Compare operator cost makeups between plans (by physical operator)."""
    if not dfs:
        return pd.DataFrame()
    dists = [operator_cost_distribution(df) for df in dfs]
    merged = None
    for d in dists:
        pivot = d.pivot_table(index="physical_op", columns="plan_id", values="share_pct", aggfunc="sum").fillna(0)
        merged = pivot if merged is None else merged.join(pivot, how="outer", rsuffix="_dup")
    return merged.fillna(0).sort_index()


# ------------------------------
# LLM Agent
# ------------------------------

AGENT_SYSTEM_PROMPT = (
    "You are a senior SQL Query Optimizer engineer. Given: (1) database schema, "
    "(2) stats/clone notes, (3) one or more SQL Server XML showplans parsed into operator tables, "
    "you will: (a) analyze operator cost distribution, (b) identify performance red flags, "
    "(c) compare multiple plans and summarize regressions/improvements, and (d) recommend concrete actions. "
    "Prefer specific, actionable recommendations (indexes, rewrites, stats fixes). Keep output structured."
)


def llm_recommendations(client: OpenAI, schema_text: str, stats_text: str,
                        plan_summaries: Dict[str, Dict[str, object]],
                        model: str = "gpt-4o-mini") -> str:
    """Ask the LLM to synthesize findings & recommendations.

    plan_summaries: dict keyed by plan_id with values containing:
      - operator_costs (table as TSV string)
      - red_flags (list of strings)
      - top_ops (table as TSV string)
      - plan_shape (basic counts)
    """
    content = [
        {"type": "text", "text": "SCHEMA:\n" + (schema_text[:20000] if schema_text else "<none>")},
        {"type": "text", "text": "\nSTATS/CLONE NOTES:\n" + (stats_text[:16000] if stats_text else "<none>")},
        {"type": "text", "text": "\nPLAN SUMMARIES:"},
    ]
    for pid, summary in plan_summaries.items():
        content.append({"type": "text", "text": f"\n=== Plan {pid} ==="})
        if summary.get("plan_shape"):
            content.append({"type": "text", "text": f"Plan shape: {summary['plan_shape']}"})
        if summary.get("operator_costs"):
            content.append({"type": "text", "text": "\nOperator cost distribution (% of est_subtree_cost):\n" + summary["operator_costs"]})
        if summary.get("top_ops"):
            content.append({"type": "text", "text": "\nTop operators by estimated subtree cost:\n" + summary["top_ops"]})
        if summary.get("red_flags"):
            content.append({"type": "text", "text": "\nRed flags:\n- " + "\n- ".join(summary["red_flags"])})

    user_instructions = (
        "Analyze the above artifacts. Produce output with *four* sections:\n"
        "1) Cost Distribution Insights\n"
        "2) Red Flags & Root Causes\n"
        "3) Cross-Plan Comparison (if multiple plans present)\n"
        "4) Recommendations (SQL rewrites, indexes, stats, cardinality fixes, query hints as last resort).\n"
        "Be concise but specific. Include any caveats where data is missing."
    )

    resp = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": content + [{"type": "text", "text": "\n\n" + user_instructions}]},
        ],
        temperature=0.2,
    )
    return resp.choices[0].message.content


# ------------------------------
# Orchestration / CLI
# ------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description="AI Agent for SQL Query Plan Analysis")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--plans", nargs="*", help="Explicit plan XML paths")
    g.add_argument("--plan-dir", help="Directory containing plan XML files")
    parser.add_argument("--schema", help="Path to schema DDL (text)")
    parser.add_argument("--stats", help="Path to stats/clone notes (text)")
    parser.add_argument("--model", default="gpt-4o-mini", help="OpenAI model name")
    parser.add_argument("--out", default="out", help="Output directory for CSVs and report")
    args = parser.parse_args(argv)

    # Decide output directory
    if args.out:
        out_dir = Path(args.out)
    elif args.plan_dir:
        out_dir = Path(args.plan_dir)
    else:
        out_dir = Path("out")  # final fallback if neither is given

    out_dir.mkdir(parents=True, exist_ok=True)

    plan_files = list_plan_files(args.plan_dir, args.plans or [])
    if not plan_files:
        print("No plan files found.")
        return 2

    schema_text = read_text(args.schema)
    stats_text = read_text(args.stats)

    # OpenAI client
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        print("ERROR: OPENAI_API_KEY not set in environment or .env file.")
        return 3
    client = OpenAI(api_key=api_key)

    # Parse all plans
    plan_dfs: Dict[str, pd.DataFrame] = {}
    for pf in plan_files:
        try:
            df = PlanParser(pf).parse()
            plan_dfs[pf.stem] = df
            df.to_csv(out_dir / f"{pf.stem}_operators.csv", index=False)
        except Exception as e:
            print(f"Failed to parse {pf}: {e}")

    # Summaries per plan
    summaries: Dict[str, Dict[str, object]] = {}
    for pid, df in plan_dfs.items():
        cost_dist = operator_cost_distribution(df)
        top_ops = df.sort_values("est_subtree_cost", ascending=False).head(15)[
            ["node_id", "physical_op", "logical_op", "est_rows", "est_subtree_cost", "actual_rows", "actual_execs", "table", "index"]
        ]
        issues = detect_red_flags(df)

        # Save artifacts
        cost_csv = out_dir / f"{pid}_cost_distribution.csv"
        cost_dist.to_csv(cost_csv, index=False)
        top_csv = out_dir / f"{pid}_top_ops.csv"
        top_ops.to_csv(top_csv, index=False)

        summaries[pid] = {
            "operator_costs": to_tsv(cost_dist),
            "top_ops": to_tsv(top_ops),
            "red_flags": issues,
            "plan_shape": {
                "operators": int(len(df)),
                "scans": int(df["physical_op"].str.contains("Scan", na=False).sum()),
                "seeks": int(df["physical_op"].str.contains("Seek", na=False).sum()),
                "joins": int(df["physical_op"].str.contains("Join", na=False).sum()),
                "agg": int(df["physical_op"].str.contains("Aggregate|Hash Match", na=True).sum()),
                "has_actuals": bool((df["actual_rows"] > 0).any()),
            },
        }

    # Multi-plan comparison
    if len(plan_dfs) >= 2:
        comp = compare_plans(list(plan_dfs.values()))
        comp.to_csv(out_dir / "comparison_operator_shares.csv")

    # LLM Synthesis
    analysis = llm_recommendations(client, schema_text, stats_text, summaries, model=args.model)
    report_path = out_dir / "analysis_report.md"
    report_path.write_text(analysis, encoding="utf-8")

    # Console output (brief)
    print("\n=== Summary (console) ===")
    for pid, s in summaries.items():
        print(f"\n[Plan {pid}] Red flags:\n- " + "\n- ".join(s["red_flags"]))
        print("\nOperator cost distribution (top):")
        print(tabulate(pd.read_csv(out_dir / f"{pid}_cost_distribution.csv").head(10), headers="keys", tablefmt="psql", showindex=False))

    print(f"\nWrote artifacts to: {out_dir.resolve()}\n - *_operators.csv per plan\n - *_cost_distribution.csv per plan\n - comparison_operator_shares.csv (if multiple plans)\n - analysis_report.md (LLM recommendations)")

    return 0


def to_tsv(df: pd.DataFrame, max_rows: int = 80) -> str:
    if df is None or df.empty:
        return "<empty>"
    if len(df) > max_rows:
        df = df.head(max_rows)
    return df.to_csv(index=False, sep="\t").strip()


if __name__ == "__main__":
    sys.exit(main())

# --- Minimal Prototype: parse a .sqlplan and plot operator cost distribution ---
# Save as: plan_cost_plot.py
# Usage:
#   python plan_cost_plot.py path/to/plan.sqlplan  # saves bar chart PNG next to the plan
# Deps:
#   pip install matplotlib lxml  # (lxml optional; stdlib ElementTree fallback included)

import sys
import os
from collections import defaultdict

# Prefer lxml if available (better namespace handling), else fallback to stdlib
try:
    from lxml import etree as ET
    _USE_LXML = True
except Exception:
    import xml.etree.ElementTree as ET
    _USE_LXML = False

import matplotlib.pyplot as plt

NS = {"p": "http://schemas.microsoft.com/sqlserver/2004/07/showplan"}


def parse_showplan(path):
    """Return a dict {PhysicalOp: total_estimated_subtree_cost}.
    Works for SQL Server XML ShowPlan (Estimated or Actual)."""
    if _USE_LXML:
        tree = ET.parse(path)
        root = tree.getroot()
        relops = root.findall(".//p:RelOp", namespaces=NS)
        get = lambda el, k: el.get(k)
    else:
        tree = ET.parse(path)
        root = tree.getroot()
        # ElementTree needs explicit namespace in tags
        relops = root.findall(".//{http://schemas.microsoft.com/sqlserver/2004/07/showplan}RelOp")
        def get(el, k):
            return el.attrib.get(k)

    costs = defaultdict(float)
    for n in relops:
        phys = get(n, "PhysicalOp") or "(Unknown)"
        est_sub = get(n, "EstimatedTotalSubtreeCost")
        if est_sub is None:
            # Sometimes older plans put EstimateCPU+EstimateIO but not subtree
            est_io = get(n, "EstimateIO")
            est_cpu = get(n, "EstimateCPU")
            try:
                est_sub_val = (float(est_io or 0) + float(est_cpu or 0))
            except Exception:
                est_sub_val = 0.0
        else:
            try:
                est_sub_val = float(str(est_sub).replace(",", ""))
            except Exception:
                est_sub_val = 0.0
        costs[phys] += est_sub_val
    return dict(costs)


def plot_cost_distribution(costs: dict, out_png: str, title: str = "Operator Cost Distribution"):
    if not costs:
        print("No operators parsed or cost data empty.")
        return
    # sort by cost desc
    items = sorted(costs.items(), key=lambda x: x[1], reverse=True)
    ops = [k for k, _ in items]
    vals = [v for _, v in items]

    plt.figure(figsize=(10, 5))
    plt.bar(ops, vals)
    plt.xticks(rotation=45, ha='right')
    plt.title(title)
    plt.xlabel("Physical Operator")
    plt.ylabel("Estimated Total Subtree Cost (sum)")
    plt.tight_layout()
    plt.savefig(out_png, dpi=150)
    print(f"Saved: {out_png}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python plan_cost_plot.py path/to/plan.sqlplan")
        sys.exit(2)
    plan_path = sys.argv[1]
    if not os.path.isfile(plan_path):
        print(f"File not found: {plan_path}")
        sys.exit(2)

    costs = parse_showplan(plan_path)
    base, _ = os.path.splitext(plan_path)
    out_png = base + "_operator_costs.png"
    title = f"Operator Cost Distribution: {os.path.basename(plan_path)}"
    plot_cost_distribution(costs, out_png, title)

