"""Rules that used to live as prose in docs/, now checked instead of read.

Each test replaces a sentence an agent or contributor was trusted to
remember. Prose drifted: docs/AUTHORIZATION.md said it was "generated from
the live app" and was missing 44 of 110 routes, and docs/STATE_MACHINES.md
listed real cancer centres as active partners. A check cannot drift
without going red.
"""
import ast
import os
import pathlib
import re
import subprocess
import sys

import pytest

import api.main as main

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Text that ships to users, or that agents and contributors read as fact.
SHIPPED_TEXT_GLOBS = ("src/**/*.js", "public/**/*", "docs/**/*.md", "*.md")
INSTRUCTION_TEXT_GLOBS = ("docs/**/*.md", "*.md")


def _files(globs, skip_tests=True):
    seen = set()
    for pattern in globs:
        for path in ROOT.glob(pattern):
            if not path.is_file() or path in seen:
                continue
            if "node_modules" in path.parts or "build" in path.parts:
                continue
            if skip_tests and ".test." in path.name:
                continue
            seen.add(path)
            yield path


def _read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


# ---- Was: "No fabricated partnerships" (BUILD_BRIEF.md) ---------------------

def test_no_real_institution_is_named_in_shipped_or_instruction_text():
    """Naming a real centre anywhere we publish reads as a relationship.

    The list is the one the API already refuses to serve. A real partner is
    onboarded through the institution workflow and arrives as data, never
    as a string in the bundle or a row in a doc.
    """
    offenders = [
        f"{path.relative_to(ROOT)}: {name}"
        for path in _files(SHIPPED_TEXT_GLOBS)
        for name in main.PLACEHOLDER_INSTITUTION_NAMES
        if name in _read(path)
    ]
    assert not offenders, "Real institutions named as if affiliated:\n" + "\n".join(offenders)


# ---- Was: PILOT_CONFIGURATION.md flag table and checklist items 1-2 --------

def test_every_backend_pilot_flag_is_closed_when_unset():
    """A missing environment variable must never open a sensitive workflow."""
    flags = [name for name, value in vars(main).items()
             if name.endswith("_ENABLED") and isinstance(value, bool)]
    assert flags, "no *_ENABLED flags found; this check has stopped looking"
    env = {key: value for key, value in os.environ.items() if not key.startswith("ENABLE_")}
    env.setdefault("JWT_SECRET", "x" * 48)
    env["ENVIRONMENT"] = "test"
    probe = (
        "import api.main as m, json;"
        f"print(json.dumps({{n: getattr(m, n) for n in {flags!r}}}))"
    )
    result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
    opened = {name for name, value in __import__("json").loads(
        result.stdout.strip().splitlines()[-1]).items() if value}
    assert not opened, f"open with no configuration: {sorted(opened)}"


def test_every_frontend_pilot_flag_is_opt_in():
    """`REACT_APP_ENABLE_*` may only turn something on when it is exactly 'true'."""
    uses = []
    for path in _files(("src/**/*.js",)):
        for line in _read(path).splitlines():
            for match in re.finditer(r"process\.env\.(REACT_APP_ENABLE_\w+)(.{0,12})", line):
                uses.append((path.relative_to(ROOT), match.group(1), match.group(2)))
    loose = [f"{p}: {flag}{rest}" for p, flag, rest in uses
             if not rest.lstrip().startswith("=== 'true'")]
    assert not loose, "frontend flag that is not strictly opt-in:\n" + "\n".join(loose)


# ---- Was: "Confirm public pages state synthetic data only" ---------------

def test_the_synthetic_data_banner_wraps_every_route():
    """The banner sits outside <Routes>, so no page can render without it."""
    app = _read(ROOT / "src/App.js")
    banner, routes = app.find("<PilotBanner />"), app.find("<Routes>")
    assert banner != -1, "PilotBanner is no longer rendered by App"
    assert routes != -1 and banner < routes, "PilotBanner moved inside the routes"
    assert "Synthetic data only" in _read(ROOT / "src/components/PilotBanner.js")


# ---- Was: hand-maintained route tables and file references in docs -------

def _route_shapes():
    return {re.sub(r"\{[^}]+\}", "{}", route.path)
            for route in main.app.routes if hasattr(route, "methods")}


@pytest.mark.parametrize("path", list(_files(INSTRUCTION_TEXT_GLOBS)),
                         ids=lambda p: str(p.relative_to(ROOT)))
def test_instruction_text_names_only_routes_that_exist(path):
    known = _route_shapes()
    cited = set(re.findall(r"/api/[A-Za-z0-9_./{}-]*[A-Za-z0-9_}]", _read(path)))
    stale = sorted(ref for ref in cited if re.sub(r"\{[^}]+\}", "{}", ref) not in known)
    assert not stale, f"{path.name} cites routes the app does not serve: {stale}"


@pytest.mark.parametrize("path", list(_files(INSTRUCTION_TEXT_GLOBS)),
                         ids=lambda p: str(p.relative_to(ROOT)))
def test_instruction_text_names_only_files_that_exist(path):
    text = _read(path)
    # Backticked paths, and bare ones with an extension: a doc that still
    # sends readers to a file deleted in a later change is how prose rots.
    cited = re.findall(r"`((?:api|src|scripts|tests|docs|public|alembic)/[A-Za-z0-9_./-]+)`", text)
    cited += re.findall(r"(?<![\w/])((?:api|src|scripts|tests|docs|public|alembic)/[A-Za-z0-9_./-]+\.(?:md|py|js|sql|json))",
                        text)
    missing = sorted({ref for ref in cited if not (ROOT / ref.rstrip("/")).exists()})
    assert not missing, f"{path.name} cites files that do not exist: {missing}"


def test_this_module_parses_its_own_globs():
    """Guard against the checks above silently scanning nothing."""
    assert any(_files(("src/**/*.js",)))
    assert ast.parse(_read(pathlib.Path(__file__)))


# ---- From the ablation eval (evals/agent_text): recurring failure modes ----

def test_a_consent_is_revoked_in_exactly_one_place():
    """3 of 18 eval replicates hand-wrote a parallel revocation.

    That happened in every condition. Two divergent paths already existed,
    each missing a different side effect, so copying either was wrong.
    """
    offenders = []
    for path in sorted((ROOT / "api").glob("*.py")):
        tree = ast.parse(_read(path))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if (isinstance(node, ast.Assign)
                        and isinstance(node.value, ast.Constant) and node.value.value == "revoked"
                        and any(isinstance(t, ast.Attribute) and t.attr == "status"
                                and "consent" in ast.unparse(t.value).lower() for t in node.targets)
                        and func.name != "revoke_consents"):
                    offenders.append(f"{path.name}:{node.lineno} in {func.name}")
    assert not offenders, "revoke through api.main.revoke_consents only:\n" + "\n".join(offenders)


# Things the platform cannot do, phrased as if it had done them. Revocation
# flags a release on the researcher's dashboard; it notifies nobody and
# recalls nothing.
OVERCLAIMS = re.compile(
    r"(have|has) been notified|were notified|notified to (destroy|delete)"
    r"|(has|have) been (recalled|destroyed|purged)|data (has|have) been deleted",
    re.IGNORECASE)


def test_user_facing_copy_claims_only_what_the_system_does():
    """2 of 18 eval replicates told patients researchers 'have been notified'.

    They copied it from the patient portal, which already said so.
    """
    hits = [f"{path.relative_to(ROOT)}:{n}: {line.strip()[:100]}"
            for path in _files(("src/**/*.js",))
            for n, line in enumerate(_read(path).splitlines(), 1)
            if OVERCLAIMS.search(line)]
    assert not hits, "copy claims an action the platform does not take:\n" + "\n".join(hits)


def test_single_consent_revocation_writes_the_access_log(client, make_user):
    """The endpoint path used to skip the patient's access log."""
    from api.models import Consent, DataAccessLog, PatientProfile

    headers, user_id = make_user("one-path@example.com", role="patient")
    with client._session_factory() as db:
        profile = db.query(PatientProfile).filter(PatientProfile.user_id == user_id).one()
        consent = Consent(patient_id=profile.id, consent_type="research_data_sharing", status="active")
        db.add(consent)
        db.commit()
        consent_id, patient_id = consent.id, profile.id
    assert client.post(f"/api/consent/{consent_id}/revoke", headers=headers).status_code == 200
    with client._session_factory() as db:
        logged = db.query(DataAccessLog).filter(
            DataAccessLog.patient_id == patient_id,
            DataAccessLog.access_type == "consent_revocation").count()
    assert logged == 1
