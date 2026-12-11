"""Tests for config module."""

from pathlib import Path

import os
import sys
import yaml
import pytest

from tex_mcp_web.shared import accounts
from tex_mcp_web.config import (
    Config,
    create_config,
    find_config,
    get_main_file,
    get_watch_dir,
    load_config,
)
from tests.links import symlink


class TestConfig:
    """Tests for Config dataclass."""

    def test_from_dict_defaults(self):
        """Test Config.from_dict with minimal data."""
        config = Config.from_dict({"main": "test.tex"})
        assert config.main == "test.tex"
        assert config.watch == ["*.tex", "*.bib"]
        assert config.ignore == []
        assert config.compiler == "auto"
        assert config.port == 8765

    def test_from_dict_full(self):
        """Test Config.from_dict with full data."""
        data = {
            "main": "document.tex",
            "watch": ["*.tex", "chapters/*.tex"],
            "ignore": ["*_old.tex"],
            "compiler": "xelatex",
            "port": 9000,
        }
        config = Config.from_dict(data)
        assert config.main == "document.tex"
        assert config.watch == ["*.tex", "chapters/*.tex"]
        assert config.ignore == ["*_old.tex"]
        assert config.compiler == "xelatex"
        assert config.port == 9000

    def test_to_dict(self):
        """Test Config.to_dict roundtrip."""
        original = {
            "main": "main.tex",
            "watch": ["*.tex"],
            "ignore": [],
            "compiler": "latexmk",
            "port": 8765,
        }
        config = Config.from_dict(original)
        result = config.to_dict()
        assert result == original

    def test_translation_names_a_language_and_optional_instructions(self):
        config = Config.from_dict({"main": "a.tex", "translation": {
            "language": "Korean", "instructions": "Keep cell names in English."}})
        assert config.translation_language == "Korean"
        assert config.translation_instructions == "Keep cell names in English."
        assert config.to_dict()["translation"] == {
            "language": "Korean", "instructions": "Keep cell names in English."}
        plain = Config.from_dict({"main": "a.tex"})
        assert plain.translation_language is None and "translation" not in plain.to_dict()

    def test_translation_command_is_a_command_line_or_a_list_of_its_words(self):
        def command(raw):
            return Config.from_dict({"main": "a.tex", "translation": {"language": "Korean", "command": raw}})

        line = command("llm-tool run --model 'mid size' -")
        assert line.translation_command == ["llm-tool", "run", "--model", "mid size", "-"]
        assert line.to_dict()["translation"] == {"language": "Korean",
                                                 "command": ["llm-tool", "run", "--model", "mid size", "-"]}
        assert command(["llm-tool", "--ask", "{prompt}"]).translation_command == ["llm-tool", "--ask", "{prompt}"]
        assert command("").translation_command is None and command([]).translation_command is None
        with pytest.raises(ValueError, match="translation.command needs translation.language"):
            Config.from_dict({"main": "a.tex", "translation": {"command": "llm-tool"}})
        with pytest.raises(ValueError, match="translation.command must be a command line"):
            command({"run": "llm-tool"})
        with pytest.raises(ValueError, match="translation.command: No closing quotation"):
            command("llm-tool 'open")

    def test_the_users_own_file_gives_the_command_a_paper_does_not_set(self):
        import re

        from tex_mcp_web import config as module

        user = module.user_config_file()
        paper = Config.from_dict({"main": "a.tex", "translation": {"language": "Korean"}})
        assert module.translation_command(paper) is None                      # no file
        user.parent.mkdir(parents=True)
        user.write_text("translation:\n  command: user-tool --model mid\n", encoding="utf-8")
        assert module.translation_command(paper) == ["user-tool", "--model", "mid"]
        own = Config.from_dict({"main": "a.tex", "translation": {"language": "Korean", "command": ["paper-tool"]}})
        assert module.translation_command(own) == ["paper-tool"]              # the paper's wins
        user.write_text("translation:\n  command: [user-tool, '{prompt}']\n", encoding="utf-8")
        assert module.translation_command(paper) == ["user-tool", "{prompt}"]  # needs no language there
        user.write_text("translation: user-tool\n", encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(user)) + ": translation must be a mapping"):
            module.translation_command(paper)
        user.write_text("translation: {command: 'user-tool\n", encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(user))):
            module.translation_command(paper)

    def test_the_command_that_runs_is_the_papers_else_the_chosen_model_else_the_users_command(self):
        """The paper's own translation.command runs when it sets one. Otherwise the user's own
        file decides: the entry of translation.models that translation.model names, and with no
        model chosen, translation.command there. Each entry is a name and a command line in
        the forms translation.command takes."""
        from tex_mcp_web import config as module

        user = module.user_config_file()
        user.parent.mkdir(parents=True)
        paper = Config.from_dict({"main": "a.tex", "translation": {"language": "Korean"}})
        user.write_text("translation:\n"
                        "  models:\n"
                        "    - name: mid\n"
                        "      command: llm-tool --model mid\n"
                        "    - name: small\n"
                        "      command: [llm-tool, --model, small]\n"
                        "  command: user-tool --model=mid\n", encoding="utf-8")
        assert module.translation_command(paper) == ["user-tool", "--model=mid"]
        assert module.translation_models() == ([{"name": "mid", "command": ["llm-tool", "--model", "mid"]},
                                                {"name": "small", "command": ["llm-tool", "--model", "small"]}], None)
        user.write_text("translation:\n  model: small\n" + user.read_text(encoding="utf-8").split("\n", 1)[1],
                        encoding="utf-8")
        assert module.translation_command(paper) == ["llm-tool", "--model", "small"]
        assert module.translation_models()[1] == "small"
        own = Config.from_dict({"main": "a.tex", "translation": {"language": "Korean", "command": ["paper-tool"]}})
        assert module.translation_command(own) == ["paper-tool"]

    def test_a_model_that_names_no_entry_or_an_entry_that_is_not_one_is_said_in_one_sentence(self):
        """A translation.model that names no entry stops translation with a sentence that says
        so, rather than another command running in its place, and so does an entry without a
        name or a command line, or two entries of one name."""
        import re

        from tex_mcp_web import config as module

        user = module.user_config_file()
        user.parent.mkdir(parents=True)
        paper = Config.from_dict({"main": "a.tex", "translation": {"language": "Korean"}})
        entries = "  models:\n    - name: mid\n      command: llm-tool --model mid\n"
        user.write_text("translation:\n  model: large\n" + entries + "  command: user-tool\n", encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(f"{user}: translation.model is large, "
                                                       "which is not the name of an entry in translation.models")):
            module.translation_command(paper)
        broken = {
            "  models:\n    - name: mid\n": "translation.models: mid has no command",
            "  models:\n    - command: llm-tool\n": "translation.models: entry 1 has no name",
            "  models:\n    - llm-tool --model mid\n": "translation.models: entry 1 has no name",
            entries + "    - name: mid\n      command: other-tool\n": "translation.models: two entries are named mid",
            "  models: llm-tool\n": "translation.models must be a list of entries, each a name and a command",
            "  models:\n    - name: mid\n      command: {run: llm-tool}\n":
                "translation.models: the command of mid must be a command line",
        }
        for text, said in broken.items():
            user.write_text("translation:\n" + text, encoding="utf-8")
            with pytest.raises(ValueError, match=re.escape(f"{user}: {said}")):
                module.translation_command(paper)
            with pytest.raises(ValueError, match=re.escape(f"{user}: {said}")):
                module.translation_models()

    def test_translation_must_be_a_mapping_with_a_language(self):
        with pytest.raises(ValueError):
            Config.from_dict({"main": "a.tex", "translation": "Korean"})
        with pytest.raises(ValueError):
            Config.from_dict({"main": "a.tex", "translation": {"instructions": "x"}})

    def test_default_compiler_is_auto(self):
        """Test that default compiler is 'auto'."""
        config = Config(main="test.tex")
        assert config.compiler == "auto"

    def test_default_watch_follows_the_paper_s_own_source(self):
        """A LaTeX paper watches LaTeX. The notes and summaries that live beside one are
        not its source, and listing them as editable only gets in the reviewer's way. A
        paper written in another format still watches what it is written in."""
        assert Config.from_dict({"main": "test.tex"}).watch == ["*.tex", "*.bib"]
        assert Config.from_dict({"main": "paper.md"}).watch == ["*.tex", "*.bib", "*.md"]
        assert Config.from_dict({"main": "notes.txt"}).watch == ["*.tex", "*.bib", "*.txt"]

    def test_default_watch_includes_bib(self):
        """Test that default watch patterns include .bib files."""
        config = Config(main="test.tex")
        assert "*.bib" in config.watch

class TestFindConfig:
    """Tests for find_config function."""

    def test_find_in_current_dir(self, tmp_path):
        """Test finding config in current directory."""
        config_path = tmp_path / ".tex-mcp-web.yaml"
        config_path.write_text("main: test.tex\n", encoding="utf-8", newline="")

        result = find_config(tmp_path)
        assert result == config_path

    def test_find_in_parent_dir(self, tmp_path):
        """Test finding config in parent directory."""
        config_path = tmp_path / ".tex-mcp-web.yaml"
        config_path.write_text("main: test.tex\n", encoding="utf-8", newline="")

        subdir = tmp_path / "subdir"
        subdir.mkdir()

        result = find_config(subdir)
        assert result == config_path

    def test_not_found(self, tmp_path):
        """Test when no config exists."""
        result = find_config(tmp_path)
        assert result is None


class TestLoadConfig:
    """Tests for load_config function."""

    def test_load_existing_config(self, tmp_path):
        """Test loading existing config file."""
        config_path = tmp_path / ".tex-mcp-web.yaml"
        config_path.write_text(
            yaml.dump(
                {
                    "main": "thesis.tex",
                    "compiler": "lualatex",
                    "port": 9999,
                }
            )
        , encoding="utf-8", newline="")

        config = load_config(config_path)
        assert config.main == "thesis.tex"
        assert config.compiler == "lualatex"
        assert config.port == 9999
        assert config.config_path == config_path

    def test_load_with_cli_override(self, tmp_path):
        """Test CLI argument overrides config file."""
        config_path = tmp_path / ".tex-mcp-web.yaml"
        config_path.write_text(yaml.dump({"main": "config.tex"}), encoding="utf-8", newline="")

        config = load_config(config_path, main_file="cli.tex")
        assert config.main == "cli.tex"

    def test_load_missing_config(self, tmp_path, monkeypatch):
        """Test loading when no config exists."""
        monkeypatch.chdir(tmp_path)
        config = load_config()
        assert config.main == "main.tex"
        assert config.config_path is None


class TestCreateConfig:
    """Tests for create_config function."""

    def test_create_default(self, tmp_path):
        """Test creating config with defaults."""
        output_path = tmp_path / ".tex-mcp-web.yaml"
        result = create_config(output_path=output_path)

        assert result == output_path
        assert output_path.exists()

        with open(output_path) as f:
            data = yaml.safe_load(f)

        assert data["main"] == "main.tex"
        assert data["watch"] == ["*.tex", "*.bib"]
        assert "*.bib" in data["watch"]
        assert "**/*.tex" not in data["watch"]
        assert data["compiler"] == "auto"
        assert data["port"] == 8765
        assert "guideline" not in data

    def test_create_custom(self, tmp_path):
        """Test creating config with custom values."""
        output_path = tmp_path / ".tex-mcp-web.yaml"
        create_config(
            main="thesis.tex",
            watch=["*.tex", "chapters/**/*.tex"],
            ignore=["old/*"],
            compiler="xelatex",
            port=9000,
            output_path=output_path,
        )

        with open(output_path) as f:
            data = yaml.safe_load(f)

        assert data["main"] == "thesis.tex"
        assert data["watch"] == ["*.tex", "chapters/**/*.tex"]
        assert data["ignore"] == ["old/*"]
        assert data["compiler"] == "xelatex"
        assert data["port"] == 9000


class TestHelperFunctions:
    """Tests for helper functions."""

    def test_get_watch_dir_with_config_path(self, tmp_path):
        """Test get_watch_dir with config_path set."""
        config = Config(main="test.tex", config_path=tmp_path / ".tex-mcp-web.yaml")
        assert get_watch_dir(config) == tmp_path

    def test_get_watch_dir_with_relative_dir(self, tmp_path):
        paper = tmp_path / "paper"
        paper.mkdir()
        config = Config(main="test.tex", dir="../paper",
                        config_path=tmp_path / "project" / ".tex-mcp-web.yaml")
        assert get_watch_dir(config) == paper
        assert get_main_file(config) == paper / "test.tex"

    def test_get_watch_dir_with_absolute_dir(self, tmp_path):
        config = Config(main="test.tex", dir=str(tmp_path / "paper"),
                        config_path=tmp_path / "project" / ".tex-mcp-web.yaml")
        assert get_watch_dir(config) == tmp_path / "paper"

    def test_dir_roundtrip(self):
        config = Config.from_dict({"main": "main.tex", "dir": "../paper"})
        assert config.dir == "../paper"
        assert config.to_dict()["dir"] == "../paper"
        assert "dir" not in Config.from_dict({"main": "main.tex"}).to_dict()

    def test_get_watch_dir_without_config_path(self):
        """Test get_watch_dir without config_path."""
        config = Config(main="test.tex")
        assert get_watch_dir(config) == Path.cwd()

    def test_the_update_check_is_on_unless_the_config_turns_it_off(self):
        assert Config.from_dict({"main": "main.tex"}).update_check is True
        assert "update_check" not in Config.from_dict({"main": "main.tex"}).to_dict()
        off = Config.from_dict({"main": "main.tex", "update_check": False})
        assert off.update_check is False and off.to_dict()["update_check"] is False
        with pytest.raises(ValueError, match="update_check must be true or false"):
            Config.from_dict({"main": "main.tex", "update_check": "no"})

    def test_get_main_file(self, tmp_path):
        """Test get_main_file returns absolute path."""
        config = Config(main="document.tex", config_path=tmp_path / ".tex-mcp-web.yaml")
        result = get_main_file(config)
        assert result == tmp_path / "document.tex"


class TestGuidelines:
    """The guideline the agent reads, by its folder's name in the user's guidelines folder,
    and one that extends another is read after it."""

    def test_no_guideline_is_installed(self, tmp_path, monkeypatch):
        from tex_mcp_web.config import get_guideline_files, list_guidelines

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home"))
        assert list_guidelines() == {"dir": str(tmp_path / "home" / "tex-mcp-web" / "guidelines"),
                                     "entries": None, "incomplete": []}
        assert get_guideline_files(Config(main="main.tex")) == []

    def test_a_guideline_that_extends_another_is_read_after_it(self, tmp_path, monkeypatch):
        from tex_mcp_web.config import get_guideline_files, list_guidelines

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home"))
        base = tmp_path / "home" / "tex-mcp-web" / "guidelines" / "plain-writing"
        base.mkdir(parents=True)
        (base / "GUIDELINE.md").write_text("# Plain writing\n", encoding="utf-8", newline="")
        mine = base.parent / "my-field"
        mine.mkdir()
        (mine / "GUIDELINE.md").write_text("---\nextends: plain-writing\n---\n# My field\n", encoding="utf-8", newline="")
        (mine.parent / "empty").mkdir()
        files = get_guideline_files(Config(main="main.tex", guideline="my-field"))
        assert [path.parent.name for path in files] == ["plain-writing", "my-field"]
        listed = list_guidelines()
        assert listed["entries"] == ["empty", "my-field", "plain-writing"] and listed["incomplete"] == ["empty"]
        (mine / "GUIDELINE.md").write_text("---\nextends: my-field\n---\n", encoding="utf-8", newline="")
        with pytest.raises(ValueError, match="extends itself"):
            get_guideline_files(Config(main="main.tex", guideline="my-field"))
        with pytest.raises(FileNotFoundError):
            get_guideline_files(Config(main="main.tex", guideline="nowhere"))

    def test_a_guideline_may_be_a_claude_skill(self, tmp_path, monkeypatch):
        """A skill's SKILL.md, linked in as a guideline, opens with its name and description;
        those keys are left alone, and extends still names the one it adds to."""
        from tex_mcp_web.config import get_guideline_files

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home"))
        skill = tmp_path / "skills" / "paper-writing"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: paper-writing\ndescription: Write papers.\n---\n# Rules\n",
                                        encoding="utf-8", newline="")
        mine = tmp_path / "home" / "tex-mcp-web" / "guidelines" / "paper-writing"
        mine.mkdir(parents=True)
        symlink(mine / "GUIDELINE.md", skill / "SKILL.md")
        files = get_guideline_files(Config(main="main.tex", guideline="paper-writing"))
        assert [path.parent.name for path in files] == ["paper-writing"]
        (mine / "GUIDELINE.md").unlink()
        (mine / "GUIDELINE.md").write_text("---\n- a list\n---\n", encoding="utf-8", newline="")
        with pytest.raises(ValueError, match="keys and values"):
            get_guideline_files(Config(main="main.tex", guideline="paper-writing"))

    def test_a_guideline_name_is_a_folder_name(self, tmp_path):
        config = tmp_path / ".tex-mcp-web.yaml"
        config.write_text("main: main.tex\nguideline: ../elsewhere\n", encoding="utf-8", newline="")
        with pytest.raises(ValueError, match="guideline must name a folder"):
            load_config(config)
        config.write_text("main: main.tex\nguideline: my-field\n", encoding="utf-8", newline="")
        assert load_config(config).to_dict()["guideline"] == "my-field"


def test_a_windows_path_in_the_translation_command_stays_whole():
    """On Windows a backslash is part of a path. The command line is split there without
    reading it as an escape, and quotes around a word with a space are taken off."""
    from tex_mcp_web.config import _command

    line = 'C:\\Users\\me\\.local\\bin\\tool.exe -p --model small'
    assert _command(line, windows=True) == ['C:\\Users\\me\\.local\\bin\\tool.exe', "-p", "--model", "small"]
    assert _command('"C:\\Program Files\\Tool\\tool.exe" run --flag "two words"', windows=True) \
        == ['C:\\Program Files\\Tool\\tool.exe', "run", "--flag", "two words"]
    assert _command("C:/Users/me/tool.exe -p", windows=True) == ["C:/Users/me/tool.exe", "-p"]
    # Elsewhere the line is split as a POSIX shell splits it.
    assert _command("/usr/bin/tool -p 'two words' a\\ b", windows=False) == ["/usr/bin/tool", "-p", "two words", "a b"]



def test_agents_names_the_agents_the_bell_can_call_beside_the_session_listening():
    """Each agent under agents has the client names that wait in its lane, its own name when
    none are given, and the models and efforts a press picks from."""
    config = Config.from_dict({"main": "main.tex", "agents": {"second": None, "third": {
        "clients": ["third", "other"], "models": ["small-1.5", "large"], "efforts": ["low", "high"]}}})
    assert config.agents == {"second": {"clients": ["second"], "models": [], "efforts": []},
                             "third": {"clients": ["third", "other"], "models": ["small-1.5", "large"], "efforts": ["low", "high"]}}
    assert config.to_dict()["agents"] == config.agents
    assert Config.from_dict({"main": "main.tex"}).agents == {}
    assert "agents" not in Config.from_dict({"main": "main.tex"}).to_dict()
    for wrong in (["second"], {"Second One": None}, {"second": {"model": ["a"]}}, {"second": {"models": "a"}},
                  {"second": {"models": ["rm -rf"]}}, {"second": {"clients": []}}):
        with pytest.raises(ValueError, match="agents must be names"):
            Config.from_dict({"main": "main.tex", "agents": wrong})


class TestShare:
    """share names the accounts on this machine the page is shared with."""

    me = accounts.name_of(accounts.owner())


    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")
    def test_a_shared_page_has_no_overleaf(self):
        me = accounts.name_of(accounts.owner())
        link = "https://www.overleaf.com/project/0123456789abcdef01234567"
        config = Config.from_dict({"main": "main.tex", "share": [me], "overleaf": link,
                                   "overleaf_sync": True, "overleaf_picked": True})
        assert (config.overleaf, config.overleaf_sync, config.overleaf_picked) == (None, False, False)
        assert Config.from_dict({"main": "main.tex", "overleaf": link}).overleaf == link

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")
    def test_share_lists_accounts(self):
        config = Config.from_dict({"main": "main.tex", "share": [self.me]})
        assert config.share == [self.me]
        assert config.shared_uids() == frozenset({os.getuid()})
        assert config.to_dict()["share"] == [self.me]

    def test_share_absent_is_none(self):
        config = Config.from_dict({"main": "main.tex"})
        assert config.share is None and config.shared_uids() is None
        assert "share" not in config.to_dict()

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")
    def test_an_empty_share_is_kept(self):
        config = Config.from_dict({"main": "main.tex", "share": []})
        assert config.shared_uids() == frozenset() and config.to_dict()["share"] == []

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")
    def test_share_rejects_an_unknown_account(self):
        with pytest.raises(ValueError, match="no-such-account-here"):
            Config.from_dict({"main": "main.tex", "share": ["no-such-account-here"]})

    @pytest.mark.parametrize("raw", [{"ghpark": "Gwanho"}, 3, "ghpark", [3]])
    def test_share_is_a_list_of_account_names(self, raw):
        with pytest.raises(ValueError, match="share"):
            Config.from_dict({"main": "main.tex", "share": raw})

    def test_share_needs_linux(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        with pytest.raises(ValueError, match="sharing needs Linux"):
            Config.from_dict({"main": "main.tex", "share": [self.me]})
