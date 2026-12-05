"""Unit tests for env-keys.py, the `.env` editor that never prints a value."""

import io

import pytest
from conftest import load_module

env = load_module("scripts/hooks/env-keys.py")

SAMPLE = "# webhook\nDISCORD_URL=https://secret/a\nexport TOKEN=abc\n\nOTHER=1\n"


# --- key_of / keys ---


def test_key_of_reads_plain_and_exported_assignments():
    assert env.key_of("A=1") == "A"
    assert env.key_of("  export B = 2") == "B"


def test_key_of_ignores_comments_blanks_and_junk():
    assert env.key_of("# A=1") is None
    assert env.key_of("") is None
    assert env.key_of("not an assignment") is None


def test_keys_lists_each_once_in_order():
    assert env.keys(SAMPLE + "OTHER=2\n") == ["DISCORD_URL", "TOKEN", "OTHER"]


# --- unset_keys ---


def test_unset_removes_every_line_for_the_key_and_keeps_the_rest():
    text, removed = env.unset_keys(SAMPLE + "DISCORD_URL=dup\n", ["DISCORD_URL"])
    assert "DISCORD_URL" not in text
    assert text == "# webhook\nexport TOKEN=abc\n\nOTHER=1\n"
    assert removed == ["DISCORD_URL"]


def test_unset_of_an_absent_key_changes_nothing():
    text, removed = env.unset_keys(SAMPLE, ["NOPE"])
    assert text == SAMPLE
    assert removed == []


def test_unset_keeps_crlf_endings():
    text, _ = env.unset_keys("A=1\r\nB=2\r\n", ["A"])
    assert text == "B=2\r\n"


# --- set_key ---


def test_set_replaces_in_place_and_keeps_export():
    text, replaced = env.set_key(SAMPLE, "TOKEN", "xyz")
    assert replaced
    assert "export TOKEN=xyz\n" in text
    assert text.index("TOKEN") < text.index("OTHER")


def test_set_appends_a_new_key():
    text, replaced = env.set_key("A=1", "B", "2")
    assert not replaced
    assert text == "A=1\nB=2\n"


def test_set_drops_later_duplicates():
    text, _ = env.set_key("A=1\nA=2\n", "A", "3")
    assert text == "A=3\n"


def test_set_keeps_crlf():
    text, _ = env.set_key("A=1\r\n", "B", "2")
    assert text == "A=1\r\nB=2\r\n"


def test_set_quotes_a_value_with_spaces_or_quotes():
    text, _ = env.set_key("", "A", 'a "b" c')
    assert text == 'A="a \\"b\\" c"\n'


def test_set_quotes_an_empty_value():
    assert env.set_key("", "A", "")[0] == 'A=""\n'


def test_set_refuses_a_bad_name_and_a_multiline_value():
    with pytest.raises(ValueError):
        env.set_key("", "1BAD", "x")
    with pytest.raises(ValueError):
        env.set_key("", "A", "x\ny")


# --- newline_of / quoted / stdin_value / parse_args ---


def test_newline_of_prefers_crlf_when_present():
    assert env.newline_of("A=1\r\nB=2\n") == "\r\n"
    assert env.newline_of("A=1\n") == "\n"
    assert env.newline_of("") == "\n"


def test_quoted_leaves_a_safe_value_bare_and_escapes_the_rest():
    assert env.quoted("https://x.io/a-b") == "https://x.io/a-b"
    assert env.quoted("a b") == '"a b"'
    assert env.quoted("a\\b") == '"a\\\\b"'


def test_stdin_value_takes_the_first_line_only():
    assert env.stdin_value(io.StringIO("v1\r\nv2\n")) == "v1"
    assert env.stdin_value(io.StringIO("")) == ""


def test_parse_args_defaults_to_dot_env_and_reads_each_verb():
    args = env.parse_args(["set", "K", "--from-env", "V"])
    assert (args.file, args.verb, args.name, args.from_env) == (".env", "set", "K", "V")
    assert env.parse_args(["--file", "x.env", "unset", "A", "B"]).names == ["A", "B"]
    with pytest.raises(SystemExit):
        env.parse_args([])


# --- main: no value ever reaches stdout ---


def test_main_list_prints_names_not_values(tmp_path, capsys):
    path = tmp_path / ".env"
    path.write_text(SAMPLE, encoding="utf-8")
    assert env.main(["--file", str(path), "list"]) == 0
    out = capsys.readouterr().out
    assert out.split() == ["DISCORD_URL", "TOKEN", "OTHER"]
    assert "secret" not in out


def test_main_unset_writes_and_reports(tmp_path, capsys):
    path = tmp_path / ".env"
    # The output names the file, whose tmp path holds random letters and digits, so
    # a short value like "s1" can appear there by chance: use one no path can hold.
    path.write_bytes(b"A=VALUE_OF_A_MUST_NOT_PRINT\r\nB=s2\r\n")
    assert env.main(["--file", str(path), "unset", "A", "Z"]) == 0
    assert path.read_bytes() == b"B=s2\r\n"
    out = capsys.readouterr().out
    assert "removed A" in out
    assert "absent  Z" in out
    assert "VALUE_OF_A_MUST_NOT_PRINT" not in out


def test_main_set_from_stdin_never_echoes(tmp_path, capsys):
    path = tmp_path / ".env"
    assert env.main(["--file", str(path), "set", "K"], stdin=io.StringIO("hunter2\n")) == 0
    assert path.read_text(encoding="utf-8") == "K=hunter2\n"
    assert "hunter2" not in capsys.readouterr().out


def test_main_set_from_env(tmp_path, monkeypatch, capsys):
    path = tmp_path / ".env"
    # A value no tmp_path can contain: pytest's random lowercase dir names once held "v1".
    monkeypatch.setenv("SRC_VALUE", "SECRETVALUE")
    assert env.main(["--file", str(path), "set", "K", "--from-env", "SRC_VALUE"]) == 0
    assert path.read_text(encoding="utf-8") == "K=SECRETVALUE\n"
    assert "SECRETVALUE" not in capsys.readouterr().out


def test_main_set_from_an_unset_variable_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SRC_VALUE", raising=False)
    path = tmp_path / ".env"
    assert env.main(["--file", str(path), "set", "K", "--from-env", "SRC_VALUE"]) == 1
    assert not path.exists()


def test_main_set_with_a_bad_name_fails(tmp_path, capsys):
    path = tmp_path / ".env"
    assert env.main(["--file", str(path), "set", "1X"], stdin=io.StringIO("v")) == 1
    assert "error" in capsys.readouterr().err
