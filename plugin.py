"""麦麦不要再看那个了！ — MaiBot 插件入口。

按黑名单（群 + 用户）+ 每日时间段 + 每周时间，精准拦截指定群/用户的消息，
不让它们入库、不入站（通过 ``chat.receive.before_process`` 的 ``abort`` 终止消息处理链）。

判定流程（全部满足才拦截）：
1. 群 / 用户黑名单交集命中（仅黑名单；配置了哪些维度就必须同时命中哪些维度，
   如同时配置群+用户 = 仅过滤该群内该用户的消息；名单为空 = 不限制该维度）；
2. 当前北京时间（UTC+8）处于配置的「要过滤的时间」窗口（每日时间段 + 每周星期，参考峰谷模型切换插件）；
3. 关键词屏蔽：`types.allow_keyword` 开启且 `types.keyword_blacklist` 非空时，
   纯文本消息文本包含任一配置关键词 → 直接拦截（可配置多个关键词；图片/表情包/
   合并转发不参与匹配）。本项**独立于其它类型开关**——文字开关「关」只是整体拦截
   全部文字消息，与关键词列表无关；
4. 消息包含至少一个可分类类型，且包含的任一类型开关为「关闭」（拦截）→ 整体拦截。

消息类型开关（开启=不拦截，关闭=拦截）：
- 戳一戳（开）     poke   —— 默认开启（不拦截）
- 表情包（开）     emoji  —— 默认开启（不拦截）
- 合并转发的信息   forward—— 默认关闭（拦截）
- 包含图片的信息   image  —— 默认关闭（拦截，区别于表情包）
- 文字信息（开）   text   —— 默认开启（不拦截）
- 关键词屏蔽（开） keyword—— 默认开启（总开关）；关键词列表默认空（不启用）

归档功能（多版过滤规则）：
- 配置开头（紧跟在 config_version 后）新增 ``archive_file_name``（仅支持英文，默认空）
  与 ``archive_enabled``（默认关闭）；
- 开启 archive_enabled 并保存（设为 true 并保存修改）后，自动把当前过滤配置转成 JSON
  放进插件数据文件夹（data/plugins/github.cateye.custom-filter/archive/）：
  - 填写了有效的 archive_file_name → 用该名称归档；
  - 未填或填入内容无效 → 用时间戳兜底命名（filter_YYYYmmdd_HHMMSS.json）；
  - 配置内容与上次归档一致时跳过（内容哈希去重）；同名文件追加序号后缀，不覆盖。
- 插件只负责归档，**不写回/不重置 config.toml**（config.toml 由 Runner 生成与维护，
  插件不自行落盘，避免与 WebUI 保存、热重载竞争）；需要恢复默认时请在 WebUI 手动清空；
- 即使已经配置好的文件没有使用开关进行归档（即还可以在 WebUI 中修改），也生效。
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from typing import Any, ClassVar, Dict, Iterable, List, Mapping, Optional, Tuple

from maibot_sdk import (
    CONFIG_RELOAD_SCOPE_SELF,
    Command,
    Field,
    HookHandler,
    MaiBotPlugin,
    PluginConfigBase,
)
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

from .admin_util import collect_admins, plain_id  # 管理员判定统一模块（来源：cateye_common）
from .filter_core import (
    ALL_CATEGORIES,
    KEYWORD_MODES,
    TZ,
    build_schedule,
    build_archive_payload,
    extract_ids,
    in_filter_window,
    interception_reason,
    invalid_keyword_regexes,
    is_targeted,
    normalize_keywords,
    sanitize_archive_filename,
)

# ==================== 常量 ====================

# 配置版本：与 _manifest.json 的 version 保持同步。
# 1.0.0：初始版本。1.0.2：黑名单改为交集过滤（同时配置群+用户时仅过滤该群内该用户）。
# 1.0.3：为全部配置项补充用户友好的中文注释与说明（悬停提示）。
# 1.0.4：新增关键词屏蔽（types.keyword_blacklist，仅纯文本消息）；配置项补充英文翻译（en_US）。
# 1.0.5：兼容性声明修正——配置分组补 __ui_i18n__ 英文翻译、字段 i18n 补规范 en 键、
#        manifest supported_locales 补 en、sdk.min_version 修正为 2.8.0；过滤逻辑不变。
# 1.0.6：黑名单混填 all+具体用户改并集语义；归档内容哈希去重、同名不覆盖；跨天时段
#        以开始时间归属当日；/过滤状态 限管理员（plugin.admins）；Hook 显式 timeout_ms
#        并缓存时段解析；manifest plugin_type 改 extension。
SUPPORTED_CONFIG_VERSION = "1.0.7"

# 默认过滤时间：全天（periods 空） + 每天（weekdays 空）
DEFAULT_FILTER_PERIODS: List[str] = []
DEFAULT_FILTER_WEEKDAYS: List[int] = []

# 默认类型开关：戳一戳/表情包/文字信息 开（不拦截）；合并转发/图片 关（拦截）
DEFAULT_ALLOW_POKE = True
DEFAULT_ALLOW_EMOJI = True
DEFAULT_ALLOW_FORWARD = False
DEFAULT_ALLOW_IMAGE = False
DEFAULT_ALLOW_TEXT = True
DEFAULT_ALLOW_KEYWORD = True

# 归档 JSON 存放子目录（位于 ctx.paths.data_dir 下）
ARCHIVE_DIR_NAME = "archive"


# ==================== 配置 i18n 辅助 ====================


def _schema_i18n(*, label_en: str, hint_en: str | None = None) -> dict[str, dict[str, str]]:
    """构造 WebUI 配置项英文翻译（保留外层中文字段兼容默认 locale zh-CN）。

    同时提供两种 locale 键名：``en``（1.3.0 开发文档 §5.1 的规范写法，
    ``i18n[locale]`` 按界面语言命中）与 ``en_US``（部分旧版 WebUI / 官方
    适配器使用的下划线命名），保证任一命名约定下英文翻译都能生效。
    每个 locale 下含 ``label`` 与可选 ``hint``。
    """
    entry: dict[str, str] = {"label": label_en}
    if hint_en is not None:
        entry["hint"] = hint_en
    return {"en": dict(entry), "en_US": dict(entry)}


# 分组级英文翻译（__ui_i18n__，规范见开发文档 §5.1：分组必须带 __ui_label__ + __ui_i18n__）
def _ui_i18n(*, title_en: str, description_en: str) -> dict[str, dict[str, str]]:
    entry: dict[str, dict[str, str]] = {
        "en": {"title": title_en, "description": description_en}
    }
    return entry


# ==================== 配置模型 ====================


class BlacklistSectionConfig(PluginConfigBase):
    """群/用户黑名单（仅黑名单，用于过滤信息）。"""

    __ui_label__ = "群/用户黑名单"
    __ui_icon__ = "block"
    __ui_order__ = 1
    __ui_i18n__: ClassVar[Dict[str, Dict[str, str]]] = _ui_i18n(
        title_en="Group / User Blacklist",
        description_en="Blacklist filtering by group and/or user IDs.",
    )

    group_blacklist: list[str] = Field(
        default_factory=list,
        description="群黑名单（填群号；仅黑名单。与用户黑名单同时配置时为交集：仅过滤该群内的黑名单用户；单独配置 = 整群过滤。留空 = 不按群过滤）",
        json_schema_extra={
            "label": "群黑名单",
            "hint": "要过滤的群号，每行一个",
            "i18n": _schema_i18n(
                label_en="Group blacklist",
                hint_en="Group IDs to filter, one per line.",
            ),
        },
    )
    user_blacklist: list[str] = Field(
        default_factory=list,
        description="用户黑名单（填用户ID 或 平台:用户ID，如 \"123456789\" 或 \"qq:123456789\"；仅黑名单。与群黑名单同时配置时为交集：仅过滤黑名单群内该用户的消息；单独配置 = 过滤该用户的所有消息（含私聊）。可填 all（大小写不敏感，也支持 \"qq:all\"）表示群黑名单中所配置的群的群内所有成员，需配合群黑名单使用。可与具体用户 ID 混填：混填时取并集——all 命中（群维度）或具体用户命中（该用户所有消息）任一即拦截。留空 = 不按用户过滤）",
        json_schema_extra={
            "label": "用户黑名单",
            "hint": "要过滤的用户，每行一个",
            "i18n": _schema_i18n(
                label_en="User blacklist",
                hint_en="Users to filter, one per line.",
            ),
        },
    )


class ScheduleSectionConfig(PluginConfigBase):
    """过滤时间窗口（schedule 配置节）：限定每日时段与每周星期的过滤生效范围。"""

    __ui_label__ = "过滤时间"
    __ui_icon__ = "schedule"
    __ui_order__ = 2
    __ui_i18n__: ClassVar[Dict[str, Dict[str, str]]] = _ui_i18n(
        title_en="Filter Schedule",
        description_en="Limit filtering to daily time windows and weekdays.",
    )

    filter_periods: list[str] = Field(
        default_factory=lambda: list(DEFAULT_FILTER_PERIODS),
        description="每日要过滤的时间段（北京时间 HH:MM-HH:MM，支持跨天如 \"22:00-02:00\"；跨天时段以开始时间归属当日，如「周一 22:00-02:00」覆盖周一 22:00 至周二 02:00；例：\"09:00-12:00\"。留空 = 全天）",
        json_schema_extra={
            "label": "每日过滤时间段",
            "hint": "每日过滤时段，留空全天",
            "i18n": _schema_i18n(
                label_en="Daily filter periods",
                hint_en="Daily filter windows, leave empty for all day.",
            ),
        },
    )
    filter_weekdays: list[int] = Field(
        default_factory=lambda: list(DEFAULT_FILTER_WEEKDAYS),
        description="每周要过滤的星期（1=周一 ... 7=周日；如 [1,2,3,4,5] 表示仅工作日。留空 = 每天）",
        json_schema_extra={
            "label": "每周过滤星期",
            "hint": "每周过滤星期，留空每天",
            "i18n": _schema_i18n(
                label_en="Weekly filter weekdays",
                hint_en="Weekdays to filter, leave empty for every day.",
            ),
        },
    )


class TypeSwitchSectionConfig(PluginConfigBase):
    """消息类型开关：开启 = 不拦截（放行入库入站）；关闭 = 拦截。

    末尾两项为「关键词屏蔽」：``allow_keyword`` 是总开关（开 = 生效，关 = 一律不按
    关键词拦截），``keyword_blacklist`` 是关键词列表。关键词规则**独立于其它类型
    开关**：``allow_text`` 关闭只是整体拦截全部文字消息，与关键词列表无关。
    """

    __ui_label__ = "消息类型开关"
    __ui_icon__ = "toggle_on"
    __ui_order__ = 3
    __ui_i18n__: ClassVar[Dict[str, Dict[str, str]]] = _ui_i18n(
        title_en="Message Type Switches",
        description_en="Per-type blocking switches and keyword blocking.",
    )

    allow_poke: bool = Field(
        default=DEFAULT_ALLOW_POKE,
        description="戳一戳：开启 = 不拦截；关闭 = 拦截（默认开）",
        json_schema_extra={
            "label": "戳一戳",
            "hint": "戳一戳：开则不拦截",
            "i18n": _schema_i18n(
                label_en="Poke",
                hint_en="Poke: on = not blocked.",
            ),
        },
    )
    allow_emoji: bool = Field(
        default=DEFAULT_ALLOW_EMOJI,
        description="表情包：开启 = 不拦截；关闭 = 拦截（默认开）",
        json_schema_extra={
            "label": "表情包",
            "hint": "表情包：开则不拦截",
            "i18n": _schema_i18n(
                label_en="Emoji sticker",
                hint_en="Emoji sticker: on = not blocked.",
            ),
        },
    )
    allow_forward: bool = Field(
        default=DEFAULT_ALLOW_FORWARD,
        description="合并转发的信息：开启 = 不拦截；关闭 = 拦截（默认关）",
        json_schema_extra={
            "label": "合并转发",
            "hint": "合并转发：开则不拦截",
            "i18n": _schema_i18n(
                label_en="Forwarded message",
                hint_en="Forwarded (merged) message: on = not blocked.",
            ),
        },
    )
    allow_image: bool = Field(
        default=DEFAULT_ALLOW_IMAGE,
        description="包含图片的信息（区别于表情包）：开启 = 不拦截；关闭 = 拦截（默认关）",
        json_schema_extra={
            "label": "图片",
            "hint": "图片：开则不拦截",
            "i18n": _schema_i18n(
                label_en="Image",
                hint_en="Message with images: on = not blocked.",
            ),
        },
    )
    allow_text: bool = Field(
        default=DEFAULT_ALLOW_TEXT,
        description="文字信息：开启 = 不拦截；关闭 = 拦截（默认开）",
        json_schema_extra={
            "label": "文字信息",
            "hint": "文字：开则不拦截",
            "i18n": _schema_i18n(
                label_en="Text",
                hint_en="Text message: on = not blocked.",
            ),
        },
    )
    allow_keyword: bool = Field(
        default=DEFAULT_ALLOW_KEYWORD,
        description=(
            "关键词屏蔽开关：开启 = 关键词屏蔽生效；关闭 = 关键词列表一律不参与拦截（默认开）。"
            "本开关与其它类型开关互不影响——关键词规则独立生效，不受文字/图片等开关控制"
        ),
        json_schema_extra={
            "label": "关键词屏蔽",
            "hint": "关键词屏蔽总开关（关则不按关键词拦截）",
            "x-widget": "switch",
            "i18n": _schema_i18n(
                label_en="Keyword blocking",
                hint_en="Master switch for keyword blocking (off = keywords never block).",
            ),
        },
    )
    keyword_blacklist: list[str] = Field(
        default_factory=list,
        description=(
            "关键词屏蔽：仅对纯文本消息生效（不含图片/表情包/合并转发的消息不参与匹配），"
            "消息文本包含其中任一关键词即拦截整条消息，可填多个关键词；"
            "生效对象沿用群/用户黑名单（命中黑名单的群或用户），并同样受过滤时间窗口限制；"
            "本项独立于上方类型开关——文字开关为「开」时，命中关键词的纯文本消息依然会被拦截，"
            "文字开关为「关」时也只是整体拦截全部文字消息，与关键词列表无关；"
            "受上方「关键词屏蔽」开关控制，只有该开关为「开」时本列表才生效。"
            "留空 = 不按关键词屏蔽"
        ),
        json_schema_extra={
            "label": "关键词包含匹配",
            "hint": "消息包含任一关键词时拦截，每行一个",
            "i18n": _schema_i18n(
                label_en="Contains match",
                hint_en="Block if the message contains a keyword, one per line.",
            ),
        },
    )
    keyword_exact_blacklist: list[str] = Field(
        default_factory=list,
        description="忽略消息和规则首尾空白后，整条文本与任一关键词相同即拦截。沿用关键词总开关、黑名单和时间窗口。",
        json_schema_extra={
            "label": "关键词完整匹配",
            "hint": "整条文本一致才拦截，适合无参数命令",
            "i18n": _schema_i18n(
                label_en="Exact match",
                hint_en="Block only the complete text, ignoring leading and trailing whitespace.",
            ),
        },
    )
    keyword_regex_blacklist: list[str] = Field(
        default_factory=list,
        description="任一正则在消息文本中匹配成功即拦截。用 ^ 和 $ 约束命令边界。无效或超时规则不命中。",
        json_schema_extra={
            "label": "关键词正则匹配",
            "hint": "每行一条表达式，例：^/签到(?:\\s+.+)?$",
            "i18n": _schema_i18n(
                label_en="Regex match",
                hint_en="One pattern per line. Use anchors for command boundaries.",
            ),
        },
    )


class PluginSectionConfig(PluginConfigBase):
    """插件自身配置（plugin 配置节）。"""

    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0
    __ui_i18n__: ClassVar[Dict[str, Dict[str, str]]] = _ui_i18n(
        title_en="Plugin",
        description_en="Master switch and config archive options.",
    )

    enabled: bool = Field(
        default=True,
        description="是否启用插件（关闭后不拦截任何消息）",
        json_schema_extra={
            "label": "启用插件",
            "hint": "插件总开关",
            "i18n": _schema_i18n(
                label_en="Enabled",
                hint_en="Master switch of the plugin.",
            ),
        },
    )
    admins: list[str] = Field(
        default_factory=list,
        description=(
            "管理员列表：仅这些用户可以使用 /过滤状态 命令查看过滤规则明细"
            "（含黑名单 ID、关键词等）。一行一个用户 ID（也可填 \"qq:123456\" 形式，"
            "比较时只取 ID 部分）。留空 = 仅本地操作员（bot 控制台）可使用"
        ),
        json_schema_extra={
            "label": "管理员列表",
            "hint": "可执行 /过滤状态 的管理员用户 ID",
            "i18n": _schema_i18n(
                label_en="Administrators",
                hint_en=(
                    "Admin list: only these users may run the /filter-status command "
                    "(which shows blacklist IDs and keywords). One user ID per line "
                    "(also accepts \"qq:123456\" form; only the ID part is compared). "
                    "Leave empty = only the local operator (bot console) may run."
                ),
            ),
        },
    )
    config_version: str = Field(
        default=SUPPORTED_CONFIG_VERSION,
        description="配置版本（与插件版本同步，用于检查配置文件是否需要更新）",
        json_schema_extra={
            "disabled": True,
            "hidden": True,
            "label": "配置版本",
            "hint": "配置版本，勿改",
            "i18n": _schema_i18n(
                label_en="Config version",
                hint_en="Config schema version; do not change.",
            ),
        },
    )
    # 归档（紧跟 config_version 后）：保存的 json 文件名称（仅支持英文）+ 归档开关
    archive_file_name: str = Field(
        default="",
        description="保存的 json 文件名称（仅支持英文，如 my_rule；可省略 .json。留空 = 使用时间戳命名）",
        json_schema_extra={
            "label": "归档文件名",
            "hint": "归档文件名，留空自动",
            "i18n": _schema_i18n(
                label_en="Archive file name",
                hint_en="Archive file name; leave empty to use a timestamp.",
            ),
        },
    )
    archive_enabled: bool = Field(
        default=False,
        description="归档开关：开启（设为 true）并保存修改后，自动把当前过滤配置转成 json 放进插件数据文件夹（只归档，不自动重置；内容未变化自动跳过，同名文件追加序号后缀不覆盖；恢复默认请在 WebUI 手动清空）。未归档的配置同样生效",
        json_schema_extra={
            "label": "归档开关",
            "hint": "开启则导出配置归档",
            "i18n": _schema_i18n(
                label_en="Archive enabled",
                hint_en="When on (and saved), export the current filter config as JSON.",
            ),
        },
    )


class CateyeCustomFilterConfig(PluginConfigBase):
    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    blacklist: BlacklistSectionConfig = Field(default_factory=BlacklistSectionConfig)
    schedule: ScheduleSectionConfig = Field(default_factory=ScheduleSectionConfig)
    types: TypeSwitchSectionConfig = Field(default_factory=TypeSwitchSectionConfig)


# ==================== 插件主体 ====================


class CateyeCustomFilterPlugin(MaiBotPlugin):
    """麦麦不要再看那个了！：黑名单 + 时间窗口 + 类型开关的精准消息过滤插件。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = CateyeCustomFilterConfig
    config_reload_subscriptions: ClassVar[Iterable[str]] = ()

    # 时段解析缓存：(原始配置元组键, periods, weekdays)。键取自当前配置，
    # 配置更新后键变化即自动失效（on_config_update 中亦显式置空）。
    _schedule_cache: Optional[Tuple[tuple, list, set]] = None
    # 上次归档内容的哈希（十六进制摘要）：用于内容哈希去重，避免持久开启的
    # 归档开关在每次保存配置时重复写盘。
    _last_archive_hash: Optional[str] = None

    # ==================== 配置读取 ====================

    def _build_filter_config(self) -> Dict[str, Any]:
        """把当前配置模型转成 filter_core 使用的扁平 dict。"""
        types: Dict[str, bool] = {}
        for cat in ALL_CATEGORIES:
            types[f"allow_{cat}"] = bool(getattr(self.config.types, f"allow_{cat}"))
        return {
            "group_blacklist": list(self.config.blacklist.group_blacklist or []),
            "user_blacklist": list(self.config.blacklist.user_blacklist or []),
            "filter_periods": list(self.config.schedule.filter_periods or []),
            "filter_weekdays": list(self.config.schedule.filter_weekdays or []),
            "types": types,
            "allow_keyword": bool(self.config.types.allow_keyword),
            **{key: list(getattr(self.config.types, key)) for key, _ in KEYWORD_MODES},
        }

    def _get_archive_dir(self) -> str:
        """归档数据目录：data/plugins/<plugin_id>/archive。"""
        return os.path.join(str(self.ctx.paths.data_dir), ARCHIVE_DIR_NAME)

    def _get_archive_path(self, filename: str) -> str:
        """在归档目录内解析目标路径，并校验不越出目录（防路径穿越）。"""
        archive_dir = self._get_archive_dir()
        base = os.path.basename(filename)
        return os.path.join(archive_dir, base)

    def _get_cached_schedule(self) -> Tuple[list, set]:
        """取（预解析并缓存的）过滤时间窗口 (periods, weekdays)。

        缓存键为时段/星期的原始配置元组：配置更新后键变化即自动失效，
        Hook 内不再对每条消息重复解析时段字符串。
        """
        periods_raw = tuple(self.config.schedule.filter_periods or ())
        weekdays_raw = tuple(self.config.schedule.filter_weekdays or ())
        key = (periods_raw, weekdays_raw)
        cached = self._schedule_cache
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
        periods, weekdays, _bad = build_schedule(list(periods_raw), list(weekdays_raw))
        self._schedule_cache = (key, periods, weekdays)
        return periods, weekdays

    async def _get_admin_ids(self) -> List[str]:
        """管理员名单 = 宿主管理员 ∪ 插件配置管理员，按纯 ID 去重（admin_util 语义）。

        - 宿主侧：``ctx.config.get("plugin.permission", ...)``（宿主插件权限名单）；
          读取失败降级为仅插件配置（debug 日志，不抛异常）；
        - 插件侧：``plugin.admins`` 配置；
        - 两路条目均经 ``plain_id`` 归一（兼容 ``qq:123456`` 前缀与裸号）后按纯 ID 去重。
        """
        config_admins = list(self.config.plugin.admins or ())
        try:
            host_permissions = await self.ctx.config.get("plugin.permission", None)
        except Exception as e:
            self.ctx.logger.debug(
                "读取宿主管理员名单（plugin.permission）失败，降级为仅插件配置管理员：%s", e
            )
            return collect_admins(None, config_admins)
        return collect_admins(host_permissions, config_admins)

    async def _is_admin(self, user_id: Any, is_local_operator: bool = False) -> bool:
        """命令鉴权：本地操作员（bot 控制台）放行；否则要求发送者在管理员名单内。

        管理员 = 宿主管理员 ∪ 插件配置管理员（见 ``_get_admin_ids``）；
        发送者 ID 与名单均归一为纯数字 ID 后比较（``qq:123456`` 与 ``123456`` 等价）。
        """
        if is_local_operator:
            return True
        uid = plain_id(user_id)
        if not uid:
            return False
        return uid in await self._get_admin_ids()

    # ==================== 归档 ====================

    def _archive_current_config(self, requested_name: str = "") -> Optional[str]:
        """把当前过滤配置归档为 JSON 到插件数据文件夹。

        - requested_name 有效 → 使用该名称；否则用时间戳兜底命名；
        - 同名文件已存在 → 追加序号后缀（``my_rule.json`` → ``my_rule_2.json``），不覆盖；
        - 内容与上次归档完全一致（哈希去重）→ 跳过写盘；
        - 返回写入的文件路径；内容未变化跳过时返回空字符串；失败返回 None。
        """
        try:
            archive_dir = self._get_archive_dir()
            os.makedirs(archive_dir, exist_ok=True)
            filename = sanitize_archive_filename(requested_name)
            if filename is None:
                ts = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
                filename = f"filter_{ts}.json"
            payload = build_archive_payload(
                self._build_filter_config(),
                config_version=SUPPORTED_CONFIG_VERSION,
            )
            # 内容哈希去重：归档开关持久开启时，配置内容未变化则跳过重复归档
            # （meta.exported_at 为时间戳，不参与哈希）
            content = {k: v for k, v in payload.items() if k != "meta"}
            content_json = json.dumps(content, ensure_ascii=False, sort_keys=True)
            content_hash = hashlib.sha256(content_json.encode("utf-8")).hexdigest()
            if content_hash == self._last_archive_hash:
                self.ctx.logger.info("过滤配置内容未变化，跳过重复归档")
                return ""
            path = self._get_archive_path(filename)
            if not path.startswith(archive_dir + os.sep):
                self.ctx.logger.error("归档路径越出数据目录，已拒绝：%s", path)
                return None
            # 同名文件不覆盖：追加序号后缀（my_rule.json → my_rule_2.json、my_rule_3.json…）
            if os.path.exists(path):
                stem, ext = os.path.splitext(filename)
                n = 2
                while True:
                    candidate = self._get_archive_path(f"{stem}_{n}{ext}")
                    if not os.path.exists(candidate):
                        path = candidate
                        break
                    n += 1
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            self._last_archive_hash = content_hash
            self.ctx.logger.info("过滤配置已归档：%s", path)
            return path
        except Exception as e:
            self.ctx.logger.error("归档过滤配置失败：%s", e)
            return None

    # ==================== 命令 ====================

    @Command(
        "custom_filter_status",
        description="查看麦麦不要再看那个了！的过滤规则状态",
        pattern=r"^/?过滤状态\s*$",
    )
    async def cmd_filter_status(self, **kwargs: Any) -> tuple[bool, str, int]:
        """输出当前生效的过滤规则摘要（纯文本回复，不声明额外能力）。

        仅限管理员（宿主管理员 ∪ 配置 ``plugin.admins`` 名单，按纯 ID 去重）或
        本地操作员（bot 控制台）使用：回显含黑名单 ID 与关键词明细，不应对群成员公开。
        """
        stream_id = str(kwargs.get("stream_id") or "")
        user_id = kwargs.get("user_id")
        is_local_operator = bool(kwargs.get("is_local_operator"))
        if not await self._is_admin(user_id, is_local_operator):
            self.ctx.logger.info(
                "拒绝非管理员执行过滤状态命令（user_id=%s local_operator=%s）",
                user_id or "-",
                is_local_operator,
            )
            try:
                await self.ctx.send.text(
                    "权限不足：/过滤状态 命令仅管理员可用。"
                    "请在插件配置的「管理员列表」中添加你的用户 ID。",
                    stream_id,
                )
            except Exception as e:
                self.ctx.logger.warning("发送权限不足提示失败：%s", e)
            return False, "权限不足", 1
        lines = self._describe_config()
        try:
            await self.ctx.send.text("\n".join(lines), stream_id)
        except Exception as e:
            self.ctx.logger.warning("发送过滤状态失败：%s", e)
        return True, "已发送过滤状态", 1

    def _describe_config(self) -> List[str]:
        """生成过滤规则描述文本（日志/命令共用）。"""
        from .filter_core import is_all_marker

        cfg = self._build_filter_config()
        lines: List[str] = []
        lines.append("【麦麦不要再看那个了！】当前生效规则")
        gb = cfg["group_blacklist"]
        ub = cfg["user_blacklist"]
        lines.append(f"群黑名单：{'、'.join(gb) if gb else '（空，不按群过滤）'}")
        if ub:
            ub_text = []
            for u in ub:
                ub_text.append("群内所有成员（all）" if is_all_marker(u) else str(u))
            lines.append(f"用户黑名单：{'、'.join(ub_text)}")
        else:
            lines.append("用户黑名单：（空，不按用户过滤）")
        periods = cfg["filter_periods"]
        weekdays = cfg["filter_weekdays"]
        wd_text = "、".join(str(w) for w in weekdays) if weekdays else "每天"
        lines.append(
            f"过滤时间：{('、'.join(periods) if periods else '全天')}｜星期：{wd_text}"
        )
        lines.append("类型开关（开=不拦截，关=拦截）：")
        for cat in ALL_CATEGORIES:
            label = {
                "poke": "戳一戳",
                "emoji": "表情包",
                "forward": "合并转发",
                "image": "图片",
                "text": "文字",
            }.get(cat, cat)
            state = "开（放行）" if cfg["types"].get(f"allow_{cat}") else "关（拦截）"
            lines.append(f"  {label}：{state}")
        keyword_on = "开（生效）" if cfg.get("allow_keyword") else "关（不生效）"
        lines.append(f"  关键词屏蔽：{keyword_on}")
        for key, label in KEYWORD_MODES:
            keywords = normalize_keywords(cfg.get(key))
            lines.append(f"  {label}匹配（仅纯文本）：{'、'.join(keywords) if keywords else '（空）'}")
        invalid = invalid_keyword_regexes(cfg.get("keyword_regex_blacklist"))
        if invalid:
            lines.append(f"  已跳过无效正则：{'、'.join(invalid)}")
        return lines

    # ==================== Hook：消息过滤 ====================

    @HookHandler(
        "chat.receive.before_process",
        name="custom_filter_blocker",
        description="按黑名单+时间窗口+类型开关+关键词拦截指定群/用户的消息（不入库、不入站）",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        error_policy=ErrorPolicy.SKIP,
        # 显式声明宽松而有限的超时：本过滤器为纯内存判定（无 IO、无网络），
        # 不应长占入站链路，也避免宿主默认超时变化带来的意外
        timeout_ms=3000,
    )
    async def hook_custom_filter(self, **kwargs: Any) -> Dict[str, Any]:
        """拦截入站消息：命中黑名单 + 时间窗口 +（关键词 或 关闭类型）→ abort（不入库、不入站）。

        关键词一行仅在 ``types.allow_keyword`` 开启（且列表非空）时才可能命中；
        该规则与其它类型开关互不影响。
        """
        try:
            if not self.config.plugin.enabled:
                return {"action": "continue"}
            message = kwargs.get("message")
            if not isinstance(message, Mapping):
                return {"action": "continue"}
            filter_config = self._build_filter_config()
            # 时间窗口使用预解析缓存（配置更新自动失效），避免逐条消息重复解析时段
            periods, weekdays = self._get_cached_schedule()
            reason = interception_reason(message, filter_config, schedule=(periods, weekdays))
            if reason is not None:
                group_id, user_id = _extract_ids(message)
                self.ctx.logger.info("已拦截消息（群=%s 用户=%s %s）", group_id or "-", user_id or "-", reason)
                return {"action": "abort"}
        except Exception as e:
            self.ctx.logger.warning("消息过滤判定异常（放行本条）：%s", e)
        return {"action": "continue"}

    # ==================== 版本兼容 ====================

    def _check_config_version(self) -> None:
        """检测配置版本并自动兼容旧版配置文件（缺失字段由 Runner 按默认值补齐）。"""
        try:
            raw = self.get_plugin_config_data()
            current = str((raw.get("plugin") or {}).get("config_version") or "").strip()
        except Exception:
            return
        if current and current != SUPPORTED_CONFIG_VERSION:
            self.ctx.logger.info(
                "检测到旧版配置（config_version=%s，当前支持 %s），缺失字段已按默认值自动补齐",
                current,
                SUPPORTED_CONFIG_VERSION,
            )

    # ==================== 生命周期 ====================

    async def on_load(self) -> None:
        self._check_config_version()
        self._validate_schedule_config()
        if self.config.plugin.enabled:
            self.ctx.logger.info(
                "麦麦不要再看那个了！已加载：\n%s", "\n".join(self._describe_config())
            )
        else:
            self.ctx.logger.info("麦麦不要再看那个了！已加载（插件开关关闭，不拦截消息）")

    async def on_unload(self) -> None:
        self.ctx.logger.info("麦麦不要再看那个了！已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        del config_data, version
        if scope != CONFIG_RELOAD_SCOPE_SELF:
            return
        self._check_config_version()
        self._validate_schedule_config()
        invalid = invalid_keyword_regexes(self.config.types.keyword_regex_blacklist)
        if invalid:
            self.ctx.logger.warning("已跳过无效关键词正则：%s", "、".join(invalid))
        # 时段解析缓存随配置更新失效（下次使用时按新配置重建）
        self._schedule_cache = None
        # 归档开关：开启（true）并保存修改 → 归档当前配置（只归档，不自动重置）；
        # 内容未变化时哈希去重跳过；同名文件追加序号后缀，不覆盖
        try:
            archive_enabled = bool(self.config.plugin.archive_enabled)
        except Exception:
            archive_enabled = False
        if archive_enabled:
            requested = str(self.config.plugin.archive_file_name or "").strip()
            path = self._archive_current_config(requested)
            if path:
                # 只归档、不自动重置：config.toml 由 Runner 生成与维护，插件不自行写回，
                # 避免与 WebUI 保存、热重载竞争（插件中心评审建议）。
                # 需要恢复默认时请在 WebUI 手动清空黑名单/恢复时间与类型开关。
                msg = (
                    f"过滤配置已归档：{path}\n"
                    "如需恢复默认过滤规则，请在 WebUI 手动清空黑名单、恢复默认时间窗口与类型开关。"
                )
            elif path == "":
                msg = "过滤配置内容未变化，跳过重复归档。"
            else:
                msg = "归档失败（见日志）。"
            self.ctx.logger.info("归档流程：%s", msg)
        else:
            self.ctx.logger.info("麦麦不要再看那个了！配置已更新（未触发归档）")

    def _validate_schedule_config(self) -> None:
        """校验过滤时间配置，非法项记录警告（不影响加载）。"""
        periods, weekdays, bad = build_schedule(
            list(self.config.schedule.filter_periods or []),
            list(self.config.schedule.filter_weekdays or []),
        )
        for msg in bad:
            self.ctx.logger.warning("过滤时间配置无效：%s", msg)
        # 供调试/日志：展示当前是否处于过滤时间窗口
        try:
            if in_filter_window(periods, weekdays):
                self.ctx.logger.debug("当前处于过滤时间窗口内")
        except Exception:
            pass


def _extract_ids(message: Mapping[str, Any]) -> tuple[str, str]:
    """日志用的 ID 提取（复用 filter_core 逻辑）。"""
    from .filter_core import extract_ids

    return extract_ids(message)


def create_plugin() -> CateyeCustomFilterPlugin:
    return CateyeCustomFilterPlugin()
