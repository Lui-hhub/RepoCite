import pytest

from repocite.core.common import RepoCiteError, write_json
from repocite.core.markdown import anchors, validate_documents
from repocite.core.validators import verify_proposal


def test_headings_and_explicit_anchors():
    document = """# Quick **Start**
# Quick **Start**
用户指南
========
<a name="custom-anchor"></a>
```md
# Not a heading
```
"""
    assert {"quick-start", "quick-start-1", "用户指南", "custom-anchor"} <= anchors(document)
    assert "not-a-heading" not in anchors(document)


def test_deleting_a_linked_heading_is_rejected(tmp_path):
    old = "# Usage\nRead [this section](#usage).\n"
    (tmp_path / "README.md").write_text(old)
    with pytest.raises(RepoCiteError, match="broken relative link"):
        validate_documents(
            tmp_path, {"README.md": old}, {"README.md": old.replace("# Usage", "# Start")}
        )


def test_cross_file_incoming_link_is_checked(tmp_path):
    original = {"README.md": "[Install](guide.md#install)\n", "guide.md": "# Install\n"}
    for name, content in original.items():
        (tmp_path / name).write_text(content)
    with pytest.raises(RepoCiteError, match="guide.md#install"):
        validate_documents(tmp_path, original, {"guide.md": "# Setup\n"})
    validate_documents(
        tmp_path, original, {"README.md": "[Install](guide.md#setup)\n", "guide.md": "# Setup\n"}
    )


@pytest.mark.parametrize("usage", ["[Guide][read]", "[read][]", "[read]"])
def test_removed_reference_definition_is_rejected(tmp_path, usage):
    (tmp_path / "guide.md").write_text("# Guide\n")
    old = f"{usage}\n\n[read]: guide.md\n"
    (tmp_path / "README.md").write_text(old)
    with pytest.raises(RepoCiteError, match="missing-reference:read"):
        validate_documents(tmp_path, {"README.md": old}, {"README.md": usage + "\n"})


def test_parentheses_and_spaces_in_destinations(tmp_path):
    for name in ("usage(v2).md", "quick start.md"):
        (tmp_path / name).write_text("# Usage\n")
    (tmp_path / "README.md").write_text("# Intro\n")
    new = "[Usage](usage(v2).md#usage) and [Start](<quick start.md#usage>)"
    validate_documents(tmp_path, {"README.md": "# Intro\n"}, {"README.md": new})


def test_code_examples_and_preexisting_broken_links_are_preserved(tmp_path):
    old = "# Intro\n[Old broken link](not-here.md)\n"
    (tmp_path / "README.md").write_text(old)
    new = old + "\n`[example](missing.md)`\n```md\n[another](missing.md)\n```\n"
    validate_documents(tmp_path, {"README.md": old}, {"README.md": new})


@pytest.mark.parametrize("link", ["#missing", "docs/usage.md#missing"])
def test_proposal_rejects_new_missing_anchor(frozen, proposal, link):
    proposal["doc_edits"][0]["new_text"] += f" [Details]({link})."
    path = frozen.artifact("draft.json")
    write_json(path, proposal)
    with pytest.raises(RepoCiteError, match="broken relative link"):
        verify_proposal(frozen, path)


def test_anchor_percent_encoding_and_custom_html_id(tmp_path):
    text = '# 使用方法\n<a id="quick-start"></a>\n'
    (tmp_path / "README.md").write_text(text)
    validate_documents(
        tmp_path,
        {"README.md": text},
        {
            "README.md": text
            + "[Chinese](#%E4%BD%BF%E7%94%A8%E6%96%B9%E6%B3%95) [Custom](#quick-start)"
        },
    )
