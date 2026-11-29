import argparse, re, sys, os

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_TARGET = os.path.join(REPO_ROOT, "lib", "sys", "remote.sh")

ap = argparse.ArgumentParser(description="Static shell injection pattern scanner")
ap.add_argument("target", nargs="?", default=DEFAULT_TARGET, help="Shell script to scan")
ap.add_argument("--out", default="", help="Optional markdown report output path")
args = ap.parse_args()

target_file = os.path.abspath(args.target)
if not os.path.exists(target_file):
    print(f"Target file not found: {target_file}", file=sys.stderr)
    sys.exit(1)

with open(target_file, "r", encoding="utf-8", errors="replace") as f:
    lines = f.readlines()

patterns = {
    "unquoted_var_in_cmd": r"\$\w+\b[^\"\'\s]+",
    "eval_of_remote_output": r"eval\(.*_remote_.*\)",
    "subshell_of_remote_output": r"\$\((?:_remote_)[^)]+\)",
    "heredoc_with_unquoted_var": r"<<\s*\|\|\s*\$[a-zA-Z0-9_]+",
    "system_with_remote_output": r"system\(.*_remote_.*\)",
    "exec_with_remote_output": r"exec\(.*_remote_.*\)",
    "echo_of_remote_output": r"echo\s+.*_remote_.*",
}

findings = []
for name, pat in patterns.items():
    for i, line in enumerate(lines):
        if re.search(pat, line):
            findings.append((name, i + 1, line.strip()))

rel_target = os.path.relpath(target_file, REPO_ROOT)
report_lines = [
    f"# Security Audit: {rel_target} Shell Injection Analysis\n\n",
    f"Analyzed {len(lines)} lines from `{rel_target}`.\n\n",
    f"### Scanner Findings ({len(findings)} matches):\n\n",
]
if findings:
    report_lines.append("| Pattern Name | Line | Code Snippet |\n|---|---|---|\n")
    for name, lno, snippet in findings:
        clean_snip = snippet.replace("|", "\\|")
        report_lines.append(f"| `{name}` | {lno} | `{clean_snip}` |\n")
else:
    report_lines.append("No severe unquoted variable injections detected in active execution paths.\n")

if args.out:
    report_path = os.path.abspath(args.out)
    with open(report_path, "w", encoding="utf-8") as rf:
        rf.writelines(report_lines)
    print(f"Audit completed: {len(findings)} patterns flagged. Report written to {report_path}")
else:
    print(f"Audit completed ({rel_target}): {len(findings)} patterns flagged.")
