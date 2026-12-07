from pathlib import Path

import pytest

from parsers.code_parser import should_skip_file


@pytest.mark.parametrize("path", [
    "/repos/o_r/scraper/tests/fixtures/page.html",
    "tests/fixtures/payload.json",
    "/repos/o_r/vendor-ish/Semantic-UI/test/fixtures/modal.html",
])
def test_test_fixtures_are_skipped(path):
    assert should_skip_file(Path(path))


@pytest.mark.parametrize("path", [
    "/repos/o_r/listings/tests/test_api.py",
    "/repos/o_r/app/fixtures/seed.json",      # Django data fixtures: not a test dir
    "/repos/o_r/tests/fixtures_helper.py",    # name prefix, not the directory
])
def test_neighbours_are_not_skipped(path):
    assert not should_skip_file(Path(path))


@pytest.mark.parametrize("path", [
    "/repos/kbhalerao_kaiycee/concepts/client-file-v9/Main.dc.html",
    "/repos/kbhalerao_kaiycee/concepts/sandbox/src/app.js",
    "concepts/onboarding/walkthrough.html",
    "/repos/kbhalerao_SoilAction/design/CabMaps.dc.html",
])
def test_design_mockups_are_skipped(path):
    assert should_skip_file(Path(path))


@pytest.mark.parametrize("path", [
    "/repos/o_r/design/tokens.css",
    "/repos/o_r/app/concepts.py",             # a module named concepts, not the directory
    "/repos/o_r/templates/main.html",
])
def test_mockup_neighbours_are_not_skipped(path):
    assert not should_skip_file(Path(path))


def test_smritiignore(tmp_path):
    from parsers.code_parser import ignored_by_repo
    repo = tmp_path / "owner_repo"
    (repo / "ct/deploy").mkdir(parents=True)
    (repo / ".smritiignore").write_text(
        "# deployed as one artifact\nct/deploy/extractor.py\ngenerated/\n*.snap\n")
    hit = lambda rel: ignored_by_repo(repo / rel, repos_root=tmp_path)
    assert hit("ct/deploy/extractor.py")
    assert hit("generated/a/b.py")
    assert hit("ui/x/view.snap")
    assert not hit("ct/deploy/other.py")
    assert not hit("ct/deploy/extractor.py.bak")
    assert not ignored_by_repo(tmp_path / "other_repo/ct/deploy/extractor.py", repos_root=tmp_path)
    assert not ignored_by_repo(Path("ct/deploy/extractor.py"), repos_root=tmp_path)
