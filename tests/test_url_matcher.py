import pytest

from repocite.core.url_matcher import (
    classify_url,
    github_topic_from_url,
    github_url_pattern,
    normalize_url,
    repo_id_from_url,
    surface_kind,
)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://GitHub.com/SampleCo/Atlas-Kit?utm_source=x#readme", "repo_home"),
        ("https://github.com/sampleco/atlas-kit.git", "repo_home"),
        ("https://github.com/sampleco/atlas-kit/blob/main/README.md", "repo_home"),
        ("https://raw.githubusercontent.com/sampleco/atlas-kit/main/README.md", "repo_home"),
        ("https://github.com/sampleco/atlas-kit/issues/1", "repo_related"),
        ("https://github.com/sampleco/atlas-kit/pull/2", "repo_related"),
        ("https://github.com/sampleco/atlas-kit/wiki", "repo_related"),
        ("https://github.com/sampleco/atlas-kit/discussions/4", "repo_related"),
        ("https://github.com/sampleco/atlas-kit/blob/main/docs/README.md", "repo_doc"),
        ("https://github.com/sampleco/atlas-kit/blob/main/README.zh-CN.md", "repo_doc"),
        ("https://github.com/sampleco/atlas-kit/blob/main/SKILL.md", "repo_doc"),
        ("https://github.com/sampleco/atlas-kit/blob/main/skills/audit/SKILL.md", "repo_doc"),
        ("https://github.com/sampleco/atlas-kit/blob/main/src/app.py", "repo_related"),
        ("https://github.com/other/atlas-kit", "external_repo"),
        ("https://github.com/sampleco/atlas-kit-extra", "external_repo"),
        ("https://github.com.evil.test/sampleco/atlas-kit", "third_party_mention"),
        ("https://example.com/posts/atlas-kit", "third_party_mention"),
        ("https://docs.example.com/guide/intro?ref=home", "official_docs"),
        ("https://docs.example.com/guidebook", "third_party_mention"),
        ("https://docs.example.com.evil.test/guide", "third_party_mention"),
    ],
)
def test_classification(url, kind):
    assert (
        classify_url(url, "sampleco/atlas-kit", "https://docs.example.com/guide").page_type == kind
    )


def test_docs_can_declare_repo_docs():
    assert (
        classify_url(
            "https://github.com/sampleco/atlas-kit/tree/main/docs/a",
            "sampleco/atlas-kit",
            "https://github.com/sampleco/atlas-kit/tree/main/docs",
        ).page_type
        == "official_docs"
    )


def test_tracking_and_encoded_paths():
    assert (
        normalize_url("http://WWW.Example.com/a/?utm_medium=x&ref=z&v=2#top")
        == "https://example.com/a?v=2"
    )
    assert repo_id_from_url("https://github.com/OWNER/REPO.GIT/") == "owner/repo"
    assert (
        classify_url("https://github.com/sampleco%2Fatlas-kit", "sampleco/atlas-kit").page_type
        == "repo_home"
    )


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/x",
        "javascript:alert(1)",
        "https://user:pw@github.com/a/b",
        "https://x:bad/a",
        "https://x/a/../b",
    ],
)
def test_invalid_url(url):
    assert normalize_url(url) is None


@pytest.mark.parametrize(
    "path",
    [
        "topics/source-citations",
        "orgs/community/discussions",
        "users/octocat/projects",
        "marketplace/actions/checkout",
        "settings/profile",
        "features/copilot",
        "collections/machine-learning",
        "sponsors/explore",
        "login/oauth/authorize",
    ],
)
def test_github_navigation_is_not_a_repository(path):
    url = f"https://github.com/{path}"
    assert repo_id_from_url(url) is None
    assert classify_url(url, "sampleco/atlas-kit").page_type != "external_repo"


@pytest.mark.parametrize("repo_id", ["topics-tools/cli", "organization/repo", "owner/topics"])
def test_navigation_words_do_not_reject_real_repo_boundaries(repo_id):
    assert repo_id_from_url(f"https://github.com/{repo_id}") == repo_id


def test_extra_sources_and_surface_helpers():
    match = classify_url(
        "https://pypi.org/project/atlas-kit/",
        "sampleco/atlas-kit",
        extra_sources=["https://pypi.org/project/atlas-kit"],
    )
    assert match is not None and match.page_type == "official_source"
    assert surface_kind("https://pypi.org/project/atlas-kit/") == "pypi"
    assert surface_kind("https://sampleco.github.io/atlas-kit/") == "github_pages"
    assert github_topic_from_url("https://github.com/topics/repo-audit?o=desc") == "repo-audit"
    assert github_url_pattern("https://github.com/topics/repo-audit") == "topic_page"
    assert (
        github_url_pattern("https://github.com/sampleco/atlas-kit/blob/main/skills/csv/SKILL.md")
        == "subpath_doc"
    )
    assert github_url_pattern("https://sampleco.github.io/atlas-kit/") == "github_pages"
