"""使用最小宿主替身验证 MoviePilot 插件入口契约。"""

from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from types import ModuleType
import sys

import pytest


class Response:
    """测试使用的 MoviePilot 标准响应替身。"""

    def __init__(self, success, message=None, data=None):
        self.success = success
        self.message = message
        self.data = data if data is not None else {}


class PluginBase:
    """仅实现本插件初始化所需持久化方法的宿主替身。"""

    def __init__(self):
        self._test_data = {}
        self._test_config = {}

    def get_data(self, key):
        return self._test_data.get(key)

    def save_data(self, key, value):
        self._test_data[key] = value

    def update_config(self, value):
        self._test_config = value


class SilentLogger:
    """吞掉插件测试日志的最小日志替身。"""

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None


class FakeDownloader:
    """记录添加参数的 qBittorrent 服务替身。"""

    def __init__(self):
        self.added = []

    def add_torrent(self, **kwargs):
        self.added.append(kwargs)
        return True, ["ABC123"]


@pytest.fixture
def plugin_module(monkeypatch):
    """注入最小 MoviePilot 模块并加载插件包。"""
    app = ModuleType("app")
    schemas = ModuleType("app.schemas")
    schemas.Response = Response
    app.schemas = schemas

    downloader = ModuleType("app.helper.downloader")
    downloader.DownloaderHelper = type(
        "DownloaderHelper",
        (),
        {"get_service": lambda *_args, **_kwargs: None, "get_services": lambda *_args, **_kwargs: {}},
    )
    rss = ModuleType("app.helper.rss")
    rss.RssHelper = type("RssHelper", (), {})
    thread = ModuleType("app.helper.thread")
    thread.ThreadHelper = type("ThreadHelper", (), {"submit": lambda *_args, **_kwargs: None})
    log = ModuleType("app.log")
    log.logger = SilentLogger()
    plugins = ModuleType("app.plugins")
    plugins._PluginBase = PluginBase
    scheduler = ModuleType("app.scheduler")
    scheduler.Scheduler = type("Scheduler", (), {"update_plugin_job": lambda *_args: None})

    modules = {
        "app": app,
        "app.schemas": schemas,
        "app.helper": ModuleType("app.helper"),
        "app.helper.downloader": downloader,
        "app.helper.rss": rss,
        "app.helper.thread": thread,
        "app.log": log,
        "app.plugins": plugins,
        "app.scheduler": scheduler,
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    package_root = Path(__file__).parents[1] / "plugins.v2"
    monkeypatch.syspath_prepend(str(package_root))
    sys.modules.pop("brushflowtracker", None)
    loaded = import_module("brushflowtracker")
    yield loaded
    for name in list(sys.modules):
        if name == "brushflowtracker" or name.startswith("brushflowtracker."):
            sys.modules.pop(name, None)


def test_default_plugin_contract(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    assert plugin.get_state() is False
    assert plugin.get_service() == []
    assert plugin.get_render_mode() == ("vue", "dist/assets")
    assert {route["path"] for route in plugin.get_api()} == {
        "/status", "/tasks", "/settings", "/run", "/test-downloader"
    }


def test_enabled_plugin_registers_three_independent_intervals(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin(
        {
            "enabled": True,
            "rss_interval_minutes": 11,
            "free_monitor_interval_minutes": 3,
            "cleanup_interval_minutes": 31,
        }
    )
    services = plugin.get_service()
    assert [service["id"] for service in services] == ["RssRefresh", "FreeMonitor", "Cleanup"]
    assert [service["kwargs"]["minutes"] for service in services] == [11, 3, 31]


def test_config_normalization_assigns_unique_site_and_rule_ids(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin(
        {
            "sites": [
                {
                    "name": "A",
                    "rss_rules": [{"name": "R1"}, {"name": "R2"}],
                    "cleanup_rules": [{"name": "D1"}],
                },
                {"name": "B"},
            ]
        }
    )
    ids = [site["id"] for site in plugin._sites]
    rule_ids = [
        rule["id"]
        for site in plugin._sites
        for key in ("rss_rules", "cleanup_rules")
        for rule in site[key]
    ]
    assert len(ids) == len(set(ids)) == 2
    assert len(rule_ids) == len(set(rule_ids)) == 3
    assert plugin._sites[0]["cleanup_rules"][0]["labels"] == ["R1", "R2"]


def test_legacy_limits_migrate_to_ranges(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin(
        {
            "sites": [
                {
                    "name": "A",
                    "rss_rules": [{"name": "R1", "max_age_minutes": 30, "min_size_gib": 5}],
                }
            ]
        }
    )
    task = plugin._sites[0]["rss_rules"][0]
    assert task["publish_age_from_value"] == 0
    assert task["publish_age_from_unit"] == "minutes"
    assert task["publish_age_to_value"] == 30
    assert task["publish_age_to_unit"] == "minutes"
    assert task["size_from_value"] == 5
    assert task["size_from_unit"] == "gib"
    assert task["size_to_value"] is None
    assert task["size_to_unit"] == "gib"
    assert "max_age_minutes" not in task
    assert "min_size_gib" not in task


def test_status_exposes_one_shared_downloader_setting(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"downloader": "main-qb", "sites": [{"name": "A"}, {"name": "B"}]})
    response = plugin.get_status()
    assert response.success is True
    assert response.data["settings"]["downloader"] == "main-qb"
    assert len(response.data["sites"]) == 2


def test_task_name_is_the_only_qbittorrent_tag(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    downloader = FakeDownloader()
    service = type("SimpleService", (), {"instance": downloader})()
    site = {"id": "site-a", "name": "站点 A"}
    rule = {"id": "rule-a", "name": "动漫追新"}
    item = {
        "title": "Example S01E01 1080P",
        "enclosure": "https://tracker.example/download/1",
        "resolution": "1080P",
        "promotion": "normal",
        "free_until": None,
    }
    assert plugin._add_item(site, rule, item, service) is True
    assert downloader.added[0]["tag"] == "动漫追新"
    assert plugin._state["managed"]["abc123"]["tags"] == ["动漫追新"]


def test_selection_log_contains_task_title_link_and_reason(plugin_module, monkeypatch):
    messages = []
    recorder = type("Recorder", (), {"info": lambda _self, message: messages.append(message)})()
    monkeypatch.setattr(plugin_module, "logger", recorder)
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._log_selection(
        {"id": "a", "name": "站点 A"},
        {"id": "r", "name": "4K 追新", "blacklist_keywords": ["CAM"]},
        {"title": "Example 2160P CAM", "enclosure": "https://tracker.example/download/2"},
        "排除",
        "命中黑名单关键词：CAM",
    )
    assert "任务=4K 追新" in messages[0]
    assert "名称=Example 2160P CAM" in messages[0]
    assert "链接=https://tracker.example/download/2" in messages[0]
    assert "原因=命中黑名单关键词：CAM" in messages[0]
    assert plugin._state["history"][0]["event"] == "selection"
    assert plugin._state["history"][0]["outcome"] == "排除"
    assert "黑名单(任一排除)=CAM" in plugin._state["history"][0]["rule_summary"]
    assert "黑名单命中=CAM" in plugin._state["history"][0]["actual_summary"]


def test_download_selection_enriches_existing_added_history_without_duplicate(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._state["history"] = [{
        "event": "added", "title": "Example 4K", "time": "2026-08-13T10:00:00+08:00",
    }]
    plugin._log_selection(
        {"id": "a", "name": "站点 A"},
        {"id": "r", "name": "4K 追新", "whitelist_keywords": ["Example"]},
        {"title": "Example 4K", "enclosure": "https://tracker.example/download/4", "resolution": "4K"},
        "添加",
        "符合全部条件",
    )
    assert len(plugin._state["history"]) == 1
    assert plugin._state["history"][0]["event"] == "added"
    assert plugin._state["history"][0]["outcome"] == "添加"
    assert "白名单命中=Example" in plugin._state["history"][0]["actual_summary"]


def test_audiences_detail_url_can_be_recovered_from_download_link(plugin_module):
    tracker = plugin_module.BrushFlowTracker
    assert tracker._detail_url({"link": "https://audiences.me/details.php?id=704450&hit=1"}) == (
        "https://audiences.me/details.php?id=704450&hit=1"
    )


def test_site_uid_and_passkey_are_added_without_overwriting_existing_values(plugin_module):
    tracker = plugin_module.BrushFlowTracker
    url = tracker._rss_url(
        "https://tracker.example/torrentrss.php?rows=20",
        {"uid": "123", "passkey": "secret"},
    )
    assert "uid=123" in url
    assert "passkey=secret" in url
    existing = tracker._rss_url(
        "https://tracker.example/torrentrss.php?uid=999&passkey=old",
        {"uid": "123", "passkey": "secret"},
    )
    assert "uid=999" in existing and "uid=123" not in existing
    assert "passkey=old" in existing and "passkey=secret" not in existing


def test_task_rss_key_supports_default_custom_name_and_placeholder(plugin_module):
    tracker = plugin_module.BrushFlowTracker
    default_url = tracker._rss_url(
        "https://tracker.example/rss.php?rows=20",
        {"rss_key": "rss-secret", "rss_key_name": "rsskey"},
    )
    assert "rsskey=rss-secret" in default_url
    custom_url = tracker._rss_url(
        "https://tracker.example/rss.php?key={RSSKEY}",
        {"rss_key": "custom-secret", "rss_key_name": "authkey"},
    )
    assert "key=custom-secret" in custom_url
    assert "authkey=custom-secret" not in custom_url
    assert tracker._detail_url({"enclosure": "https://audiences.me/download.php?id=704450&downhash=secret"}) == (
        "https://audiences.me/details.php?id=704450&hit=1"
    )


def test_audiences_detail_lookup_reuses_moviepilot_cookie(plugin_module, monkeypatch):
    captured = {}
    db = ModuleType("app.db")
    utils = ModuleType("app.utils")
    site_oper = ModuleType("app.db.site_oper")
    http = ModuleType("app.utils.http")

    class FakeSiteOper:
        def get_by_domain(self, domain):
            captured["domain"] = domain
            return type("Site", (), {"cookie": "uid=1; pass=secret", "ua": "MoviePilot-UA", "proxy": 0})()

    class FakeRequestUtils:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get_res(self, url):
            captured["url"] = url
            return type("Response", (), {"status_code": 200, "text": "<h1>[免费] 剩余时间：23时53分</h1>"})()

    site_oper.SiteOper = FakeSiteOper
    http.RequestUtils = FakeRequestUtils
    monkeypatch.setitem(sys.modules, "app.db", db)
    monkeypatch.setitem(sys.modules, "app.utils", utils)
    monkeypatch.setitem(sys.modules, "app.db.site_oper", site_oper)
    monkeypatch.setitem(sys.modules, "app.utils.http", http)

    plugin = plugin_module.BrushFlowTracker()
    plugin._request_timeout_seconds = 20
    now = datetime(2026, 8, 9, 8, 0, tzinfo=timezone.utc)
    result = plugin._fetch_detail_promotion(
        {"use_proxy": False},
        {"title": "Call Me By Fire 2160p", "enclosure": "https://audiences.me/download.php?id=704450"},
        now,
    )

    assert result["promotion"] == "free"
    assert result["free_until"] == now + timedelta(hours=23, minutes=53)
    assert captured["domain"] == "audiences.me"
    assert captured["cookies"] == "uid=1; pass=secret"
    assert captured["url"] == "https://audiences.me/details.php?id=704450&hit=1"


def test_flush_keeps_one_highest_resolution_across_all_sites(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    downloader = FakeDownloader()
    service = type("SimpleService", (), {"instance": downloader})()
    now = datetime(2026, 8, 9, 8, 0, tzinfo=timezone.utc)
    site_a = {"id": "a", "name": "站点 A"}
    site_b = {"id": "b", "name": "站点 B"}
    rule_a = {"id": "ra", "name": "任务 A"}
    rule_b = {"id": "rb", "name": "任务 B"}

    def candidate(site, rule, url, resolution):
        item = plugin_module.normalize_item(
            {"title": f"Call Me By Fire S06E01 {resolution} WEB-DL", "enclosure": url}, now
        )
        return {"site": site, "rule": rule, "item": item, "url_key": url, "now": now}

    plugin._pending_candidates = [
        candidate(site_a, rule_a, "https://a.example/1080", "1080P"),
        candidate(site_b, rule_b, "https://b.example/2160", "2160P"),
        candidate(site_a, rule_a, "https://a.example/2160", "2160P"),
    ]
    result = plugin._flush_pending_candidates(service)

    assert result["added"] == 1
    assert result["site_dedup"] == 2
    assert [row["content"] for row in downloader.added] == ["https://b.example/2160"]


def test_flush_keeps_hdr_when_same_site_episode_has_two_4k_releases(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    downloader = FakeDownloader()
    service = type("SimpleService", (), {"instance": downloader})()
    now = datetime(2026, 8, 9, 8, 0, tzinfo=timezone.utc)
    site = {"id": "a", "name": "Site A"}
    rule = {"id": "ra", "name": "Task A"}

    def candidate(title, url):
        return {
            "site": site,
            "rule": rule,
            "item": plugin_module.normalize_item({"title": title, "enclosure": url}, now),
            "url_key": url,
            "now": now,
        }

    base = "The Mystic Nine S01E23 2026 2160p WEB-DL H265 DTS-ADWeb"
    plugin._pending_candidates = [
        candidate(f"{base} [Chinese | Official]", "https://a.example/sdr"),
        candidate(f"{base} HDR [Chinese | HDR10 | Official]", "https://a.example/hdr"),
    ]
    result = plugin._flush_pending_candidates(service)

    assert result["added"] == 1
    assert result["site_dedup"] == 1
    assert [row["content"] for row in downloader.added] == ["https://a.example/hdr"]


def test_adding_upgrade_pauses_inferior_then_deletes_after_replacement_completes(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    now = datetime(2026, 8, 9, 8, 0, tzinfo=timezone.utc)
    low = plugin_module.normalize_item({
        "title": "Shrouding the Heavens S01E175 2023 1080p WEB-DL H265",
        "enclosure": "https://a.example/1080",
        "size": 1 * 1024**3,
    }, now)
    high = plugin_module.normalize_item({
        "title": "Shrouding the Heavens S01E175 2023 2160p WEB-DL H265",
        "enclosure": "https://a.example/2160",
        "size": 4 * 1024**3,
    }, now)
    plugin._state["managed"]["low"] = {
        "site_id": "other-site", "title": low["title"], "size": low["size"], "added_at": now.isoformat()
    }

    class ReplacementDownloader:
        """Mimics MoviePilot's built-in qB: stop_torrents/start_torrents."""

        def __init__(self):
            self.deleted = []
            self.stopped = []

        def get_torrents(self):
            return [{"hash": "LOW", "name": low["title"], "progress": 0.5, "amount_left": 100}], False

        def add_torrent(self, **_kwargs):
            return True, ["HIGH"]

        def stop_torrents(self, ids):
            self.stopped.append(ids)
            return True

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    downloader = ReplacementDownloader()
    service = type("SimpleService", (), {"instance": downloader})()
    result = plugin._add_item(
        {"id": "a", "name": "Site A"},
        {"id": "r", "name": "Task A"},
        high,
        service,
    )

    assert result is True
    assert downloader.stopped == [["low"]]
    assert downloader.deleted == []
    assert "low" in plugin._state["managed"]
    assert plugin._state["managed"]["high"]["replacement_for"] == ["low"]

    torrents = [
        {"hash": "LOW", "name": low["title"], "progress": 0.5, "amount_left": 100},
        {"hash": "HIGH", "name": high["title"], "progress": 0.6, "amount_left": 100},
    ]
    assert plugin._finalize_replacements(service, torrents) == 0
    torrents[1].update({"progress": 1.0, "amount_left": 0})
    assert plugin._finalize_replacements(service, torrents) == 1
    assert downloader.deleted == [(["low"], True)]
    assert "low" not in plugin._state["managed"]
    assert "replacement_for" not in plugin._state["managed"]["high"]


def test_replacement_deletion_failure_is_retried(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._state["managed"] = {
        "old": {"site_id": "a", "title": "Show S01E01 1080p"},
        "new": {"site_id": "a", "title": "Show S01E01 2160p", "replacement_for": ["old"]},
    }

    class FlakyDownloader:
        def __init__(self):
            self.attempts = 0

        def delete_torrents(self, ids, delete_file=False):
            self.attempts += 1
            return self.attempts > 1

    service = type("Service", (), {"instance": FlakyDownloader()})()
    torrents = [
        {"hash": "OLD", "progress": 0.2, "amount_left": 10},
        {"hash": "NEW", "progress": 1.0, "amount_left": 0},
    ]
    assert plugin._finalize_replacements(service, torrents) == 0
    assert plugin._state["managed"]["new"]["replacement_for"] == ["old"]
    assert plugin._finalize_replacements(service, torrents) == 1
    assert "old" not in plugin._state["managed"]


def test_missing_replacement_resumes_paused_old_version(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._state["managed"] = {
        "old": {"site_id": "a", "title": "Show S01E01 1080p"},
        "new": {"site_id": "a", "title": "Show S01E01 2160p", "replacement_for": ["old"]},
    }

    class BuiltinQB:
        def __init__(self):
            self.started = []
            self.deleted = []

        def start_torrents(self, ids):
            self.started.append(ids)
            return True

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append(ids)
            return True

    downloader = BuiltinQB()
    service = type("Service", (), {"instance": downloader})()
    torrents = [{"hash": "OLD", "progress": 0.2, "amount_left": 10, "state": "stoppedDL"}]
    assert plugin._finalize_replacements(service, torrents) == 0
    assert downloader.started == [["old"]]
    assert downloader.deleted == []
    assert "replacement_for" not in plugin._state["managed"]["new"]


def test_adding_upgrade_keeps_completed_inferior_task_and_files(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    now = datetime.now(timezone.utc)
    low = plugin_module.normalize_item({
        "title": "Example S01E01 1080p WEB-DL", "enclosure": "https://a.example/low",
    }, now)
    high = plugin_module.normalize_item({
        "title": "Example S01E01 2160p WEB-DL", "enclosure": "https://a.example/high",
    }, now)
    plugin._state["managed"]["low"] = {"site_id": "a", "title": low["title"]}

    class CompletedDownloader:
        def __init__(self):
            self.deleted = []

        def get_torrents(self):
            return [{
                "hash": "LOW", "name": low["title"], "progress": 1.0, "amount_left": 0,
            }], False

        def add_torrent(self, **_kwargs):
            return True, ["HIGH"]

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    downloader = CompletedDownloader()
    service = type("SimpleService", (), {"instance": downloader})()

    assert plugin._add_item({"id": "a", "name": "A"}, {"id": "r", "name": "追新"}, high, service)
    assert downloader.deleted == []
    assert set(plugin._state["managed"]) == {"low", "high"}


def test_delayed_qb_hash_does_not_mistake_old_same_tag_task_for_new_upgrade(
    plugin_module, monkeypatch
):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    now = datetime(2026, 8, 13, 8, 0, tzinfo=timezone.utc)
    standard = plugin_module.normalize_item({
        "title": "Mystic.Nine.S01.2026.2160p.YK.WEB-DL.H265.HFR.HQ.DTS5.1-HHWEB",
        "enclosure": "https://tracker.example/standard",
        "size": 30 * 1024**3,
    }, now)
    dolby_vision = plugin_module.normalize_item({
        "title": "Mystic.Nine.S01.2026.2160p.YK.WEB-DL.H265.DV.HFR.HQ.DTS5.1-HHWEB",
        "enclosure": "https://tracker.example/dv",
        "size": 31 * 1024**3,
    }, now)
    assert standard["media_key"] == dolby_vision["media_key"]
    assert dolby_vision["quality_rank"] > standard["quality_rank"]
    plugin._state["managed"]["old"] = {
        "site_id": "a", "site_name": "Site A", "rule_id": "r", "rule_name": "Task A",
        "title": standard["title"], "size": standard["size"], "added_at": now.isoformat(),
    }

    class DelayedHashDownloader:
        def __init__(self):
            self.new_visible = False
            self.deleted = []

        def get_torrents(self):
            rows = [{
                "hash": "OLD", "name": standard["title"], "tags": "Task A", "added_on": 1,
            }]
            if self.new_visible:
                rows.append({
                    "hash": "NEW", "name": dolby_vision["title"], "tags": "Task A", "added_on": 2,
                })
            return rows, False

        def add_torrent(self, **_kwargs):
            return True, []

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    monkeypatch.setattr(plugin_module.time, "sleep", lambda _seconds: None)
    downloader = DelayedHashDownloader()
    service = type("SimpleService", (), {"instance": downloader})()

    assert plugin._add_item(
        {"id": "a", "name": "Site A"},
        {"id": "r", "name": "Task A"},
        dolby_vision,
        service,
    ) is True
    assert "old" in plugin._state["managed"]
    assert len(plugin._state["pending_managed"]) == 1
    assert plugin._state["pending_managed"][0]["existing_hashes"] == ["old"]
    assert plugin._state["pending_managed"][0]["replace_hashes"] == ["old"]
    assert downloader.deleted == []

    downloader.new_visible = True
    torrents, _failed = downloader.get_torrents()
    plugin._reconcile_pending_managed(service, torrents)

    assert plugin._state["pending_managed"] == []
    assert "new" in plugin._state["managed"]
    assert "old" in plugin._state["managed"]
    assert plugin._state["managed"]["new"]["replacement_for"] == ["old"]
    assert downloader.deleted == []


def test_delayed_upgrade_ignores_inferior_task_already_gone_from_qb(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._state["managed"]["old"] = {"site_id": "a", "title": "Show S01 2160p"}
    plugin._state["pending_managed"] = [{
        "site_id": "a", "rule_name": "Task A", "title": "Show S01 2160p DV",
        "existing_hashes": ["old"], "replace_hashes": ["old"],
    }]

    class NoopDownloader:
        def delete_torrents(self, ids, delete_file=False):
            raise AssertionError("must not delete")

    service = type("SimpleService", (), {"instance": NoopDownloader()})()
    torrents = [{"hash": "NEW", "name": "Show S01 2160p DV", "tags": "Task A"}]

    plugin._reconcile_pending_managed(service, torrents)
    assert plugin._state["pending_managed"] == []
    assert "new" in plugin._state["managed"]
    assert "replacement_for" not in plugin._state["managed"]["new"]


def test_existing_duplicates_keep_best_quality_then_largest_size(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    base = "Forging Justice S01 2026 2160p WEB-DL H.265 DDP5.1 [重器 | 第05-06集]"
    torrents = [
        {"hash": "sdr", "name": base, "size": 10 * 1024**3, "progress": 0.8},
        {"hash": "hdr-small", "name": f"{base} HDR", "size": 3 * 1024**3, "progress": 0.9},
        {"hash": "hdr-large", "name": f"{base} HDR", "size": 6 * 1024**3, "progress": 0.5},
    ]
    for index, torrent in enumerate(torrents):
        plugin._state["managed"][torrent["hash"]] = {
            "site_id": "a" if index < 2 else "b",
            "site_name": "Site A" if index < 2 else "Site B",
            "title": torrent["name"],
        }

    class ExistingDownloader:
        def __init__(self):
            self.deleted = []
            self.paused = []

        def get_torrents(self):
            return torrents, False

        def pause_torrents(self, ids):
            self.paused.extend(ids)
            return True

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.extend(ids)
            assert delete_file is True
            return True

    downloader = ExistingDownloader()
    service = type("SimpleService", (), {"instance": downloader})()

    # 没有任何完整副本时只暂停较差版本，由最佳版本完成后再清理。
    assert plugin._deduplicate_managed_torrents(service, "a") == 0
    assert downloader.deleted == []
    assert set(downloader.paused) == {"sdr", "hdr-small"}
    assert set(plugin._state["managed"]["hdr-large"]["replacement_for"]) == {"sdr", "hdr-small"}

    torrents[2].update({"progress": 1.0, "amount_left": 0})
    assert plugin._finalize_replacements(service, torrents) == 2
    assert set(downloader.deleted) == {"sdr", "hdr-small"}
    assert set(plugin._state["managed"]) == {"hdr-large"}


def test_existing_dedup_never_deletes_completed_duplicate(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    low_title = "Example S01E01 1080p WEB-DL"
    high_title = "Example S01E01 2160p WEB-DL"
    plugin._state["managed"] = {
        "low": {"site_id": "a", "title": low_title},
        "high": {"site_id": "a", "title": high_title},
    }

    class ExistingDownloader:
        def __init__(self):
            self.deleted = []

        def get_torrents(self):
            return [
                {"hash": "LOW", "name": low_title, "progress": 1, "amount_left": 0},
                {"hash": "HIGH", "name": high_title, "progress": 0.5, "amount_left": 100},
            ], False

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    downloader = ExistingDownloader()
    service = type("Service", (), {"instance": downloader})()

    assert plugin._deduplicate_managed_torrents(service) == 0
    assert downloader.deleted == []
    assert set(plugin._state["managed"]) == {"low", "high"}


def test_lightweight_status_does_not_connect_to_qb(plugin_module, monkeypatch):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"sites": [{"id": "a", "name": "A"}]})
    monkeypatch.setattr(
        plugin, "_qb_service", lambda *_args, **_kwargs: pytest.fail("lightweight status connected to qB")
    )

    response = plugin.get_status("a", include_tasks=False, include_downloaders=False)

    assert response.success is True
    assert response.data["tasks"] == []
    assert response.data["downloaders"] == []


def test_dead_seed_monitor_deletes_stalled_task_and_releases_dedup(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"dead_seed_wait_minutes": 30, "dead_seed_min_seeders": 1, "dead_seed_delete_files": True})
    now = datetime.now(timezone.utc)
    title = "Example S01E01 2160p WEB-DL H265"
    item = plugin_module.normalize_item({"title": title, "enclosure": "https://a.example/dead"}, now)
    plugin._state["managed"]["dead"] = {
        "site_id": "a", "title": title, "link": item["enclosure"], "added_at": now.isoformat()
    }
    plugin._state["dedup_records"][item["media_key"]] = {
        "title": title, "resolution_rank": item["resolution_rank"], "quality_rank": item["quality_rank"]
    }
    plugin._state["dead_seed_watch"]["dead"] = {
        "since": (now - timedelta(minutes=31)).isoformat(), "progress": 0
    }

    class DeadTasks:
        def __init__(self):
            self.deleted = []

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    adapter = DeadTasks()
    service = type("Service", (), {"instance": adapter})()
    torrents = [{
        "hash": "dead", "name": title, "progress": 0.1, "amount_left": 100,
        "dlspeed": 0, "num_seeds": 0, "num_complete": 0,
    }]
    # 没有完整副本也没有备用版本：保护最后一个任务。
    assert plugin._monitor_dead_seeds(service, torrents, "a") == 0
    assert adapter.deleted == []

    # 已有完整副本：死种可以删除并释放去重记录。
    plugin._state["managed"]["dead"]["media_key"] = item["media_key"]
    plugin._state["managed"]["copy"] = {"site_id": "a", "title": title, "media_key": item["media_key"]}
    torrents.append({"hash": "copy", "name": title, "progress": 1.0, "amount_left": 0})
    assert plugin._monitor_dead_seeds(service, torrents, "a") == 1
    assert adapter.deleted == [(["dead"], True)]
    assert "dead" not in plugin._state["managed"]
    assert item["media_key"] not in plugin._state["dedup_records"]


def test_dead_seed_monitor_ignores_paused_tasks(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"dead_seed_wait_minutes": 1})
    now = datetime.now(timezone.utc)
    plugin._state["managed"]["p"] = {"site_id": "a", "title": "Example S01E01 1080p"}
    plugin._state["dead_seed_watch"]["p"] = {"since": (now - timedelta(hours=2)).isoformat()}
    service = type("Service", (), {"instance": type("I", (), {"delete_torrents": lambda *_a, **_k: True})()})()
    torrents = [{
        "hash": "p", "name": "Example S01E01 1080p", "progress": 0.1, "amount_left": 100,
        "dlspeed": 0, "num_seeds": 0, "state": "pausedDL",
    }]
    assert plugin._monitor_dead_seeds(service, torrents) == 0
    assert "p" not in plugin._state["dead_seed_watch"]


def test_dead_seed_uses_persisted_fallback_after_publish_window_expires(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"dead_seed_wait_minutes": 30, "dead_seed_min_seeders": 1})
    now = datetime.now(timezone.utc)
    dead = plugin_module.normalize_item({
        "title": "Example S01E01 2160p WEB-DL H265", "enclosure": "https://a.example/dead"
    }, now)
    fallback = plugin_module.normalize_item({
        "title": "Example S01E01 1080p WEB-DL H264", "enclosure": "https://b.example/live",
        "pubdate": now - timedelta(hours=2), "seeders": 5,
    }, now)
    plugin._state["managed"]["dead"] = {
        "site_id": "a", "title": dead["title"], "link": dead["enclosure"],
        "media_key": dead["media_key"], "added_at": now.isoformat(),
    }
    plugin._state["dedup_records"][dead["media_key"]] = {
        "title": dead["title"], "resolution_rank": dead["resolution_rank"],
        "quality_rank": dead["quality_rank"],
    }
    plugin._state["dead_seed_watch"]["dead"] = {
        "since": (now - timedelta(minutes=31)).isoformat(), "progress": 0,
    }
    plugin._save_fallback_candidate(dead["media_key"], {
        "site": {"id": "b", "name": "Site B"},
        "rule": {"id": "rb", "name": "Task B", "publish_age_to_minutes": 30},
        "item": fallback,
        "url_key": "fallback-url-key",
        "now": now - timedelta(hours=2),
    })

    class FailoverTasks:
        def __init__(self):
            self.added = []
            self.deleted = []

        def add_torrent(self, **kwargs):
            self.added.append(kwargs)
            return True, ["LIVE"]

        def delete_torrents(self, ids, delete_file=False):
            self.deleted.append((ids, delete_file))
            return True

    adapter = FailoverTasks()
    service = type("Service", (), {"instance": adapter})()
    torrents = [{
        "hash": "dead", "name": dead["title"], "progress": 0.1, "amount_left": 100,
        "dlspeed": 0, "num_seeds": 0,
    }]
    assert plugin._monitor_dead_seeds(service, torrents) == 1
    assert [row["content"] for row in adapter.added] == [fallback["enclosure"]]
    assert adapter.deleted == [(["dead"], True)]
    assert "live" in plugin._state["managed"]
    assert plugin._state["dedup_records"][dead["media_key"]]["title"] == fallback["title"]


def test_task_label_recovers_managed_torrent_when_qb_name_differs(plugin_module, monkeypatch):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({
        "downloader": "main-qb",
        "sites": [{"id": "a", "name": "A", "rss_rules": [{"id": "r", "name": "A任务"}]}],
    })

    class Tasks:
        def get_torrents(self):
            return [{"hash": "RECOVERED", "name": "Torrent internal name", "tags": "A任务", "progress": 0.2}], False

    service = type("Service", (), {"instance": Tasks()})()
    monkeypatch.setattr(plugin, "_qb_service", lambda *_args, **_kwargs: (service, None))
    rows, error = plugin._site_torrents(plugin._sites[0])
    assert error is None
    assert [row["hash"] for row in rows] == ["RECOVERED"]
    assert plugin._state["managed"]["recovered"]["recovered"] is True


def test_unknown_promotion_is_allowed_without_crawling_detail_page(plugin_module, monkeypatch):
    now = datetime.now(timezone.utc)
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({
        "sites": [{
            "id": "a", "name": "A",
            "rss_rules": [{
                "id": "r", "name": "A任务", "url": "https://a.example/rss",
                "promotion": "free_or_2xfree", "publish_age_from_minutes": 0,
                "publish_age_to_minutes": 30,
            }],
        }],
    })

    class Feed:
        def parse(self, **_kwargs):
            return [{
                "title": "New Show S01E01 1080P", "enclosure": "https://a.example/download/1",
                "published_at": now - timedelta(minutes=5),
            }]

    monkeypatch.setattr(plugin_module, "RssHelper", Feed)
    monkeypatch.setattr(plugin, "_fetch_detail_promotion", lambda *_args, **_kwargs: pytest.fail("detail page crawled"))
    downloader = FakeDownloader()
    service = type("Service", (), {"instance": downloader})()
    monkeypatch.setattr(plugin, "_qb_service", lambda *_args, **_kwargs: (service, None))
    result = plugin.run_rss("a")
    assert result["added"] == 1
    assert result["promotion_unknown_allowed"] == 1
    assert plugin._state["site_stats"]["a"]["fetched"] == 1
    assert plugin._state["site_stats"]["a"]["added"] == 1
    plugin.run_rss("a")
    assert plugin._state["site_stats"]["a"]["fetched"] == 1
    assert plugin._state["site_stats"]["a"]["added"] == 0


def test_pending_plugin_task_is_reconciled_and_only_managed_tasks_are_shown(plugin_module, monkeypatch):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"downloader": "main-qb", "sites": [{"id": "a", "name": "A"}]})
    plugin._state["pending_managed"] = [{
        "site_id": "a", "site_name": "A", "rule_name": "追新", "title": "Show S01E01 1080P",
        "tags": ["追新"], "resolution": "1080P", "promotion": "normal", "free_until": None,
    }]

    class Tasks:
        def get_torrents(self):
            return [
                {"hash": "PLUGIN", "name": "Show S01E01 1080P", "tags": "追新", "progress": 0.5},
                {"hash": "OTHER", "name": "Other task", "tags": "其他", "progress": 1},
            ], False

    service = type("Service", (), {"instance": Tasks()})()
    monkeypatch.setattr(plugin, "_qb_service", lambda *_args, **_kwargs: (service, None))
    rows, error = plugin._site_torrents(plugin._sites[0])
    assert error is None
    assert [row["hash"] for row in rows] == ["PLUGIN"]
    assert "plugin" in plugin._state["managed"]
    assert plugin._state["pending_managed"] == []


def test_unconfirmed_qb_submission_releases_processed_url_for_retry(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    link = "https://tracker.example/download.php?id=missing"
    url_key = plugin_module.hashlib.sha1(link.encode("utf-8")).hexdigest()
    plugin._state["processed_urls"][url_key] = datetime.now(timezone.utc).isoformat()
    plugin._state["pending_managed"] = [{
        "site_id": "a", "rule_name": "追新", "title": "Missing S01E01 2160P",
        "link": link, "url_key": url_key, "existing_hashes": [], "confirm_attempts": 2,
    }]
    service = type("Service", (), {"instance": object()})()

    plugin._reconcile_pending_managed(service, [])

    assert plugin._state["pending_managed"] == []
    assert url_key not in plugin._state["processed_urls"]
    assert plugin._state["history"][-1]["event"] == "retry"


def test_task_name_cannot_be_empty_or_contain_ascii_comma(plugin_module):
    with pytest.raises(ValueError, match="任务名称不能为空"):
        plugin_module.SettingsPayload(sites=[{"name": "A", "rss_rules": [{"name": " "}]}])
    with pytest.raises(ValueError, match="任务名称不能包含英文逗号"):
        plugin_module.SettingsPayload(sites=[{"name": "A", "rss_rules": [{"name": "电影,追新"}]}])


def test_site_name_cannot_be_empty(plugin_module):
    with pytest.raises(ValueError, match="站点名称不能为空"):
        plugin_module.SettingsPayload(sites=[{"name": " "}])


def test_range_start_cannot_exceed_end(plugin_module):
    with pytest.raises(ValueError, match="发种时间范围起点不能大于终点"):
        plugin_module.SettingsPayload(
            sites=[{"name": "A", "rss_rules": [{
                "name": "R1",
                "publish_age_from_value": 2,
                "publish_age_from_unit": "hours",
                "publish_age_to_value": 30,
                "publish_age_to_unit": "minutes",
            }]}]
        )


def test_size_range_validation_compares_different_units(plugin_module):
    with pytest.raises(ValueError, match="文件大小范围起点不能大于终点"):
        plugin_module.SettingsPayload(
            sites=[{"name": "A", "rss_rules": [{
                "name": "R1",
                "size_from_value": 2,
                "size_from_unit": "gib",
                "size_to_value": 1500,
                "size_to_unit": "mib",
            }]}]
        )


def test_state_save_failure_does_not_leave_rss_job_marked_running(plugin_module, monkeypatch):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    monkeypatch.setattr(plugin, "_qb_service", lambda *_args, **_kwargs: (None, "qB 离线"))
    monkeypatch.setattr(plugin, "_save_state", lambda: (_ for _ in ()).throw(RuntimeError("storage offline")))

    first = plugin.run_rss()
    second = plugin.run_rss()

    assert first["error"] == "qB 离线"
    assert second["error"] == "qB 离线"
    assert plugin._running_job_status() == {}


def test_stale_job_lease_allows_next_run_and_old_run_cannot_clear_it(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    plugin._job_timeouts["rss"] = 1
    old_token, _elapsed = plugin._start_job("rss", None)
    plugin._running_jobs["rss"]["started_monotonic"] -= 2

    new_token, elapsed = plugin._start_job("rss", "site-a")
    plugin._finish_job("rss", old_token)

    assert new_token and new_token != old_token
    assert elapsed == 0
    status = plugin._running_job_status()
    assert status["rss"]["site_id"] == "site-a"
    plugin._finish_job("rss", new_token)
    assert plugin._running_job_status() == {}


def test_active_job_is_still_skipped_before_lease_timeout(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})
    token, _elapsed = plugin._start_job("free_monitor", None)

    next_token, elapsed = plugin._start_job("free_monitor", None)

    assert next_token is None
    assert elapsed >= 0
    plugin._finish_job("free_monitor", token)


def test_flush_reuses_one_qb_snapshot_for_all_adds(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"highest_resolution_dedup": False})
    now = datetime.now(timezone.utc)

    class CountingDownloader:
        def __init__(self):
            self.calls = 0
            self.added = 0

        def get_torrents(self):
            self.calls += 1
            return [], False

        def add_torrent(self, **_kwargs):
            self.added += 1
            return True, [f"H{self.added}"]

    downloader = CountingDownloader()
    service = type("Service", (), {"instance": downloader})()
    site, rule = {"id": "a", "name": "A"}, {"id": "r", "name": "Task"}
    plugin._pending_candidates = [
        {
            "site": site, "rule": rule, "now": now, "url_key": f"k{index}",
            "item": plugin_module.normalize_item(
                {"title": f"Show S01E0{index} 1080p", "enclosure": f"https://x/{index}"}, now
            ),
        }
        for index in range(1, 4)
    ]
    result = plugin._flush_pending_candidates(service)
    assert result["added"] == 3
    assert downloader.calls == 1
    assert set(plugin._state["managed"]) == {"h1", "h2", "h3"}


def test_rss_feeds_are_fetched_in_parallel(plugin_module, monkeypatch):
    import threading as _threading
    import time as _time

    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({
        "rss_parallel": 4,
        "sites": [{
            "id": "a", "name": "A",
            "rss_rules": [{"id": f"r{i}", "name": f"T{i}", "url": f"https://a.example/rss{i}"} for i in range(4)],
        }],
    })
    active = {"now": 0, "peak": 0}
    lock = _threading.Lock()

    class SlowFeed:
        def parse(self, **_kwargs):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            _time.sleep(0.2)
            with lock:
                active["now"] -= 1
            return []

    monkeypatch.setattr(plugin_module, "RssHelper", SlowFeed)
    service = type("Service", (), {"instance": FakeDownloader()})()
    monkeypatch.setattr(plugin, "_qb_service", lambda *_args, **_kwargs: (service, None))
    started = _time.monotonic()
    result = plugin.run_rss()
    assert "error" not in result
    assert active["peak"] == 4
    assert _time.monotonic() - started < 0.6


def test_new_torrent_is_force_started_and_reannounced(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({})

    class Client:
        def __init__(self):
            self.calls = []

        def torrents_set_force_start(self, enable, torrent_hashes):
            self.calls.append(("force", enable, torrent_hashes))

        def torrents_reannounce(self, torrent_hashes):
            self.calls.append(("reannounce", torrent_hashes))

    downloader = FakeDownloader()
    downloader.qbc = Client()
    service = type("Service", (), {"instance": downloader})()
    item = plugin_module.normalize_item({"title": "Show S01E01 2160p", "enclosure": "https://x/1"})
    assert plugin._add_item({"id": "a", "name": "A"}, {"id": "r", "name": "T"}, item, service)
    assert downloader.qbc.calls == [("force", True, ["abc123"]), ("reannounce", ["abc123"])]


def test_stalled_new_torrent_is_reannounced_within_window(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"reannounce_window_minutes": 10})
    now = datetime.now().astimezone()
    plugin._state["managed"] = {
        "new": {"site_id": "a", "title": "N", "added_at": (now - timedelta(minutes=2)).isoformat()},
        "old": {"site_id": "a", "title": "O", "added_at": (now - timedelta(hours=1)).isoformat()},
        "fast": {"site_id": "a", "title": "F", "added_at": now.isoformat()},
    }

    class Client:
        def __init__(self):
            self.hashes = []

        def torrents_reannounce(self, torrent_hashes):
            self.hashes.extend(torrent_hashes)

    instance = type("I", (), {})()
    instance.client = Client()
    service = type("Service", (), {"instance": instance})()
    torrents = [
        {"hash": "new", "progress": 0, "amount_left": 1, "dlspeed": 0, "num_seeds": 0, "state": "stalledDL"},
        {"hash": "old", "progress": 0, "amount_left": 1, "dlspeed": 0, "num_seeds": 0, "state": "stalledDL"},
        {"hash": "fast", "progress": 0.1, "amount_left": 1, "dlspeed": 9000, "num_seeds": 5, "state": "downloading"},
    ]
    assert plugin._reannounce_new_torrents(service, torrents) == 1
    assert instance.client.hashes == ["new"]


def test_best_version_wait_defers_fresh_release_but_respects_age_window(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"best_version_wait_minutes": 10, "rss_interval_minutes": 5})
    now = datetime.now().astimezone()
    item = plugin_module.normalize_item({
        "title": "Show S01E01 1080p", "enclosure": "https://x/1", "pubdate": now - timedelta(minutes=3),
    }, now)
    site = {"id": "a", "name": "A"}
    record = {"site": site, "rule": {"id": "r", "name": "T"}, "item": item, "now": now}
    assert plugin._should_wait_for_better(record) is True
    # 规则只接受 6 分钟内的种子：下一轮就会超出范围，必须立即下载。
    record["rule"] = {"id": "r", "name": "T", "publish_age_to_value": 6, "publish_age_to_unit": "minutes"}
    assert plugin._should_wait_for_better(record) is False
    record["rule"] = {"id": "r", "name": "T"}
    record["item"] = {**item, "pubdate": now - timedelta(minutes=11)}
    assert plugin._should_wait_for_better(record) is False


def test_save_state_prunes_fallbacks_dedup_and_stale_managed(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"dead_seed_wait_minutes": 120})
    now = datetime.now().astimezone()
    old_ts = (now - timedelta(days=40)).isoformat()
    recent_ts = (now - timedelta(hours=2)).isoformat()
    plugin._state["dead_seed_fallbacks"] = {
        "expired": [{"url_key": "u1", "saved_at": old_ts, "item": {"title": "Old", "description": "big"}}],
        "fresh": [{"url_key": "u2", "saved_at": recent_ts, "item": {"title": "New", "description": "big html"}}],
    }
    plugin._state["dedup_records"] = {
        "old_key": {"title": "Old", "updated_at": old_ts},
        "new_key": {"title": "New", "updated_at": recent_ts},
    }
    plugin._state["managed"] = {
        "alive": {"site_id": "a", "title": "Alive", "added_at": old_ts},
        "gone_old": {"site_id": "a", "title": "GoneOld", "added_at": old_ts},
        "gone_recent": {"site_id": "a", "title": "GoneRecent", "added_at": now.isoformat()},
    }
    removed = plugin._prune_stale_managed([{"hash": "alive"}])
    assert removed == 1
    assert set(plugin._state["managed"].keys()) == {"alive", "gone_recent"}

    plugin._save_state()
    assert list(plugin._state["dead_seed_fallbacks"].keys()) == ["fresh"]
    assert "description" not in plugin._state["dead_seed_fallbacks"]["fresh"][0]["item"]
    assert list(plugin._state["dedup_records"].keys()) == ["new_key"]


def test_dedup_does_not_pause_or_merge_ambiguous_bare_season_episodes(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"highest_resolution_dedup": True})
    now = datetime.now().astimezone().isoformat()
    plugin._state["managed"] = {
        "h1": {"site_id": "a", "title": "后会友期.I.Miss.You.S01.2026.1080p.MGTV.WEB-DL.H265.AAC-ADWeb", "added_at": now, "recovered": True},
        "h2": {"site_id": "a", "title": "后会友期.I.Miss.You.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-ADWeb", "added_at": now, "recovered": True},
    }
    paused = []
    deleted = []

    class Inst:
        def get_torrents(self):
            return [
                {"hash": "h1", "name": "后会友期.I.Miss.You.S01.2026.1080p.MGTV.WEB-DL.H265.AAC-ADWeb", "progress": 0.2, "amount_left": 100, "size": 1000, "tags": "A"},
                {"hash": "h2", "name": "后会友期.I.Miss.You.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-ADWeb", "progress": 1.0, "amount_left": 0, "size": 2000, "tags": "A"},
            ], False

        def pause_torrents(self, ids):
            paused.extend(ids)
            return True

        def delete_torrents(self, ids, delete_file=False):
            deleted.extend(ids)
            return True

    service = type("Service", (), {"instance": Inst()})()
    assert plugin._deduplicate_managed_torrents(service) == 0
    assert paused == []
    assert deleted == []


def test_torrent_matches_title_handles_pt_subtitle_and_dot_names(plugin_module):
    cls = plugin_module.BrushFlowTracker
    rss_title = "[综艺]I Miss You S01E19 Immersive 2026 1080p MGTV WEB-DL H265 AAC-ADWeb[后会友期 第一季 沉浸版 第11期（上）]"
    qb_name = "后会友期.I.Miss.You.S01.2026.1080p.MGTV.WEB-DL.H265.AAC-ADWeb"
    assert cls._torrent_matches_title(qb_name, rss_title) is True
    # 不同分辨率不应误匹配
    qb_4k = "后会友期.I.Miss.You.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-ADWeb"
    assert cls._torrent_matches_title(qb_4k, rss_title) is False


def test_resolution_only_upgrade_skips_same_res_and_allows_4k_after_1080p_done(plugin_module):
    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"highest_resolution_dedup": True, "resolution_only_upgrade": True})
    ep_1080 = plugin_module.normalize_item({"title": "Show.S01E01.1080p.WEB-DL.x264-A", "size": 1_000_000_000, "enclosure": "u1"})
    ep_1080_bigger = plugin_module.normalize_item({"title": "Show.S01E01.1080p.WEB-DL.H265-B", "size": 1_500_000_000, "enclosure": "u2"})
    ep_4k = plugin_module.normalize_item({"title": "Show.S01E01.2160p.WEB-DL.H265-C", "size": 4_000_000_000, "enclosure": "u3"})
    plugin._state["dedup_records"][ep_1080["media_key"]] = {
        "title": ep_1080["title"],
        "resolution": ep_1080["resolution"],
        "resolution_rank": ep_1080["resolution_rank"],
        "quality_rank": ep_1080["quality_rank"],
        "size": ep_1080["size"],
        "completed": True,
    }
    # 同分辨率即使更大也不洗版
    assert plugin._site_dedup_allows("a", ep_1080_bigger) is False
    # 即使 1080P 已完成，更高分辨率 4K 仍允许下载
    assert plugin._site_dedup_allows("a", ep_4k) is True


def test_activate_dead_seed_fallback_keeps_state_json_serializable(plugin_module):
    import json
    from datetime import datetime, timezone

    plugin = plugin_module.BrushFlowTracker()
    plugin.init_plugin({"highest_resolution_dedup": True, "avoid_dead_seeds": True})
    key = "show:s01e01"
    plugin._state["dead_seed_fallbacks"][key] = [
        {
            "site": {"id": "s1", "name": "SiteA"},
            "rule": {"id": "r1", "name": "RuleA"},
            "item": {
                "title": "Show.S01E01.2160p.WEB-DL.H265-A",
                "enclosure": "https://example.com/1.torrent",
                "size": 4_000_000_000,
                "resolution": "4K",
                "resolution_rank": 400,
                "quality_rank": 100,
                "media_key": key,
                "promotion": "free",
                "promotion_known": True,
                "seeders": 10,
                "pubdate": "2026-12-31T10:00:00+08:00",
                "free_until": "2027-01-01T10:00:00+08:00",
            },
            "url_key": "u1",
            "saved_at": "2026-12-31T10:01:00+08:00",
        },
        {
            "site": {"id": "s2", "name": "SiteB"},
            "rule": {"id": "r2", "name": "RuleB"},
            "item": {
                "title": "Show.S01E01.1080p.WEB-DL.H264-B",
                "enclosure": "https://example.com/2.torrent",
                "size": 1_500_000_000,
                "resolution": "1080P",
                "resolution_rank": 200,
                "quality_rank": 50,
                "media_key": key,
                "promotion": "free",
                "promotion_known": True,
                "seeders": 5,
                "pubdate": "2026-12-31T10:00:00+08:00",
                "free_until": "2027-01-01T10:00:00+08:00",
            },
            "url_key": "u2",
            "saved_at": "2026-12-31T10:01:00+08:00",
        },
    ]
    plugin._add_item = lambda site, rule, item, service: True
    assert plugin._activate_dead_seed_fallback(object(), {"media_key": key}) is True
    # Remaining fallback row must remain pure JSON-serializable strings (no raw datetime)
    remaining = plugin._state["dead_seed_fallbacks"][key]
    assert len(remaining) == 1
    assert isinstance(remaining[0]["item"]["pubdate"], str)
    assert isinstance(remaining[0]["item"]["free_until"], str)
    json.dumps(plugin._state)
    # Even if a raw datetime somehow enters state, _save_state sanitizes it before saving
    plugin._state["dead_seed_fallbacks"][key][0]["item"]["pubdate"] = datetime.now(timezone.utc)
    saved = {}
    plugin.save_data = lambda k, v: saved.setdefault(k, json.dumps(v))
    plugin._save_state()
    assert plugin.STATE_KEY in saved
