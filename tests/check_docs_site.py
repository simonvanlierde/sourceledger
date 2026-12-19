"""Check the generated pages after `just docs` builds the real site."""

import re
from html.parser import HTMLParser
from pathlib import Path

from docs_csp import script_hashes

SITE = "https://simonvanlierde.com/sourceledger/"
BLOB = "https://github.com/simonvanlierde/sourceledger/blob/main/"


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.title_tags = []
        self.meta = {}
        self.text = ""
        self.links = []
        self.in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if self.in_title:
            self.title_tags.append(tag)
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            self.meta[attributes.get("property") or attributes.get("name") or attributes.get("http-equiv")] = (
                attributes.get("content")
            )
        elif tag == "a":
            self.links.append(attributes.get("href"))

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        self.text += data


def check_page(path: Path, title: str):
    page = _Page()
    page.feed(path.read_text(encoding="utf-8"))
    assert page.title == title, (path, page.title)
    assert not page.title_tags, (path, page.title_tags)
    assert page.meta["og:title"] == title, (path, page.meta["og:title"])
    assert "may include unreleased features" in page.text, path
    assert "https://github.com/simonvanlierde/sourceledger/blob/main/CHANGELOG.md" in page.links, path
    assert all(text in page.meta["og:image:alt"] for text in ("419.31", "419.32", "SHA-256", "0 problems")), path
    html = path.read_text(encoding="utf-8")
    policy = page.meta["Content-Security-Policy"]
    scripts = next(directive for directive in policy.split(";") if directive.strip().startswith("script-src "))
    assert "'unsafe-inline'" not in scripts, path
    assert set(scripts.split()[2:]) == set(script_hashes(html)), path
    assert html.index('http-equiv="Content-Security-Policy"') < html.index("<script"), path
    assert "object-src 'none'" in page.meta["Content-Security-Policy"], path
    assert page.meta["og:image"].startswith("https://simonvanlierde.com/sourceledger/assets/og.png"), path
    assert (page.meta["og:image:width"], page.meta["og:image:height"]) == ("1200", "630"), path
    assert page.meta["og:description"], path
    assert page.meta["twitter:card"] == "summary_large_image", path


def check_readme_links(readme: Path, site: Path) -> None:
    """PyPI shows README.md as written, so a relative link there resolves against pypi.org and 404s."""
    for url in re.findall(r"\]\(([^)\s]+)\)", readme.read_text(encoding="utf-8")):
        assert url.startswith(("https://", "#")), f"README link must be absolute: {url}"
        target, _, anchor = url.partition("#")
        if target.startswith(SITE):
            page = site / (target.removeprefix(SITE) or "index.html")
            assert page.is_file(), url
            assert not anchor or f'id="{anchor}"' in page.read_text(encoding="utf-8"), url
        elif target.startswith(BLOB):
            assert Path(target.removeprefix(BLOB)).exists(), url


if __name__ == "__main__":
    check_readme_links(Path("README.md"), Path("_docs"))
    for name, title in (
        ("index", "sourceledger"),
        ("getting-started", "Follow a publisher revision - sourceledger"),
        ("api", "Python API - sourceledger"),
    ):
        check_page(Path("_docs") / f"{name}.html", title)
    # Source and template files in docs/ that are not reader pages stay out of the site and its search.
    for source in ("decisions/0000-template", "assets/fonts/index", "og-card"):
        assert not (Path("_docs") / f"{source}.html").exists(), source
        assert f"{source}.html" not in Path("_docs/sitemap.xml").read_text(encoding="utf-8"), source
    # Published URLs from the earlier site: each hand-written page in docs/ forwards to its new home.
    for old, new in (
        ("comparison", "where-it-fits"),
        ("readers", "recipes"),
        ("reports", "reference"),
        ("provenance-report", "reference"),
        ("releases", "secure-use"),
    ):
        redirect = (Path("_docs") / f"{old}.html").read_text(encoding="utf-8")
        assert f'url={new}.html"' in redirect, old
        assert (Path("_docs") / f"{new}.html").is_file(), new
    # The theme's string and constant colours fail 4.5:1 on the light code surface; dark keeps them.
    light = Path("docs/assets/brand.css").read_text(encoding="utf-8").split('[data-md-color-scheme="default"] {')[1]
    assert all(f"--md-code-hl-{token}-color:" in light.split("}")[0] for token in ("string", "constant"))
