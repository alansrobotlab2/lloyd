"""Documentation guards for the retired OpenClaw voice services (#5409)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "agent-services" / "docs"
RETIRED_REFERENCE_RE = re.compile(
    r"lloyd-voice-mode\.service|lloyd-voice-mcp\.service|voice_mode\.py|voice_services\.py"
)
HISTORICAL_RE = re.compile(r"\b(?:historical|retired)\b", re.IGNORECASE)
HISTORICAL_DISCLAIMER = "not current architecture or operating reference"
RETIRED_PORT_RE = re.compile(r"(?<!\d)(?:8092|8094)(?!\d)")


def _is_historical_document(text: str) -> bool:
    """Only an opening banner can make a whole document historical."""
    first_section = text.split("\n## ", 1)[0]
    return bool(HISTORICAL_RE.search(first_section)) and HISTORICAL_DISCLAIMER in first_section


def _current_reference_lines(text: str) -> list[str]:
    """Return current lines naming a retired symbol or port, excluding historical sections."""
    hits: list[str] = []
    in_historical_section = False
    for line_number, line in enumerate(text.splitlines(), 1):
        if line.startswith("## "):
            in_historical_section = False
        elif line.startswith("### "):
            in_historical_section = bool(HISTORICAL_RE.search(line))
        if not in_historical_section and (
            RETIRED_REFERENCE_RE.search(line) or RETIRED_PORT_RE.search(line)
        ):
            hits.append(f"{line_number}: {line.strip()}")
    return hits


def _retired_references(docs_dir: Path) -> list[str]:
    """Return retired-symbol lines outside explicit historical documents/sections."""
    hits: list[str] = []
    for path in sorted(docs_dir.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if _is_historical_document(text):
            continue
        hits.extend(f"{path.name}:{hit}" for hit in _current_reference_lines(text))
    return hits


def test_services_md_retired_voice_units_have_no_current_sections():
    """Clause 1: no current service, dependency, startup, or port entry names the retired voice units."""
    text = (DOCS / "services.md").read_text(encoding="utf-8")
    current_lines = _current_reference_lines(text)
    assert not current_lines, (
        "services.md still presents the retired voice units or ports 8092/8094 as current:\n"
        + "\n".join(f"services.md:{line}" for line in current_lines)
    )


def test_voice_mode_integration_is_explicitly_historical():
    """Clause 2: the OpenClaw bridge document cannot read as current architecture."""
    path = DOCS / "voice-mode-integration.md"
    if not path.exists():
        return
    first_section = path.read_text(encoding="utf-8").split("\n## ", 1)[0]
    assert HISTORICAL_RE.search(first_section), (
        "the opening section must explicitly mark the OpenClaw bridge historical/retired"
    )
    assert HISTORICAL_DISCLAIMER in first_section, (
        "the opening section must say the document is not current architecture or operating reference"
    )


def test_no_non_historical_doc_line_references_retired_openclaw_voice():
    """Clause 3: no current documentation line names the retired scripts or units."""
    hits = _retired_references(DOCS)
    assert not hits, "Retired OpenClaw voice references remain in operating prose:\n" + "\n".join(hits)


def test_retired_reference_scanner_distinguishes_current_and_historical_prose(tmp_path):
    """Positive controls prove every retired symbol fires on current prose, not historical prose."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "current.md").write_text(
        "# Current\n\n"
        "### lloyd-voice-mode.service\n\n"
        "voice_mode.py\n\n"
        "| Depends on | `lloyd-voice-mcp.service` |\n\n"
        "| Script | `uv run voice_services.py --port 8094` |\n",
        encoding="utf-8",
    )
    (docs / "history.md").write_text(
        "# History\n\n> **Historical / retired:** not current architecture or operating reference\n\n"
        "## Architecture\n\nvoice_mode.py and lloyd-voice-mcp.service on ports 8092/8094\n",
        encoding="utf-8",
    )
    (docs / "section.md").write_text(
        "# Current\n\n### lloyd-voice-mcp.service (retired)\n\nvoice_services.py\n",
        encoding="utf-8",
    )
    assert _retired_references(docs) == [
        "current.md:3: ### lloyd-voice-mode.service",
        "current.md:5: voice_mode.py",
        "current.md:7: | Depends on | `lloyd-voice-mcp.service` |",
        "current.md:9: | Script | `uv run voice_services.py --port 8094` |",
    ]


def test_services_md_guard_rejects_current_retired_dependencies_and_ports():
    """Positive controls prove clause 1 fires on dependencies, startup entries, and both ports."""
    text = (
        "# Services\n\n"
        "### openclaw-gateway.service\n\n"
        "| Depends on | `lloyd-voice-mcp.service` |\n\n"
        "## Startup Order\n\n"
        "voice_mode.py (:8092) -> lloyd-voice-mcp.service (:8094)\n"
    )
    assert _current_reference_lines(text) == [
        "5: | Depends on | `lloyd-voice-mcp.service` |",
        "9: voice_mode.py (:8092) -> lloyd-voice-mcp.service (:8094)",
    ]
