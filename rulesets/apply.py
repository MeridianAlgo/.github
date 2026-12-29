"""Keep every repository's rulesets the same. Needs the gh CLI and, to apply, a repository admin login.

python rulesets/apply.py --self-test      check the payloads, no network
python rulesets/apply.py                  show what differs, change nothing
python rulesets/apply.py --apply [REPO..] save a backup, then update
"""

import json
import pathlib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

ORG = "MeridianAlgo"
HERE = pathlib.Path(__file__).parent
MAIN, TAGS = "main", "version tags"
LEGACY = {"Push & Pull", "Push and Pull", "Protect"}  # what "main" replaces
# Organization admins, repository admins (role 5) and deploy keys (TickerAtlas's daily data commit).
BYPASS = [
    {"actor_id": None, "actor_type": "OrganizationAdmin", "bypass_mode": "always"},
    {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"},
    {"actor_id": None, "actor_type": "DeployKey", "bypass_mode": "always"},
]


def ruleset(name, target, include, rules, existing=None):
    """Apps that can bypass today still can. The write and maintain roles can't, or the rules would bind nobody."""
    kept = list(BYPASS)
    seen = {(a["actor_type"], a["actor_id"]) for a in kept}
    for a in (existing or {}).get("bypass_actors") or []:
        # GitHub reports OrganizationAdmin with an id of 1 or null
        if (
            a["actor_type"] not in ("OrganizationAdmin", "DeployKey", "RepositoryRole")
            and (a["actor_type"], a["actor_id"]) not in seen
        ):
            kept.append(a)
    return {
        "name": name,
        "target": target,
        "enforcement": "active",
        "conditions": {"ref_name": {"include": [include], "exclude": []}},
        "bypass_actors": kept,
        "rules": rules,
    }


def main_ruleset(config, existing=None):
    rules = [{"type": "deletion"}, {"type": "non_fast_forward"}]
    if config.get("pull_request", True):
        rules.append({"type": "required_linear_history"})
        rules.append(
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 0,
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                },
            }
        )
        if config["checks"]:
            rules.append(
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": False,
                        "required_status_checks": [{"context": c} for c in config["checks"]],
                    },
                }
            )
    return ruleset(MAIN, "branch", "~DEFAULT_BRANCH", rules, existing)


def tag_ruleset(existing=None):
    # Creation stays open: release workflows create tags with the default token.
    rules = [{"type": "update"}, {"type": "deletion"}, {"type": "non_fast_forward"}]
    return ruleset(TAGS, "tag", "refs/tags/v*", rules, existing)


def gh(path, method="GET", body=None):
    cmd = ["gh", "api", path, "-X", method] + (["--input", "-"] if body else [])
    done = subprocess.run(
        cmd, input=json.dumps(body) if body else None, capture_output=True, text=True, encoding="utf-8"
    )
    if done.returncode:
        raise RuntimeError(f"{method} {path}: {done.stdout.strip()} {done.stderr.strip()}")
    return json.loads(done.stdout) if done.stdout.strip() else None


def matches(want, have):
    """GitHub adds default parameters to what it returns, so only compare what we set."""
    if isinstance(want, dict):
        return isinstance(have, dict) and all(matches(v, have.get(k)) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(have, list) and len(want) == len(have) and all(any(matches(w, h) for h in have) for w in want)
    return want == have


def sync(repo, config, apply):
    base = f"repos/{ORG}/{repo}/rulesets"
    current = [gh(f"{base}/{r['id']}") for r in gh(f"{base}?includes_parents=false")]
    old_main = next((r for r in current if r["name"] == MAIN or r["name"] in LEGACY), None)
    old_tags = next((r for r in current if r["name"] == TAGS), None)
    lines = [
        f"{repo}: also has {r['name']!r} ({r['enforcement']}), left alone"
        for r in current
        if r not in (old_main, old_tags)
    ]
    for want, have in ((main_ruleset(config, old_main), old_main), (tag_ruleset(old_tags), old_tags)):
        # bypass_actors is only returned to admins
        compared = {k: v for k, v in want.items() if k != "bypass_actors" or (have and "bypass_actors" in have)}
        if have and matches(compared, have):
            lines.append(f"{repo}: {want['name']} ok")
        elif not apply:
            lines.append(f"{repo}: {want['name']} {'differs from ' + repr(have['name']) if have else 'is missing'}")
        else:
            if have and "bypass_actors" not in have:
                raise RuntimeError(
                    f"{repo}: can't read bypass actors, so applying could lock a bot out. Use an admin login."
                )
            if have:
                backup = HERE / "backup" / f"{repo}-{have['id']}.json"
                backup.parent.mkdir(exist_ok=True)
                if not backup.exists():
                    backup.write_text(json.dumps(have, indent=2), encoding="utf-8")
            gh(f"{base}/{have['id']}" if have else base, "PUT" if have else "POST", want)
            lines.append(f"{repo}: {want['name']} {'updated' if have else 'created'}")
    return "\n".join(lines)


def self_test(repos):
    kinds = lambda r: {x["type"] for x in r["rules"]}
    assert "pull_request" not in kinds(main_ruleset({"pull_request": False}))
    assert "required_status_checks" not in kinds(main_ruleset({"checks": []}))
    assert {"pull_request", "required_status_checks"} <= kinds(main_ruleset({"checks": ["test"]}))
    app = {"actor_id": 42, "actor_type": "Integration", "bypass_mode": "always"}
    write = {"actor_id": 4, "actor_type": "RepositoryRole", "bypass_mode": "always"}
    admin = {"actor_id": 1, "actor_type": "OrganizationAdmin", "bypass_mode": "always"}
    assert main_ruleset({"checks": []}, {"bypass_actors": [app, admin, write]})["bypass_actors"] == BYPASS + [app]
    assert matches({"a": [{"b": 1}]}, {"a": [{"b": 1, "extra": 2}]}) and not matches({"a": [1]}, {"a": [1, 2]})
    for name, config in repos.items():
        assert not config.get("pull_request", True) or isinstance(config["checks"], list), name
    print("ok")


if __name__ == "__main__":
    args = sys.argv[1:]
    repos = json.loads((HERE / "repos.json").read_text(encoding="utf-8"))
    repos.pop("_comment")
    if "--self-test" in args:
        self_test(repos)
        sys.exit()
    names = [a for a in args if not a.startswith("-")] or list(repos)
    failed = False
    with ThreadPoolExecutor(6) as pool:
        for job in [pool.submit(sync, n, repos[n], "--apply" in args) for n in names]:
            try:
                print(job.result())
            except RuntimeError as error:
                failed = True
                print(error, file=sys.stderr)
    sys.exit(failed)
