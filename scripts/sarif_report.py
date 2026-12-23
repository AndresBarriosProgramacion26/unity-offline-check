"""Small, dependency-free SARIF 2.1.0 writer for the offline checks."""
from pathlib import Path
from urllib.parse import quote
import json


def artifact_location(path: Path) -> dict:
    path = path.resolve()
    root = Path.cwd().resolve()
    if path.is_relative_to(root):
        return {"uri": quote(path.relative_to(root).as_posix(), safe="/"), "uriBaseId": "%SRCROOT%"}
    return {"uri": path.as_uri()}


def result(rule: str, message: str, path: Path, line=None, column=None) -> dict:
    location = {"artifactLocation": artifact_location(path)}
    if line is not None and line > 0:
        location["region"] = {"startLine": line}
        if column is not None and column > 0:
            location["region"]["startColumn"] = column
    return {
        "ruleId": rule,
        "level": "error",
        "message": {"text": message},
        "locations": [{"physicalLocation": location}],
    }


def write_report(tool: str, rules: dict[str, str], results, notifications=(), successful=True):
    """Emit exactly one log; unlocated tool failures are execution notifications."""
    root_uri = Path.cwd().resolve().as_uri()
    if not root_uri.endswith("/"):
        root_uri += "/"
    run = {
        "tool": {"driver": {"name": tool, "rules": [
            {"id": rule, "shortDescription": {"text": description},
             "defaultConfiguration": {"level": "error"}}
            for rule, description in rules.items()
        ]}},
        "originalUriBaseIds": {"%SRCROOT%": {"uri": root_uri}},
        "results": list(results),
        "invocations": [{
            "executionSuccessful": successful,
            "workingDirectory": {"uri": root_uri},
            "toolExecutionNotifications": [
                {"level": level, "message": {"text": message}}
                for level, message in notifications
            ],
        }],
    }
    print(json.dumps({"$schema": "https://json.schemastore.org/sarif-2.1.0.json",
                      "version": "2.1.0", "runs": [run]}))
