from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cateye_custom_filter import filter_core as core
from cateye_custom_filter.plugin import CateyeCustomFilterConfig, create_plugin


def message(*parts, group="100", user="200", **fields):
    return {
        "message_info": {"group_info": {"group_id": group}, "user_info": {"user_id": user}},
        "raw_message": [part if isinstance(part, dict) else {"type": "text", "data": part} for part in parts],
        **fields,
    }


def config(**fields):
    return {
        "group_blacklist": ["100"],
        "user_blacklist": ["qq:200"],
        "types": {f"allow_{category}": True for category in core.ALL_CATEGORIES},
        "keyword_blacklist": ["广告"],
        "keyword_exact_blacklist": ["/签到"],
        "keyword_regex_blacklist": [r"^/查余量(?:\s+\d+)?$"],
        **fields,
    }


@pytest.mark.parametrize(("text", "match"), [
    ("看广告领积分", True),
    ("  /签到  ", True),
    ("提醒一下 /签到", False),
    ("/签到 123", False),
    ("/查余量 123", True),
    ("/查余量 abc", False),
    ("说明 /查余量 123", False),
])
def test_three_modes_coexist(text, match):
    assert core.should_intercept(message(text), config()) is match


def test_command_uses_only_its_raw_text_and_preserves_spacing():
    mention = {"type": "at", "data": {"target_user_id": "300"}}
    reply = {"type": "reply", "data": {"target_message_content": "广告 /签到"}}
    assert core.should_intercept(message(reply, mention, " /签到 "), config())
    assert core.should_intercept(message(mention, "/查余量", {"type": "text", "data": {"content": " "}}, "123"), config())
    assert not core.should_intercept(message(reply, mention, "收到", processed_plain_text="广告 /签到 收到"), config())
    assert not core.should_intercept(message(reply, mention), config())


def test_rules_keep_scope_time_switch_and_media_behavior(monkeypatch):
    assert not core.should_intercept(message("/签到", group="not-target"), config())
    assert not core.should_intercept(message("/签到", user="not-target"), config())
    assert not core.should_intercept(message("/签到", is_notify=True), config())
    assert not core.should_intercept(message("/签到", {"type": "image", "data": "image"}), config())
    assert not core.should_intercept(message("/签到"), config(allow_keyword=False))
    assert core.should_intercept(message("ordinary"), config(allow_keyword=False, types={"allow_text": False}))
    monkeypatch.setattr(core, "in_filter_window", lambda *args: False)
    assert not core.should_intercept(message("/查余量 123"), config())


def test_legacy_literal_rules_and_invalid_regexes():
    legacy = config(keyword_blacklist=["one\ntwo", "regex:^hello$"], keyword_exact_blacklist=[],
                    keyword_regex_blacklist=[])
    assert core.should_intercept(message("one", "two"), legacy)
    assert core.should_intercept(message("literal regex:^hello$"), legacy)
    broken = [r"[", r"^/查余量$"]
    assert core.invalid_keyword_regexes(broken) == ["["]
    assert core.should_intercept(message("/查余量"), config(keyword_regex_blacklist=broken))
    assert not core.should_intercept(message("ordinary"), config(keyword_regex_blacklist=broken))


def test_regex_timeout_allows_later_rules_and_the_type_gate(monkeypatch):
    compile_pattern = core._compile_keyword_regex

    class TimedOutRule:
        def search(self, text, *, timeout):
            assert 0 < timeout <= 0.01
            raise TimeoutError

    def resolve(pattern):
        return TimedOutRule() if pattern == "slow rule" else compile_pattern(pattern)

    monkeypatch.setattr(core, "_compile_keyword_regex", resolve)
    assert core.should_intercept(message("/查余量"), config(keyword_regex_blacklist=["slow rule", r"^/查余量$"]))
    reason = core.interception_reason(
        message("ordinary"), config(keyword_regex_blacklist=["slow rule"], types={"allow_text": False}),
    )
    assert reason == "类型=text"


@pytest.mark.asyncio
async def test_plugin_hook_and_archive_use_all_three_lists():
    plugin = create_plugin()
    plugin._ctx = SimpleNamespace(logger=Mock())
    plugin._plugin_config_instance = CateyeCustomFilterConfig.model_validate({
        "blacklist": {"group_blacklist": ["100"]},
        "types": {"keyword_blacklist": ["广告"], "keyword_exact_blacklist": ["/签到"],
                  "keyword_regex_blacklist": [r"^/查余量\s+\d+$"]},
    })
    assert (await plugin.hook_custom_filter(message=message("/查余量 123")))["action"] == "abort"
    assert (await plugin.hook_custom_filter(message=message("/查余量 abc")))["action"] == "continue"
    assert any("完整匹配" in line and "/签到" in line for line in plugin._describe_config())
    archive = core.build_archive_payload(plugin._build_filter_config(), config_version="1.0.6")
    assert archive["keywords"] == ["广告"]
    assert archive["exact_keywords"] == ["/签到"]
    assert archive["regex_keywords"] == [r"^/查余量\s+\d+$"]

def test_excessively_nested_regex_is_skipped():
    nested = "(" * 2000 + "a" + ")" * 2000
    assert core.invalid_keyword_regexes([nested]) == [nested]
    assert core.should_intercept(message("/查余量"), config(keyword_regex_blacklist=[nested, r"^/查余量$"]))
    assert not core.should_intercept(message("ordinary"), config(keyword_regex_blacklist=[nested]))


def test_cross_midnight_weekday_and_blacklist_scope():
    from datetime import datetime
    periods, weekdays, bad = core.build_schedule(["22:00-02:00"], [1])
    assert not bad
    assert core.in_filter_window(periods, weekdays, datetime(2026, 12, 21, 22, 0, tzinfo=core.TZ))
    assert core.in_filter_window(periods, weekdays, datetime(2026, 12, 22, 1, 59, tzinfo=core.TZ))
    assert not core.in_filter_window(periods, weekdays, datetime(2026, 12, 22, 2, 0, tzinfo=core.TZ))
    assert not core.in_filter_window(periods, weekdays, datetime(2026, 12, 22, 22, 0, tzinfo=core.TZ))
    assert core.is_targeted("100", "200", ["100"], ["all","qq:300"])
    assert core.is_targeted("", "300", ["100"], ["all","qq:300"])
    assert not core.is_targeted("", "200", ["100"], ["all","qq:300"])
    assert not core.is_targeted("", "", [], [])
