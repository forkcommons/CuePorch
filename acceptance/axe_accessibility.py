"""Run axe-core WCAG 2.2 AA scans through Playwright.

The axe-core browser bundle is the pinned copy installed by
``@axe-core/playwright`` in ``ui/package.json``. CI installs it with
``npm ci --prefix ui``.
"""

from pathlib import Path

AXE_SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "ui"
    / "node_modules"
    / "axe-core"
    / "axe.min.js"
)
WCAG_22_AA_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
BLOCKING_IMPACTS = {"critical", "serious"}


def _format_violation(violation):
    lines = [
        f"  [{violation.get('impact', 'unknown')}] {violation['id']}: {violation.get('help', '')}"
    ]
    for node in violation.get("nodes", [])[:8]:
        target = " ".join(str(item) for item in node.get("target", []))
        summary = (node.get("failureSummary") or "").replace("\n", " ")
        lines.append(f"    - {target} :: {summary[:240]}")
    if len(violation.get("nodes", [])) > 8:
        lines.append(f"    - ... and {len(violation['nodes']) - 8} more nodes")
    return "\n".join(lines)


def scan(target, label, *, tags=None, exclude=None):
    """Run axe-core against the whole document of a Playwright page or frame."""
    if not AXE_SCRIPT.is_file():
        raise AssertionError(
            f"axe-core bundle is missing at {AXE_SCRIPT}; run `npm ci --prefix ui` first"
        )
    if not target.evaluate("() => Boolean(window.axe && window.axe.run)"):
        target.add_script_tag(path=str(AXE_SCRIPT))
    options = {"runOnly": {"type": "tag", "values": list(tags or WCAG_22_AA_TAGS)}}
    context = {"exclude": [list(item) if isinstance(item, (list, tuple)) else [str(item)]
                           for item in exclude]} if exclude else None
    result = target.evaluate(
        """async ({ context, options }) => {
            const results = await axe.run(context || document, options);
            return { violations: results.violations, incomplete: results.incomplete };
        }""",
        {"context": context, "options": options},
    )
    violations = result["violations"]
    severe = [item for item in violations if item.get("impact") in BLOCKING_IMPACTS]
    if severe:
        details = "\n".join(_format_violation(item) for item in severe)
        raise AssertionError(
            f"{label}: axe-core WCAG 2.2 AA found {len(severe)} critical/serious "
            f"violation(s):\n{details}"
        )
    return {
        "label": label,
        "violations": violations,
        "incomplete": result["incomplete"],
        "severe": severe,
    }


def summary(scans):
    """Return a compact receipt for assertions and evidence output."""
    return [
        {
            "label": item["label"],
            "violations": [
                {"id": v["id"], "impact": v.get("impact"), "nodes": len(v.get("nodes", []))}
                for v in item["violations"]
            ],
            "incomplete": [
                {"id": v["id"], "impact": v.get("impact"), "nodes": len(v.get("nodes", []))}
                for v in item["incomplete"]
            ],
        }
        for item in scans
    ]
