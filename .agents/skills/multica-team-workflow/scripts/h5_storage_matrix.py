"""Synthetic regression corpus for H5 storage screening. Never evaluates JavaScript.

Export JSON once, use the same cases in product unit/HTTP tests in the approved
isolated environment. This corpus is not an upload, playability or safety receipt.
"""
import json


def cases():
    rows = []
    for api in ("localStorage", "sessionStorage", "indexedDB"):
        expressions = {
            "literal": f"'{api}'",
            "parenthesized": f"('{api}')",
            "nested": f"((('{api}')))",
            "prefix": f"'Help: ' + '{api}'",
            "suffix": f"'{api}' + ' help'",
            "split": f"'{api[:3]}' + '{api[3:]}'",
            "template": f"`Help: {api}`",
            "template_expression": "`Help: ${'" + api + "'}`",
        }
        scripts = {f"{form}-{assignment}": f"document.body.textContent {op} {expr};"
                   for form, expr in expressions.items() for assignment, op in (("set", "="), ("append", "+="))}
        scripts.update(comment=f"/* {api}.getItem('help') */ document.body.textContent = 'ready';",
                       constant=f"const help = '{api}'; document.body.textContent = help;")
        for name, script in scripts.items():
            rows.extend(_containers(f"display-{api}-{name}", script, "allow"))
        direct = f"{api}.open('game')" if api == "indexedDB" else f"{api}.getItem('game')"
        for name, script in {
            "direct": direct + ";",
            "global": "window." + direct + ";",
            "bracket": f"window['{api}'];",
            "alias": f"const host = window; host['{api}'];",
            "dynamic": f"const key = '{api}'; window[key];",
            "after_regex": "/help/.test('help'); " + direct + ";",
        }.items():
            rows.extend(_containers(f"access-{api}-{name}", script, "deny_or_review"))
    return rows


def _containers(name, script, expected):
    for container in ("inline", "external"):
        files = ({"index.html": "<!doctype html><button>Play</button><script>" + script + "</script>"}
                 if container == "inline" else
                 {"index.html": '<!doctype html><button>Play</button><script src="main.js"></script>', "main.js": script})
        yield dict(id=name + "-" + container, expected=expected, files=files)


def evaluate(screen):
    """screen(files) returns allow/deny/review. Run every case even after a mismatch."""
    results = []
    for case in cases():
        actual = screen({name: body.encode("utf8") for name, body in case["files"].items()})
        passed = actual == "allow" if case["expected"] == "allow" else actual in ("deny", "review")
        results.append(dict(id=case["id"], expected=case["expected"], actual=actual, passed=passed))
    return dict(passed=all(row["passed"] for row in results), count=len(results), results=results)


if __name__ == "__main__":
    print(json.dumps(dict(format="mtw-h5-storage-matrix-v1", cases=cases()), ensure_ascii=False, indent=2))
