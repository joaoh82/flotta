"""What an embed may be set to (FLOTTA-288, `flotta.embed.config`)."""

from __future__ import annotations

import pytest

from flotta.embed.config import (
    InvalidEmbed,
    checked_caps,
    checked_changes,
    checked_origins,
    checked_visitor_id,
    clip_page_url,
    effective_caps,
    is_public_key,
    new_public_key,
    normalise_origin,
    resolve_retention_days,
)


@pytest.mark.parametrize(
    ("raw", "origin"),
    [
        ("https://www.example.com", "https://www.example.com"),
        ("HTTPS://WWW.Example.com/", "https://www.example.com"),
        ("https://www.example.com:443", "https://www.example.com"),
        ("https://shop.example.co.uk:8443", "https://shop.example.co.uk:8443"),
        ("http://localhost:3000", "http://localhost:3000"),
        ("http://127.0.0.1", "http://127.0.0.1"),
        ("https://localhost", "https://localhost"),
    ],
)
def test_a_site_is_its_scheme_host_and_port(raw, origin):
    assert normalise_origin(raw) == origin


@pytest.mark.parametrize(
    "raw",
    [
        "http://www.example.com",  # plain http off localhost
        "https://*.example.com",  # no wildcards
        "*",
        "https://www.example.com/shop",  # a path
        "https://www.example.com?x=1",
        "https://user:pw@www.example.com",
        "ftp://www.example.com",
        "www.example.com",  # no scheme
        "https://",
        "https://intranet",  # not a public host name
        "https://exa mple.com",
        "",
        None,
        42,
        "https://www.example.com:99999",
    ],
)
def test_anything_else_is_refused_with_a_reason(raw):
    with pytest.raises(InvalidEmbed):
        normalise_origin(raw)


def test_a_list_of_sites_has_no_repeats_and_at_most_twenty():
    assert checked_origins(["https://a.example", "https://A.example/", "https://b.example"]) == [
        "https://a.example",
        "https://b.example",
    ]
    with pytest.raises(InvalidEmbed, match="at most 20"):
        checked_origins([f"https://s{i}.example" for i in range(21)])
    with pytest.raises(InvalidEmbed):
        checked_origins("https://a.example")


def test_settings_are_checked_and_only_the_ones_sent_change():
    assert checked_changes({"title": "  Help  ", "accent": "#1F6FEB", "position": "left"}) == {
        "title": "Help",
        "accent": "#1f6feb",
        "position": "left",
    }
    assert checked_changes({"starters": ["a", " ", "b"]}) == {"starters": ["a", "b"]}
    assert checked_changes({"greeting": None}) == {"greeting": ""}
    for bad in (
        {"starters": ["1", "2", "3", "4", "5"]},
        {"starters": ["x" * 141]},
        {"accent": "red"},
        {"position": "top"},
        {"badge": "no"},
        {"enabled": 1},
        {"title": "x" * 61},
        {"model_override": "gpt"},
        {"key": "fle_x"},
        [],
    ):
        with pytest.raises(InvalidEmbed):
            checked_changes(bad)


def test_a_visitor_id_is_checked_for_shape_only():
    assert checked_visitor_id("v_0123456789abcdef") == "v_0123456789abcdef"
    for bad in ("short", "x" * 65, "has space 0123456789", None, 7):
        with pytest.raises(InvalidEmbed):
            checked_visitor_id(bad)


def test_a_page_address_is_clipped():
    assert len(clip_page_url("https://a.example/" + "x" * 900)) == 500
    assert clip_page_url(None) == ""


def test_a_public_key_is_128_random_bits_with_a_prefix():
    key = new_public_key()
    assert key.startswith("fle_") and len(key) == 4 + 32
    assert is_public_key(key)
    assert key != new_public_key()
    assert not is_public_key("fle_short")


def test_caps_are_whole_numbers_or_null_and_badge_locked_a_flag():
    assert checked_caps({"daily_turns": 300, "badge_locked": True, "kb_chunks": None}) == {
        "daily_turns": 300,
        "badge_locked": True,
        "kb_chunks": None,
    }
    for bad in (
        {"daily_turns": -1},
        {"daily_turns": True},
        {"badge_locked": 1},
        {"actions": -3},
        {"voice_minutes": 3},
    ):
        with pytest.raises(InvalidEmbed):
            checked_caps(bad)


def test_effective_caps_fall_back_to_the_environment_then_the_defaults():
    env = {"FLOTTA_EMBED_DAILY_TURNS": "50", "FLOTTA_EMBED_VISITOR_TURNS_HOUR": "5"}
    caps = effective_caps(None, env)
    assert (caps["daily_turns"], caps["visitor_turns_hour"], caps["badge_locked"]) == (50, 5, False)
    caps = effective_caps('{"daily_turns": 300}', env)
    assert caps["daily_turns"] == 300
    assert effective_caps("not json", {})["daily_turns"] == 1000


def test_retention_never_drops_to_nothing_on_a_typo():
    assert resolve_retention_days({}) == 90
    assert resolve_retention_days({"FLOTTA_EMBED_RETENTION_DAYS": "30"}) == 30
    for bad in ("0", "-5", "soon", "inf"):
        assert resolve_retention_days({"FLOTTA_EMBED_RETENTION_DAYS": bad}) == 90
