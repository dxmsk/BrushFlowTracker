"""MoviePilot v2 刷流追新插件。"""

from __future__ import annotations

import copy
import hashlib
import re
import threading
import time
import traceback
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from html import unescape
from types import SimpleNamespace
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from app import schemas
from app.helper.downloader import DownloaderHelper
from app.helper.rss import RssHelper
from app.helper.thread import ThreadHelper
from app.log import logger
from app.plugins import _PluginBase
from app.scheduler import Scheduler

from .core import (
    detect_resolution,
    first_cleanup_rule,
    is_ambiguous_season_release,
    item_preference,
    item_preference_with_availability,
    isoformat,
    match_rule,
    normalize_item,
    parse_datetime,
    split_terms,
)
from .models import DownloaderTestPayload, RunPayload, SettingsPayload


class _CustomQBAdapter:
    """把 qbittorrent-api 的对象转换为插件现有的 MoviePilot 下载器接口。"""

    def __init__(self, client: Any, save_path: str = ""):
        self.client = client
        self.save_path = save_path

    @staticmethod
    def _value(item: Any, key: str, default: Any = None) -> Any:
        try:
            if hasattr(item, "get"):
                value = item.get(key)
                return default if value is None else value
        except Exception:
            pass
        return getattr(item, key, default)

    def get_torrents(self, tags: Optional[str] = None):
        try:
            kwargs = {"tag": tags} if tags else {}
            rows = list(self.client.torrents_info(**kwargs) or [])
            result = []
            for row in rows:
                data = {}
                for key in (
                    "hash", "name", "size", "total_size", "progress", "state", "ratio",
                    "seeding_time", "dlspeed", "upspeed", "added_on", "amount_left", "tags",
                    "num_seeds", "num_complete", "num_incomplete", "num_leechs",
                ):
                    data[key] = self._value(row, key)
                result.append(data)
            return result, False
        except Exception as err:
            logger.warning(f"刷流追新自定义 qB 查询任务失败：{err}")
            return [], True

    def add_torrent(self, content: str, tag: str = ""):
        try:
            kwargs = {"urls": content, "tags": tag or None}
            if self.save_path:
                kwargs["save_path"] = self.save_path
            response = self.client.torrents_add(**kwargs)
            hashes = self._value(response, "added_torrent_ids", []) or []
            if isinstance(hashes, str):
                hashes = [hashes]
            hashes = [str(value) for value in hashes if value]
            text = str(response or "").casefold()
            return bool(hashes or "ok" in text or "added" in text), hashes
        except Exception as err:
            logger.warning(f"刷流追新自定义 qB 添加任务失败：{err}")
            return False, []

    def delete_torrents(self, ids: List[str], delete_file: bool = False):
        try:
            self.client.torrents_delete(torrent_hashes=ids, delete_files=bool(delete_file))
            return True
        except Exception as err:
            logger.warning(f"刷流追新自定义 qB 删除任务失败：{err}")
            return False

    def pause_torrents(self, ids: List[str]):
        try:
            self.client.torrents_pause(torrent_hashes=ids)
            return True
        except Exception as err:
            logger.warning(f"刷流追新自定义 qB 暂停任务失败：{err}")
            return False

    def resume_torrents(self, ids: List[str]):
        try:
            self.client.torrents_resume(torrent_hashes=ids)
            return True
        except Exception as err:
            logger.warning(f"刷流追新自定义 qB 恢复任务失败：{err}")
            return False


class BrushFlowTracker(_PluginBase):
    """使用一个 qBittorrent 连接管理多站点 RSS 追新与刷流任务。"""

    plugin_name = "刷流追新"
    plugin_desc = "多站点 RSS 选种、最高画质去重、免费期监控与顺序删种"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/seed.png"
    plugin_version = "1.1.28"
    plugin_author = "Codex"
    author_url = "https://github.com/openai"
    plugin_config_prefix = "brushflowtracker_"
    plugin_order = 22
    auth_level = 2

    STATE_KEY = "runtime_state"

    def init_plugin(self, config: dict = None) -> None:
        """读取配置、补齐稳定标识并恢复持久化运行状态。"""
        raw_config = config or {}
        normalized = self._normalize_config(raw_config)
        self._enabled = normalized["enabled"]
        self._show_sidebar_nav = normalized["show_sidebar_nav"]
        self._downloader = normalized["downloader"]
        self._downloader_mode = normalized.get("downloader_mode", "moviepilot")
        self._highest_resolution_dedup = normalized["highest_resolution_dedup"]
        self._resolution_only_upgrade = normalized["resolution_only_upgrade"]
        self._avoid_dead_seeds = normalized["avoid_dead_seeds"]
        self._dead_seed_wait_minutes = normalized["dead_seed_wait_minutes"]
        self._dead_seed_min_seeders = normalized["dead_seed_min_seeders"]
        self._dead_seed_delete_files = normalized["dead_seed_delete_files"]
        self._fast_start = normalized["fast_start"]
        self._reannounce_window_minutes = normalized["reannounce_window_minutes"]
        self._rss_parallel = normalized["rss_parallel"]
        self._best_version_wait_minutes = normalized["best_version_wait_minutes"]
        self._rss_interval_minutes = normalized["rss_interval_minutes"]
        self._free_monitor_interval_minutes = normalized["free_monitor_interval_minutes"]
        self._cleanup_interval_minutes = normalized["cleanup_interval_minutes"]
        self._request_timeout_seconds = normalized["request_timeout_seconds"]
        self._history_limit = normalized["history_limit"]
        self._sites = normalized["sites"]
        self._config = normalized
        self._site_auth_cache = {}
        # Do not replace these guards during a settings reload: MoviePilot can
        # still hold a bound method for a job that was submitted before reload.
        if not hasattr(self, "_job_guard"):
            self._job_guard = threading.Lock()
            self._running_jobs: Dict[str, Dict[str, Any]] = {}
        if not hasattr(self, "_state_save_lock"):
            self._state_save_lock = threading.Lock()
        rss_rule_count = sum(len(site.get("rss_rules") or []) for site in self._sites)
        self._job_timeouts = {
            "rss": max(300, self._request_timeout_seconds * max(5, rss_rule_count)),
            "free_monitor": max(120, self._request_timeout_seconds * 3),
            "cleanup": max(120, self._request_timeout_seconds * 3),
        }
        if not hasattr(self, "_torrent_cache_lock"):
            self._torrent_cache_lock = threading.Lock()
            self._torrent_cache: Dict[str, Any] = {
                "signature": None, "loaded_monotonic": 0.0, "torrents": [], "failed": True,
            }
        if not hasattr(self, "_custom_qb_cache_lock"):
            self._custom_qb_cache_lock = threading.Lock()
            self._custom_qb_cache: Dict[str, Any] = {
                "signature": None, "loaded_monotonic": 0.0, "service": None,
            }
        if not hasattr(self, "_downloader_options_cached"):
            self._downloader_options_cached: List[Dict[str, str]] = []
            self._downloader_options_cached_at = 0.0
        # Saving settings re-enters init_plugin on the same instance. Reuse the
        # in-memory runtime state instead of reading and rebuilding a large JSON
        # document on every save.
        state = getattr(self, "_state", None) or self.get_data(self.STATE_KEY) or {}
        self._state = {
            "dedup_records": dict(state.get("dedup_records") or {}),
            "processed_urls": dict(state.get("processed_urls") or {}),
            "managed": dict(state.get("managed") or {}),
            "pending_managed": list(state.get("pending_managed") or []),
            "history": list(state.get("history") or []),
            "site_stats": dict(state.get("site_stats") or {}),
            "last_runs": dict(state.get("last_runs") or {}),
            "dead_seed_urls": dict(state.get("dead_seed_urls") or {}),
            "dead_seed_watch": dict(state.get("dead_seed_watch") or {}),
            "dead_seed_fallbacks": dict(state.get("dead_seed_fallbacks") or {}),
        }
        if self._highest_resolution_dedup and self._migrate_managed_dedup_records():
            self._save_state()
        if raw_config != normalized:
            self.update_config(normalized)

    def get_state(self) -> bool:
        """返回插件是否启用。"""
        return bool(getattr(self, "_enabled", False))

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        """声明使用 Vue 联邦组件渲染插件界面。"""
        return "vue", "dist/assets"

    def get_sidebar_nav(self) -> List[Dict[str, Any]]:
        """在整理分组注册刷流追新首页入口。"""
        if not self.get_state() or not self._show_sidebar_nav:
            return []
        return [
            {
                "nav_key": "main",
                "title": "刷流追新",
                "icon": "mdi-rss-box",
                "section": "organize",
                "permission": "manage",
                "order": 46,
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """注册可独立配置间隔的 RSS、免费期和删种服务。"""
        if not self.get_state():
            return []
        return [
            {
                "id": "RssRefresh",
                "name": "刷流追新 - RSS 刷新",
                "trigger": "interval",
                "func": self.run_rss,
                "kwargs": {"minutes": self._rss_interval_minutes},
            },
            {
                "id": "FreeMonitor",
                "name": "刷流追新 - 免费期监控",
                "trigger": "interval",
                "func": self.monitor_free_expiry,
                "kwargs": {"minutes": self._free_monitor_interval_minutes},
            },
            {
                "id": "Cleanup",
                "name": "刷流追新 - 自动删种",
                "trigger": "interval",
                "func": self.run_cleanup,
                "kwargs": {"minutes": self._cleanup_interval_minutes},
            },
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """注册首页和配置页所需的受保护 API。"""
        return [
            {"path": "/status", "endpoint": self.get_status, "methods": ["GET"], "auth": "bear", "summary": "获取刷流追新状态"},
            {"path": "/tasks", "endpoint": self.get_tasks, "methods": ["GET"], "auth": "bear", "summary": "获取 qBittorrent 托管任务"},
            {"path": "/settings", "endpoint": self.save_settings, "methods": ["POST"], "auth": "bear", "summary": "保存刷流追新设置"},
            {"path": "/run", "endpoint": self.run_now, "methods": ["POST"], "auth": "bear", "summary": "立即执行任务"},
            {"path": "/test-downloader", "endpoint": self.test_downloader, "methods": ["POST"], "auth": "bear", "summary": "测试 qBittorrent"},
        ]

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回 Vue 配置组件的初始配置。"""
        return [], self._config

    def get_page(self) -> List[dict]:
        """详情页面由 Vue 组件通过 API 自行加载。"""
        return []

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """当前插件不注册消息命令。"""
        return []

    def stop_service(self) -> None:
        """插件没有自建线程池，后台任务由宿主调度器统一回收。"""

    def get_status(
        self,
        site_id: Optional[str] = None,
        include_tasks: bool = True,
        include_downloaders: bool = True,
    ) -> schemas.Response:
        """返回全局配置、站点统计和指定站点的 qBittorrent 任务。"""
        sites = [self._site_summary(site) for site in self._sites]
        selected_id = site_id or (sites[0]["id"] if sites else None)
        selected = self._find_site(selected_id)
        tasks: List[Dict[str, Any]] = []
        downloader_error = None
        if selected and include_tasks:
            tasks, downloader_error = self._site_torrents(selected)
            sites = [self._site_summary(site) for site in self._sites]
        return schemas.Response(
            success=True,
            data={
                "settings": self._config,
                "sites": sites,
                "selected_site": selected,
                "tasks": tasks,
                "history": [row for row in reversed(self._state["history"]) if not selected_id or row.get("site_id") == selected_id][:100],
                "downloaders": self._downloader_options() if include_downloaders else [],
                "downloader_error": downloader_error,
                "managed_count": len(self._state["managed"]),
                "dedup_count": len(self._state["dedup_records"]),
                "running_jobs": self._running_job_status(),
                "last_runs": dict(self._state.get("last_runs") or {}),
            },
        )

    def get_tasks(self, site_id: Optional[str] = None, force: bool = False) -> schemas.Response:
        """独立读取实时 qB 任务，使页面和设置无需等待下载器响应。"""
        selected_id = site_id or (self._sites[0]["id"] if self._sites else None)
        selected = self._find_site(selected_id)
        tasks: List[Dict[str, Any]] = []
        downloader_error = None
        if selected:
            tasks, downloader_error = self._site_torrents(selected, force=force)
        return schemas.Response(
            success=True,
            data={
                "tasks": tasks,
                "downloader_error": downloader_error,
                "sites": [self._site_summary(site) for site in self._sites],
            },
        )

    def save_settings(self, payload: SettingsPayload) -> schemas.Response:
        """校验并保存全部全局与站点设置，同时重建宿主定时任务。"""
        config = self._normalize_config(payload.model_dump())
        self.update_config(config)
        self.init_plugin(config)
        try:
            ThreadHelper().submit(self._refresh_scheduler)
        except Exception as err:
            logger.warning(f"刷流追新提交定时任务重建失败，将在插件重载后生效：{str(err)}")
        # 保存接口只返回本地数据，不再同步查询 qB。旧版这里查询一次，
        # 前端随后又查询一次，是保存操作明显迟缓的主要原因。
        status = self.get_status(include_tasks=False, include_downloaders=False)
        return schemas.Response(success=True, message="设置已保存", data=status.data)

    def _refresh_scheduler(self) -> None:
        try:
            Scheduler().update_plugin_job(self.__class__.__name__)
        except Exception as err:
            logger.warning(f"刷流追新重建定时任务失败，将在插件重载后生效：{str(err)}")

    def run_now(self, payload: RunPayload) -> schemas.Response:
        """将指定维护操作提交到 MoviePilot 后台线程。"""
        functions = {
            "rss": self.run_rss,
            "free_monitor": self.monitor_free_expiry,
            "cleanup": self.run_cleanup,
        }
        ThreadHelper().submit(functions[payload.operation], payload.site_id)
        return schemas.Response(success=True, message="任务已提交", data={"operation": payload.operation})

    def test_downloader(self, payload: DownloaderTestPayload) -> schemas.Response:
        """验证全局选择的服务确实是可用的 qBittorrent。"""
        test_config = dict(self._config)
        test_config.update(payload.model_dump(exclude_unset=True))
        service, error = self._qb_service(payload.downloader or None, test_config)
        if error:
            return schemas.Response(success=False, message=error)
        torrents, failed = service.instance.get_torrents()
        if failed:
            return schemas.Response(success=False, message="qBittorrent 查询失败，请检查连接配置")
        return schemas.Response(success=True, message="qBittorrent 连接正常", data={"torrent_count": len(torrents or [])})

    def run_rss(self, site_id: Optional[str] = None) -> Dict[str, Any]:
        """抓取启用站点的 RSS，筛选并添加符合条件的种子。"""
        job_token, elapsed = self._start_job("rss", site_id)
        if not job_token:
            logger.info(f"刷流追新 RSS 任务仍在运行（{elapsed} 秒），本轮跳过")
            return {"skipped": True, "running_seconds": elapsed}
        started = datetime.now().astimezone()
        summary = Counter()
        executor = None
        try:
            service, error = self._qb_service()
            if error:
                raise RuntimeError(error)
            target_sites = self._target_sites(site_id)
            # 1. 并行发出所有 RSS 请求并尽快收集结果（单个慢站不拖死整批）。
            executor, futures = self._start_rss_prefetch(target_sites)
            prefetched = self._collect_rss_prefetch(futures)
            self._pending_candidates = []
            site_results: Dict[str, Counter] = {}
            for site in target_sites:
                site_result = self._scan_site(site, service, defer_add=True, prefetched=prefetched)
                site_results[site["id"]] = site_result
                summary.update(site_result)
            # 2. 优先把本轮命中的新种立刻加进 qB 抢首发，再做存量去重与未起速重汇报。
            summary.update(self._flush_pending_candidates(service))
            if self._highest_resolution_dedup:
                summary["replaced"] += self._deduplicate_managed_torrents(service, site_id)
            else:
                self._reconcile_pending_managed(service)
            if self._reannounce_window_minutes > 0 and hasattr(service.instance, "get_torrents"):
                torrents, failed = service.instance.get_torrents()
                if not failed:
                    summary["reannounced"] += self._reannounce_new_torrents(service, torrents)
            for site in target_sites:
                self._update_site_rss_stats(site["id"], site_results.get(site["id"], Counter()))
            self._record_run("rss", site_id, started, dict(summary), None)
            logger.info(f"刷流追新 RSS 完成：读取 {summary['fetched']}，命中 {summary['matched']}，添加 {summary['added']}")
            return dict(summary)
        except Exception as err:
            self._record_run("rss", site_id, started, dict(summary), str(err))
            logger.error(f"刷流追新 RSS 任务失败：{str(err)}\n{traceback.format_exc()}")
            return {**dict(summary), "error": str(err)}
        finally:
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            self._finish_job("rss", job_token)

    def _fetch_rule_items(self, site: Dict[str, Any], rule: Dict[str, Any]) -> List[Any]:
        """抓取一条 RSS 任务的原始条目；过期或解析失败时抛出异常。"""
        auth_site = self._rule_auth_site(site, rule)
        raw_items = RssHelper().parse(
            url=self._rss_url(rule["url"], auth_site),
            proxy=bool(auth_site.get("use_proxy")),
            timeout=self._request_timeout_seconds,
            ua=auth_site.get("user_agent") or None,
        )
        if raw_items is None:
            raise RuntimeError("RSS 地址已过期")
        if raw_items is False:
            raise RuntimeError("RSS 获取或解析失败")
        return list(raw_items or [])

    def _start_rss_prefetch(self, sites: List[Dict[str, Any]]) -> Tuple[Optional[Any], Dict[Tuple[str, str], Any]]:
        """在线程池中并行抓取所有启用的 RSS 任务。"""
        jobs = [
            (site, rule)
            for site in sites
            for rule in site.get("rss_rules") or []
            if rule.get("enabled") and rule.get("url")
        ]
        workers = min(int(getattr(self, "_rss_parallel", 4) or 1), len(jobs))
        if workers <= 1:
            return None, {}
        from concurrent.futures import ThreadPoolExecutor

        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bft-rss")
        futures = {
            (site["id"], str(rule.get("id"))): executor.submit(self._fetch_rule_items, site, rule)
            for site, rule in jobs
        }
        return executor, futures

    def _collect_rss_prefetch(self, futures: Dict[Tuple[str, str], Any]) -> Dict[Tuple[str, str], Tuple[bool, Any]]:
        results: Dict[Tuple[str, str], Tuple[bool, Any]] = {}
        # 追新优先：整体等待上限紧贴单次请求超时，避免个别超时站点拖慢其他站点加种。
        deadline = time.monotonic() + self._request_timeout_seconds + 3
        for key, future in futures.items():
            try:
                results[key] = (True, future.result(timeout=max(0.5, deadline - time.monotonic())))
            except Exception as err:
                results[key] = (False, err if str(err) else RuntimeError("RSS 抓取超时"))
        return results

    def monitor_free_expiry(self, site_id: Optional[str] = None) -> Dict[str, Any]:
        """免费到期时删除尚未完成的托管任务及其未完成文件。"""
        job_token, elapsed = self._start_job("free_monitor", site_id)
        if not job_token:
            logger.info(f"刷流追新免费期监控仍在运行（{elapsed} 秒），本轮跳过")
            return {"skipped": True, "running_seconds": elapsed}
        started = datetime.now().astimezone()
        result = Counter()
        try:
            service, error = self._qb_service()
            if error:
                raise RuntimeError(error)
            torrents, failed = service.instance.get_torrents()
            if failed:
                raise RuntimeError("读取 qBittorrent 任务失败")
            self._reconcile_pending_managed(service, torrents)
            self._recover_managed_by_tags(torrents)
            self._prune_stale_managed(torrents)
            result["replacement_deleted"] += self._finalize_replacements(service, torrents)
            result["dead_seed_deleted"] += self._monitor_dead_seeds(service, torrents, site_id)
            result["reannounced"] += self._reannounce_new_torrents(service, torrents)
            torrent_map = {str(item.get("hash") or "").lower(): item for item in torrents or []}
            now = datetime.now().astimezone()
            for torrent_hash, record in list(self._state["managed"].items()):
                if site_id and record.get("site_id") != site_id:
                    continue
                deadline = parse_datetime(record.get("free_until"), now)
                if not deadline or deadline > now:
                    continue
                torrent = torrent_map.get(torrent_hash.lower())
                if not torrent:
                    continue
                result["expired"] += 1
                progress = float(torrent.get("progress") or 0)
                amount_left = int(torrent.get("amount_left") or 0)
                if progress >= 1 and amount_left <= 0:
                    record["free_until"] = None
                    result["completed"] += 1
                    continue
                if not self._has_completed_media_copy(record, torrents):
                    result["protected"] += 1
                    logger.info(f"刷流追新免费到期保护未完成最后任务：{record.get('title')}")
                    continue
                if service.instance.delete_torrents(ids=[torrent_hash], delete_file=True):
                    result["deleted"] += 1
                    self._archive_managed(torrent_hash, "免费到期未完成，已删除任务和文件")
                    logger.warning(f"刷流追新删除免费到期未完成任务：{record.get('title')}")
            self._record_run("free_monitor", site_id, started, dict(result), None)
            return dict(result)
        except Exception as err:
            self._record_run("free_monitor", site_id, started, dict(result), str(err))
            logger.error(f"刷流追新免费期监控失败：{str(err)}\n{traceback.format_exc()}")
            return {**dict(result), "error": str(err)}
        finally:
            self._finish_job("free_monitor", job_token)

    def _monitor_dead_seeds(
        self, service: Any, torrents: List[Dict[str, Any]], site_id: Optional[str] = None
    ) -> int:
        """Delete managed torrents that have no seeders and no progress for too long."""
        if not self._avoid_dead_seeds or not hasattr(service.instance, "delete_torrents"):
            return 0
        now = datetime.now().astimezone()
        watch = self._state.setdefault("dead_seed_watch", {})
        deleted = 0
        active_hashes = set()
        waiting_replacement = {
            str(value).lower()
            for managed in self._state["managed"].values()
            for value in managed.get("replacement_for") or []
        }
        for torrent in torrents or []:
            torrent_hash = str(torrent.get("hash") or "").lower()
            record = self._state["managed"].get(torrent_hash)
            if not torrent_hash or not record or (site_id and record.get("site_id") != site_id):
                continue
            active_hashes.add(torrent_hash)
            state = str(torrent.get("state") or "").lower()
            if torrent_hash in waiting_replacement or any(
                flag in state for flag in ("paused", "stopped", "queued", "checking", "moving")
            ):
                # 暂停/排队任务不连接 tracker，做种数恒为 0，不能据此判定死种。
                watch.pop(torrent_hash, None)
                continue
            progress = float(torrent.get("progress") or 0)
            speed = int(torrent.get("dlspeed") or 0)
            if progress >= 1 or int(torrent.get("amount_left") or 0) <= 0:
                watch.pop(torrent_hash, None)
                continue
            raw_seeds = torrent.get("num_seeds")
            if raw_seeds is None:
                raw_seeds = torrent.get("num_complete")
            if raw_seeds is None:
                watch.pop(torrent_hash, None)
                continue
            try:
                seeds = int(raw_seeds)
            except (TypeError, ValueError):
                watch.pop(torrent_hash, None)
                continue
            if seeds >= self._dead_seed_min_seeders or speed > 0:
                watch.pop(torrent_hash, None)
                continue
            entry = watch.setdefault(
                torrent_hash,
                {"since": isoformat(now), "progress": progress, "title": record.get("title")},
            )
            since = parse_datetime(entry.get("since"), now) or now
            if (now - since).total_seconds() < self._dead_seed_wait_minutes * 60:
                continue
            # 资源没有完整副本时，先成功切换到备用版本再删除死种，
            # 保证同一资源始终至少保留一个下载任务；没有备用版本则继续保护。
            switched = False
            if not self._has_completed_media_copy(record, torrents):
                if not self._activate_dead_seed_fallback(service, record):
                    logger.info(
                        f"刷流追新保护死种任务：{record.get('title')} | 尚无完整副本且没有可切换的备用版本"
                    )
                    continue
                switched = True
            if not service.instance.delete_torrents(
                ids=[torrent_hash], delete_file=self._dead_seed_delete_files
            ):
                logger.warning(f"刷流追新死种删除失败：{record.get('title')}")
                continue
            deleted += 1
            url = str(record.get("link") or "").strip()
            if url:
                self._state.setdefault("dead_seed_urls", {})[
                    hashlib.sha1(url.encode("utf-8")).hexdigest()
                ] = isoformat(now)
            key = self._site_media_key(
                str(record.get("site_id") or ""),
                self._managed_item(record, torrent),
            )
            current = self._state["dedup_records"].get(key)
            if current and current.get("title") == record.get("title"):
                self._state["dedup_records"].pop(key, None)
            watch.pop(torrent_hash, None)
            self._archive_managed(torrent_hash, "持续无做种且无下载速度，判定死种后删除", site_id=record.get("site_id"))
            logger.warning(f"刷流追新删除死种：{record.get('title')} | 等待={self._dead_seed_wait_minutes}分钟")
            if switched or self._activate_dead_seed_fallback(service, record):
                logger.info(f"刷流追新已切换死种备用版本：{record.get('title')}")
        for torrent_hash in list(watch):
            if torrent_hash not in active_hashes:
                watch.pop(torrent_hash, None)
        return deleted

    def run_cleanup(self, site_id: Optional[str] = None) -> Dict[str, Any]:
        """按站点配置顺序应用首条命中的自动删种规则。"""
        job_token, elapsed = self._start_job("cleanup", site_id)
        if not job_token:
            logger.info(f"刷流追新删种任务仍在运行（{elapsed} 秒），本轮跳过")
            return {"skipped": True, "running_seconds": elapsed}
        started = datetime.now().astimezone()
        result = Counter()
        try:
            service, error = self._qb_service()
            if error:
                raise RuntimeError(error)
            torrents, failed = service.instance.get_torrents()
            if failed:
                raise RuntimeError("读取 qBittorrent 任务失败")
            self._reconcile_pending_managed(service, torrents)
            self._recover_managed_by_tags(torrents)
            self._prune_stale_managed(torrents)
            result["replacement_deleted"] += self._finalize_replacements(service, torrents)
            for site in self._target_sites(site_id):
                rules = site.get("cleanup_rules") or []
                if not rules:
                    continue
                for torrent in torrents or []:
                    torrent_hash = str(torrent.get("hash") or "").lower()
                    managed = self._state["managed"].get(torrent_hash)
                    if not managed or managed.get("site_id") != site["id"]:
                        continue
                    rule = first_cleanup_rule(torrent, rules)
                    if not rule:
                        continue
                    if not self._torrent_is_complete(torrent) and not self._has_completed_media_copy(managed, torrents):
                        result["protected"] += 1
                        logger.info(f"刷流追新自动删种保护未完成最后任务：{torrent.get('name')}")
                        continue
                    result["matched"] += 1
                    if service.instance.delete_torrents(ids=[torrent_hash], delete_file=bool(rule.get("delete_files"))):
                        result["deleted"] += 1
                        reason = f"命中删种规则：{rule.get('name')}"
                        self._archive_managed(torrent_hash, reason, torrent=torrent, site_id=site["id"])
                        logger.info(f"刷流追新自动删种：{torrent.get('name')}，{reason}")
            self._record_run("cleanup", site_id, started, dict(result), None)
            return dict(result)
        except Exception as err:
            self._record_run("cleanup", site_id, started, dict(result), str(err))
            logger.error(f"刷流追新自动删种失败：{str(err)}\n{traceback.format_exc()}")
            return {**dict(result), "error": str(err)}
        finally:
            self._finish_job("cleanup", job_token)

    def _scan_site(
        self,
        site: Dict[str, Any],
        service: Any,
        defer_add: bool = False,
        prefetched: Optional[Dict[Tuple[str, str], Tuple[bool, Any]]] = None,
    ) -> Counter:
        result = Counter()
        for rule in site.get("rss_rules") or []:
            if not rule.get("enabled") or not rule.get("url"):
                continue
            try:
                cached = (prefetched or {}).get((site["id"], str(rule.get("id"))))
                if cached is not None:
                    ok, payload = cached
                    if not ok:
                        raise payload
                    raw_items = payload
                else:
                    raw_items = self._fetch_rule_items(site, rule)
                result["fetched"] += len(raw_items or [])
                now = datetime.now().astimezone()
                candidates = []
                for raw in raw_items or []:
                    item = normalize_item(raw, now)
                    url_key = hashlib.sha1(item["enclosure"].encode("utf-8")).hexdigest()
                    if url_key in self._state.get("dead_seed_urls", {}):
                        result["dead_seed_skipped"] += 1
                        self._log_selection(site, rule, item, "排除", "该下载链接此前判定为死种")
                        continue
                    promotion_filter = rule.get("promotion")
                    if promotion_filter in {"free", "free_or_2xfree", "2xfree"}:
                        pre_matched, pre_reason = match_rule(item, {**rule, "promotion": "any"}, now)
                        if not pre_matched:
                            result[f"filtered:{pre_reason}"] += 1
                            self._log_selection(site, rule, item, "排除", pre_reason)
                            continue
                    effective_rule = rule
                    if promotion_filter in {"free", "free_or_2xfree", "2xfree"} and not item.get("promotion_known"):
                        effective_rule = {**rule, "promotion": "any"}
                        result["promotion_unknown_allowed"] += 1
                        logger.info(
                            f"刷流追新无法确认免费状态，按其他筛选条件继续：站点={site.get('name')} | "
                            f"任务={rule.get('name')} | 名称={item.get('title')} | 链接={item.get('enclosure')}"
                        )
                    matched, reason = match_rule(item, effective_rule, now)
                    if not matched:
                        result[f"filtered:{reason}"] += 1
                        self._log_selection(site, rule, item, "排除", reason)
                        continue
                    candidates.append(item)
                result["matched"] += len(candidates)
                if self._highest_resolution_dedup:
                    highest_candidates = self._choose_best(candidates)
                    selected_urls = {item["enclosure"] for item in highest_candidates}
                    for item in candidates:
                        if item["enclosure"] not in selected_urls:
                            result["lower_resolution"] += 1
                            self._log_selection(site, rule, item, "排除", "同批已有更可下载或更高画质版本")
                    candidates = highest_candidates
                for item in candidates:
                    url_key = hashlib.sha1(item["enclosure"].encode("utf-8")).hexdigest()
                    if url_key in self._state["processed_urls"]:
                        result["duplicate"] += 1
                        self._log_selection(site, rule, item, "排除", "下载链接已处理")
                        continue
                    if self._highest_resolution_dedup:
                        if not self._site_dedup_allows(site["id"], item):
                            self._save_fallback_candidate(
                                str(item.get("media_key") or ""),
                                {"site": site, "rule": rule, "item": item, "url_key": url_key, "now": now},
                            )
                            result["lower_resolution"] += 1
                            self._log_selection(site, rule, item, "排除", "不高于已下载画质")
                            continue
                    if defer_add:
                        self._pending_candidates.append({
                            "site": site, "rule": rule, "item": item, "url_key": url_key,
                            "now": now, "site_result": result,
                        })
                        continue
                    if self._add_item(site, rule, item, service):
                        result["added"] += 1
                        self._log_selection(site, rule, item, "添加", "符合全部条件")
                        self._state["processed_urls"][url_key] = isoformat(now)
                        if self._highest_resolution_dedup and not rule.get("resolutions"):
                            self._state["dedup_records"][self._site_media_key(site["id"], item)] = {
                                "title": item["title"],
                                "resolution": item["resolution"],
                                "resolution_rank": item["resolution_rank"],
                                "quality_rank": item["quality_rank"],
                                "size": item.get("size") or 0,
                                "updated_at": isoformat(now),
                            }
                    else:
                        result["add_failed"] += 1
                        self._log_selection(site, rule, item, "失败", "qBittorrent 添加失败")
            except Exception as err:
                result["rule_errors"] += 1
                logger.error(f"刷流追新站点 [{site['name']}] 规则 [{rule.get('name')}] 失败：{str(err)}")
        if not defer_add:
            self._update_site_rss_stats(site["id"], result)
        return result

    def _update_site_rss_stats(self, site_id: str, result: Counter) -> None:
        defaults = {
            "fetched": 0,
            "matched": 0,
            "added": 0,
            "duplicate": 0,
            "lower_resolution": 0,
            "site_dedup": 0,
            "add_failed": 0,
            "rule_errors": 0,
            "promotion_unknown_allowed": 0,
        }
        self._state["site_stats"][site_id] = {
            "last_rss_at": isoformat(datetime.now().astimezone()),
            **defaults,
            **dict(result),
        }

    def _migrate_managed_dedup_records(self) -> bool:
        """Seed new identity keys from managed tasks without touching qB data."""
        changed = False
        records = list(self._state.get("managed", {}).values()) + list(
            self._state.get("pending_managed", [])
        )
        for managed in records:
            site_id = str(managed.get("site_id") or "").strip()
            title = str(managed.get("title") or "").strip()
            if not site_id or not title:
                continue
            item = normalize_item({"title": title})
            key = self._site_media_key(site_id, item)
            candidate = {
                "title": title,
                "resolution": item["resolution"],
                "resolution_rank": item["resolution_rank"],
                "quality_rank": item["quality_rank"],
                "size": managed.get("size") or item.get("size") or 0,
                "updated_at": managed.get("added_at") or isoformat(datetime.now().astimezone()),
            }
            existing = self._state["dedup_records"].get(key)
            if existing is None or self._selection_preference(candidate) > self._selection_preference(existing):
                self._state["dedup_records"][key] = candidate
                changed = True
        return changed

    @staticmethod
    def _site_media_key(_site_id: str, item: Dict[str, Any]) -> str:
        # Kept as a compatibility helper name; site_id no longer scopes deduplication.
        return str(item.get("media_key") or item.get("enclosure") or "")

    def _site_dedup_allows(self, site_id: str, item: Dict[str, Any]) -> bool:
        record = self._state["dedup_records"].get(self._site_media_key(site_id, item))
        if record is None:
            return True
        if getattr(self, "_resolution_only_upgrade", False):
            # 仅跨分辨率升级（如 1080P -> 4K）：同分辨率不洗版打断；即使低分辨率已完成，更高分辨率仍允许下载。
            item_rank = int(item.get("resolution_rank") or detect_resolution(str(item.get("title") or ""))[1])
            rec_rank = int(record.get("resolution_rank") or detect_resolution(str(record.get("title") or ""))[1])
            return item_rank > rec_rank
        if record.get("completed"):
            return False
        return self._selection_preference(item) > self._selection_preference(record)

    def _selection_preference(self, item: Dict[str, Any]) -> Tuple[int, ...]:
        if self._avoid_dead_seeds:
            return item_preference_with_availability(item)
        return item_preference(item)

    def _choose_best(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        chosen: Dict[str, Dict[str, Any]] = {}
        order = []
        for item in items:
            key = str(item.get("media_key") or item.get("enclosure") or "")
            if key not in chosen:
                chosen[key] = item
                order.append(key)
            elif self._selection_preference(item) > self._selection_preference(chosen[key]):
                chosen[key] = item
        return [chosen[key] for key in order]

    def _remember_dead_seed_fallbacks(self, grouped: Dict[str, List[Dict[str, Any]]], selected: Dict[str, Dict[str, Any]]) -> None:
        """Persist non-winning candidates so a later dead-seed replacement bypasses RSS age limits."""
        for key, rows in grouped.items():
            winner = selected.get(key)
            if not winner:
                continue
            for row in rows:
                if row is not winner:
                    self._save_fallback_candidate(key, row)

    def _save_fallback_candidate(self, key: str, row: Dict[str, Any]) -> None:
        """Persist one eligible alternative, capped per media identity."""
        fallback_state = self._state.setdefault("dead_seed_fallbacks", {})
        existing_rows = list(fallback_state.get(key) or [])
        url_key = str(row.get("url_key") or "")
        if not url_key or any(str(item.get("url_key") or "") == url_key for item in existing_rows):
            return
        source_item = row["item"]
        stored_item = {
            key: source_item.get(key)
            for key in (
                "title", "enclosure", "link", "size", "resolution",
                "resolution_rank", "quality_rank", "media_key", "series_alias", "promotion",
                "promotion_known", "seeders",
            )
        }
        stored_item["pubdate"] = isoformat(source_item.get("pubdate"))
        stored_item["free_until"] = isoformat(source_item.get("free_until"))
        existing_rows.append({
            "site": {"id": row["site"].get("id"), "name": row["site"].get("name")},
            "rule": {"id": row["rule"].get("id"), "name": row["rule"].get("name")},
            "item": stored_item,
            "url_key": url_key,
            "saved_at": isoformat(row.get("now") or datetime.now().astimezone()),
        })
        existing_rows.sort(key=lambda item: self._selection_preference(normalize_item(item["item"])), reverse=True)
        fallback_state[key] = existing_rows[:5]

    def _activate_dead_seed_fallback(self, service: Any, record: Dict[str, Any]) -> bool:
        """Add the best saved alternative without applying the original RSS age window again."""
        key = str(record.get("media_key") or "") or str(self._managed_item(record).get("media_key") or "")
        rows = list(self._state.get("dead_seed_fallbacks", {}).get(key) or [])
        if not rows:
            return False
        dead_urls = set(self._state.get("dead_seed_urls", {}))
        rows = [row for row in rows if row.get("url_key") not in dead_urls]
        if not rows:
            self._state["dead_seed_fallbacks"].pop(key, None)
            return False
        now = datetime.now().astimezone()
        normalized_pairs = [(row, normalize_item(row["item"], now)) for row in rows]
        chosen_row, chosen_item = max(normalized_pairs, key=lambda pair: self._selection_preference(pair[1]))
        remaining = [row for row in rows if row is not chosen_row]
        if remaining:
            self._state["dead_seed_fallbacks"][key] = remaining
        else:
            self._state["dead_seed_fallbacks"].pop(key, None)
        if not self._add_item(chosen_row["site"], chosen_row["rule"], chosen_item, service):
            logger.warning(f"刷流追新死种备用版本添加失败：{chosen_item.get('title')}")
            return False
        self._state["processed_urls"][chosen_row["url_key"]] = isoformat(datetime.now().astimezone())
        self._state["dedup_records"][key] = {
            "title": chosen_item["title"],
            "resolution": chosen_item["resolution"],
            "resolution_rank": chosen_item["resolution_rank"],
            "quality_rank": chosen_item["quality_rank"],
            "size": chosen_item.get("size") or 0,
            "updated_at": isoformat(datetime.now().astimezone()),
        }
        logger.info(f"刷流追新死种切换备用版本：{chosen_item.get('title')}")
        return True

    def _managed_item(self, record: Dict[str, Any], torrent: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        torrent = torrent or {}
        record_title = str(record.get("title") or "").strip()
        torrent_name = str(torrent.get("name") or "").strip()
        title = torrent_name or record_title
        context_parts = [
            record_title if torrent_name and record_title and record_title != torrent_name else "",
            str(record.get("description") or ""),
            str(record.get("series_alias") or ""),
        ]
        context = " ".join(part for part in context_parts if part).strip()
        size = int(torrent.get("size") or torrent.get("total_size") or record.get("size") or 0)
        item = normalize_item({"title": title, "description": context, "size": size})
        # 保留入队时从完整 RSS（含副标题集号）算出的 media_key，避免被不含集号的 qB 种子名覆盖。
        saved_key = str(record.get("media_key") or "").strip()
        if saved_key and not record.get("recovered"):
            item["media_key"] = saved_key
        return item

    def _inferior_managed_hashes(self, _site_id: str, item: Dict[str, Any]) -> List[str]:
        """Find strictly worse managed tasks across every configured site."""
        candidate_key = str(item.get("media_key") or "")
        candidate_rank = int(item.get("resolution_rank") or detect_resolution(str(item.get("title") or ""))[1])
        resolution_only = bool(getattr(self, "_resolution_only_upgrade", False))
        inferior = []
        for torrent_hash, record in self._state.get("managed", {}).items():
            current = self._managed_item(record)
            if current["media_key"] != candidate_key:
                continue
            if resolution_only:
                if candidate_rank > int(current.get("resolution_rank") or 0):
                    inferior.append(str(torrent_hash).lower())
            elif self._selection_preference(item) > self._selection_preference(current):
                inferior.append(str(torrent_hash).lower())
        return inferior

    @staticmethod
    def _torrent_is_complete(torrent: Optional[Dict[str, Any]]) -> bool:
        """Use qB progress/remaining bytes to identify a safely completed task."""
        if not torrent:
            return False
        try:
            if torrent.get("progress") is not None and float(torrent.get("progress")) >= 0.999999:
                return True
        except (TypeError, ValueError):
            pass
        try:
            return torrent.get("amount_left") is not None and int(torrent.get("amount_left")) <= 0
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _pause_torrents(instance: Any, hashes: List[str]) -> bool:
        """Pause old candidates during an upgrade; deletion is deferred until replacement completes."""
        if not hashes:
            return True
        return BrushFlowTracker._call_torrent_action(
            instance, hashes, ("pause_torrents", "stop_torrents"), ("torrents_pause", "torrents_stop"), "暂停"
        )

    @staticmethod
    def _call_torrent_action(
        instance: Any,
        hashes: List[str],
        method_names: Tuple[str, ...],
        client_method_names: Tuple[str, ...],
        action_name: str,
    ) -> bool:
        """兼容 MoviePilot 内置 qB（start/stop_torrents、qbc）与自定义适配器（pause/resume_torrents、client）。"""
        try:
            for name in method_names:
                method = getattr(instance, name, None)
                if callable(method):
                    return bool(method(ids=hashes))
            for client_attr in ("client", "qbc"):
                client = getattr(instance, client_attr, None)
                for name in client_method_names:
                    method = getattr(client, name, None)
                    if callable(method):
                        method(torrent_hashes=hashes)
                        return True
        except Exception as err:
            logger.warning(f"刷流追新{action_name}任务失败：{err}")
        return False

    @staticmethod
    def _resume_torrents(instance: Any, hashes: List[str]) -> bool:
        """Resume paused old candidates when their replacement no longer exists."""
        if not hashes:
            return True
        return BrushFlowTracker._call_torrent_action(
            instance, hashes, ("resume_torrents", "start_torrents"), ("torrents_resume", "torrents_start"), "恢复"
        )

    @staticmethod
    def _qb_client(instance: Any) -> Any:
        """MoviePilot 内置 qB 的客户端在 qbc，自定义适配器在 client。"""
        return getattr(instance, "qbc", None) or getattr(instance, "client", None)

    @classmethod
    def _reannounce_torrents(cls, instance: Any, hashes: List[str]) -> bool:
        """立即向 tracker 汇报，尽快拿到 peer 列表。"""
        client = cls._qb_client(instance)
        method = getattr(client, "torrents_reannounce", None)
        if not hashes or not callable(method):
            return False
        try:
            method(torrent_hashes=hashes)
            return True
        except Exception as err:
            logger.debug(f"刷流追新重新汇报失败：{err}")
            return False

    @classmethod
    def _fast_start_torrents(cls, instance: Any, hashes: List[str]) -> None:
        """强制开始（跳过 qB 排队上限）并立即汇报，缩短新种起速时间。

        直接调用 qB 客户端：MoviePilot 的 torrents_set_force_start 仅在下载器开启
        “强制作种”时才生效。
        """
        client = cls._qb_client(instance)
        method = getattr(client, "torrents_set_force_start", None)
        if callable(method):
            try:
                method(enable=True, torrent_hashes=hashes)
            except Exception as err:
                logger.debug(f"刷流追新强制开始失败：{err}")
        cls._reannounce_torrents(instance, hashes)

    def _reannounce_new_torrents(self, service: Any, torrents: List[Dict[str, Any]]) -> int:
        """新任务在时间窗口内仍无做种或无速度时重新汇报，加快起速。"""
        window = int(getattr(self, "_reannounce_window_minutes", 0) or 0)
        if window <= 0:
            return 0
        now = datetime.now().astimezone()
        hashes = []
        for torrent in torrents or []:
            torrent_hash = str(torrent.get("hash") or "").lower()
            record = self._state["managed"].get(torrent_hash)
            if not record or self._torrent_is_complete(torrent):
                continue
            state = str(torrent.get("state") or "").lower()
            if any(flag in state for flag in ("paused", "stopped", "queued", "checking", "moving", "error")):
                continue
            added_at = parse_datetime(record.get("added_at"), now)
            if not added_at or (now - added_at).total_seconds() > window * 60:
                continue
            seeds = torrent.get("num_seeds")
            if int(torrent.get("dlspeed") or 0) <= 0 or (seeds is not None and int(seeds or 0) <= 0):
                hashes.append(torrent_hash)
        if hashes and self._reannounce_torrents(service.instance, hashes):
            logger.info(f"刷流追新新任务尚未起速，已重新汇报：{len(hashes)} 个")
            return len(hashes)
        return 0

    @staticmethod
    def _has_completed_in_group(rows: List[Tuple[str, Dict[str, Any], Dict[str, Any]]]) -> bool:
        return any(BrushFlowTracker._torrent_is_complete(row[2]) for row in rows)

    def _incomplete_replacement_hashes(
        self,
        hashes: List[str],
        torrents: Optional[List[Dict[str, Any]]],
        replacement_title: str,
    ) -> List[str]:
        """Never remove completed content as a side effect of quality deduplication."""
        if not hashes:
            return []
        if torrents is None:
            logger.warning(
                f"刷流追新无法确认旧任务完成状态，本轮不删除重复内容：新版本={replacement_title}"
            )
            return []
        torrent_map = {
            str(torrent.get("hash") or "").lower(): torrent
            for torrent in torrents
            if torrent.get("hash")
        }
        deletable = []
        for torrent_hash in hashes:
            torrent = torrent_map.get(str(torrent_hash).lower())
            if torrent and self._torrent_is_complete(torrent):
                logger.info(
                    f"刷流追新保留已下载完成的重复内容：{torrent.get('name')} | 新版本={replacement_title}"
                )
                continue
            # A missing hash no longer exists in qB and does not need deletion.
            if torrent:
                deletable.append(str(torrent_hash).lower())
        return deletable

    def _has_completed_media_copy(self, record: Dict[str, Any], torrents: List[Dict[str, Any]]) -> bool:
        key = str(record.get("media_key") or "")
        if not key:
            return False
        torrent_map = {str(t.get("hash") or "").lower(): t for t in torrents or []}
        return any(
            str(other.get("media_key") or "") == key and self._torrent_is_complete(torrent_map.get(str(h).lower()))
            for h, other in self._state.get("managed", {}).items()
        )

    def _finalize_replacements(self, service: Any, torrents: List[Dict[str, Any]]) -> int:
        """Delete paused inferior tasks only after their replacement is complete."""
        torrent_map = {str(t.get("hash") or "").lower(): t for t in torrents or []}
        deleted = 0
        handled = set()
        for new_hash, record in list(self._state.get("managed", {}).items()):
            old_hashes = [str(value).lower() for value in (record.get("replacement_for") or [])]
            if not old_hashes or new_hash in handled:
                continue
            new_torrent = torrent_map.get(str(new_hash).lower())
            if new_torrent is None:
                # 替代任务已不在 qB（被手动删除等），恢复被暂停的旧版本继续下载。
                waiting = [h for h in old_hashes if h in torrent_map]
                if waiting and self._resume_torrents(service.instance, waiting):
                    logger.info(f"刷流追新替代任务已不存在，恢复旧版本：{record.get('title')}")
                record.pop("replacement_for", None)
                handled.add(new_hash)
                continue
            if not self._torrent_is_complete(new_torrent):
                continue
            deletable = [h for h in old_hashes if h in torrent_map and not self._torrent_is_complete(torrent_map[h])]
            if deletable:
                if not service.instance.delete_torrents(ids=deletable, delete_file=True):
                    # 保留替代关系，下一轮继续尝试，避免旧任务永久处于暂停状态。
                    logger.warning(f"刷流追新删除已被替代的旧版本失败，下轮重试：{record.get('title')}")
                    continue
                deleted += len(deletable)
                for old_hash in deletable:
                    self._archive_managed(old_hash, f"替代任务已完成，清理旧版本：{record.get('title')}")
                logger.info(f"刷流追新替代任务已完成，删除旧版本：{record.get('title')}")
            record.pop("replacement_for", None)
            handled.add(new_hash)
        return deleted

    def _deduplicate_managed_torrents(self, service: Any, _site_id: Optional[str] = None) -> int:
        """Keep one best managed qB task globally for each media identity."""
        if not hasattr(service.instance, "get_torrents"):
            return 0
        torrents, failed = service.instance.get_torrents()
        if failed:
            logger.warning("刷流追新读取 qBittorrent 任务失败，本轮跳过存量任务去重")
            return 0
        self._reconcile_pending_managed(service, torrents)
        self._recover_managed_by_tags(torrents)
        self._prune_stale_managed(torrents)
        torrent_map = {
            str(torrent.get("hash") or "").lower(): torrent
            for torrent in torrents or []
            if torrent.get("hash")
        }
        groups: Dict[str, List[Tuple[str, Dict[str, Any], Dict[str, Any]]]] = {}
        for torrent_hash, record in list(self._state.get("managed", {}).items()):
            torrent = torrent_map.get(str(torrent_hash).lower())
            if not torrent:
                continue
            item = self._managed_item(record, torrent)
            record.update({
                "resolution": item["resolution"],
                "resolution_rank": item["resolution_rank"],
                "quality_rank": item["quality_rank"],
                "media_key": item["media_key"],
                "size": item["size"],
            })
            if not record.get("title"):
                record["title"] = item["title"]
            key = self._site_media_key(str(record.get("site_id") or ""), item)
            # 若仅有季号（如 S01）而无集号且非明确完结包，禁止跨 hash 归并去重，避免同季不同集互相暂停或误删。
            if is_ambiguous_season_release(
                str(record.get("title") or item["title"]),
                str(record.get("description") or ""),
                str(record.get("series_alias") or ""),
            ):
                key = f"{key}:hash:{str(torrent_hash).lower()}"
            groups.setdefault(key, []).append((str(torrent_hash).lower(), record, torrent))

        deleted = 0
        for key, rows in groups.items():
            has_completed = self._has_completed_in_group(rows)
            winner = max(
                rows,
                key=lambda row: (
                    self._selection_preference(self._managed_item(row[1], row[2])),
                    float(row[2].get("progress") or 0),
                    int(row[2].get("added_on") or 0),
                ),
            )
            winner_item = self._managed_item(winner[1], winner[2])
            self._state["dedup_records"][key] = {
                "title": winner_item["title"],
                "resolution": winner_item["resolution"],
                "resolution_rank": winner_item["resolution_rank"],
                "quality_rank": winner_item["quality_rank"],
                "size": winner_item["size"],
                "completed": has_completed,
                "updated_at": isoformat(datetime.now().astimezone()),
            }
            for torrent_hash, record, torrent in rows:
                if torrent_hash == winner[0]:
                    continue
                if self._torrent_is_complete(torrent):
                    logger.debug(
                        f"刷流追新去重保留已下载完成内容：{record.get('title')} | 最佳版本={winner_item['title']}"
                    )
                    continue
                if not has_completed:
                    if self._pause_torrents(service.instance, [torrent_hash]):
                        # 由最佳版本记录替代关系：最佳版本完成后删除，最佳版本消失时恢复。
                        waiting = winner[1].setdefault("replacement_for", [])
                        if torrent_hash not in waiting:
                            waiting.append(torrent_hash)
                    logger.info(
                        f"刷流追新保护资源最后一个未完成任务：{record.get('title')} | 尚无完整副本"
                    )
                    continue
                if service.instance.delete_torrents(ids=[torrent_hash], delete_file=True):
                    deleted += 1
                    self._archive_managed(
                        torrent_hash,
                        f"同一资源已保留更高画质或更大体积版本：{winner_item['title']}",
                        torrent=torrent,
                        site_id=record.get("site_id"),
                    )
                    logger.info(f"刷流追新去重删除较差版本：{record.get('title')} | 保留={winner_item['title']}")
                else:
                    logger.warning(f"刷流追新去重删除 qBittorrent 任务失败：{record.get('title')}")
        return deleted

    def _flush_pending_candidates(self, service: Any) -> Counter:
        """汇总所有站点候选，每个资源全局只添加一个最佳版本。"""
        result = Counter()
        pending = list(getattr(self, "_pending_candidates", []) or [])
        self._pending_candidates = []
        selected = {}
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        if not self._highest_resolution_dedup:
            selected = {f"{index}:{record['item'].get('enclosure') or index}": record for index, record in enumerate(pending)}
        for record in pending:
            if not self._highest_resolution_dedup:
                break
            item = record["item"]
            key = self._site_media_key(record["site"]["id"], item)
            grouped.setdefault(key, []).append(record)
            previous = selected.get(key)
            if previous is None or self._selection_preference(item) > self._selection_preference(previous["item"]):
                if previous is not None:
                    result["site_dedup"] += 1
                    previous.get("site_result", Counter())["site_dedup"] += 1
                    self._log_selection(previous["site"], previous["rule"], previous["item"], "排除", "所有站点同一资源已保留更高画质或更大体积版本")
                selected[key] = record
            else:
                result["site_dedup"] += 1
                record.get("site_result", Counter())["site_dedup"] += 1
                self._log_selection(record["site"], record["rule"], item, "排除", "所有站点同一资源已保留更高画质或更大体积版本")

        self._remember_dead_seed_fallbacks(grouped, selected)
        waiting = [key for key, record in selected.items() if self._should_wait_for_better(record)]
        for key in waiting:
            record = selected.pop(key)
            result["waiting"] += 1
            record.get("site_result", Counter())["waiting"] += 1
            # 只写日志不写处理记录：等待中的条目每轮都会重新评估，写记录会刷屏。
            logger.info(
                f"刷流追新选种 | 站点={record['site'].get('name')} | 任务={record['rule'].get('name')} | "
                f"结果=等待 | 原因=发布未满 {self._best_version_wait_minutes} 分钟，等待更优版本 | "
                f"名称={record['item'].get('title')}"
            )
        snapshot = self._torrent_snapshot(service) if selected else None
        batch_defer = len(selected) > 1
        for record in selected.values():
            site, rule, item = record["site"], record["rule"], record["item"]
            if self._add_item(site, rule, item, service, snapshot=snapshot, defer_confirm=batch_defer):
                result["added"] += 1
                record.get("site_result", Counter())["added"] += 1
                self._log_selection(site, rule, item, "添加", "符合全部条件且为所有站点全局最佳版本")
                self._state["processed_urls"][record["url_key"]] = isoformat(record["now"])
                if self._highest_resolution_dedup:
                    self._state["dedup_records"][self._site_media_key(site["id"], item)] = {
                        "title": item["title"],
                        "resolution": item["resolution"],
                        "resolution_rank": item["resolution_rank"],
                        "quality_rank": item["quality_rank"],
                        "size": item.get("size") or 0,
                        "updated_at": isoformat(record["now"]),
                    }
            else:
                result["add_failed"] += 1
                record.get("site_result", Counter())["add_failed"] += 1
                self._log_selection(site, rule, item, "失败", "qBittorrent 添加失败")
        return result

    def _should_wait_for_better(self, record: Dict[str, Any]) -> bool:
        """发布不足等待时间时暂缓添加；若下一轮会超出规则的发种时间范围则立即添加。

        已有托管任务的资源不等待：此时走“暂停旧版本、新版本完成后替换”的升级路径。
        """
        wait_seconds = int(getattr(self, "_best_version_wait_minutes", 0) or 0) * 60
        if wait_seconds <= 0 or not self._highest_resolution_dedup:
            return False
        item, rule = record["item"], record["rule"]
        pubdate = item.get("pubdate")
        if not pubdate:
            return False
        now = record.get("now") or datetime.now().astimezone()
        age = (now - pubdate).total_seconds()
        if age >= wait_seconds:
            return False
        if self._inferior_managed_hashes(record["site"]["id"], item):
            return False
        factors = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
        age_to = rule.get("publish_age_to_value")
        if age_to not in (None, ""):
            limit = float(age_to) * factors.get(str(rule.get("publish_age_to_unit") or "minutes"), 60)
            if age + self._rss_interval_minutes * 60 >= limit:
                return False
        return True

    def _fetch_detail_promotion(self, site: Dict[str, Any], raw: Dict[str, Any], now: datetime) -> Optional[Dict[str, Any]]:
        """读取 NexusPHP 详情页的免费徽章与剩余时间，弥补 RSS 不返回促销字段的站点。"""
        detail_url = self._detail_url(raw, site)
        if not detail_url:
            return None
        try:
            from app.db.site_oper import SiteOper
            from app.utils.http import RequestUtils

            domain = (urlsplit(detail_url).hostname or "").lower()
            auth_cache = getattr(self, "_site_auth_cache", {})
            auth_key = (domain, str(site.get("cookie") or ""), str(site.get("uid") or ""), str(site.get("passkey") or ""))
            if auth_key not in auth_cache:
                configured = SiteOper().get_by_domain(domain) if domain else None
                auth_cache[auth_key] = (
                    site.get("cookie") or (getattr(configured, "cookie", None) if configured else None),
                    site.get("user_agent") or (getattr(configured, "ua", None) if configured else None),
                    bool(site.get("use_proxy")) if "use_proxy" in site else bool(getattr(configured, "proxy", False)),
                )
                self._site_auth_cache = auth_cache
            cookie, ua, use_proxy = auth_cache[auth_key]
            response = RequestUtils(
                cookies=cookie,
                ua=ua or site.get("user_agent") or None,
                headers={
                    "Referer": site.get("referer") or f"{urlsplit(detail_url).scheme}://{urlsplit(detail_url).netloc}/",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
                proxies=self._proxy_config() if use_proxy else None,
                timeout=self._request_timeout_seconds,
            ).get_res(detail_url)
            # requests.Response 在 4xx/5xx 时布尔值为 False，不能误报成“无响应”。
            if response is None:
                logger.warning(f"刷流追新读取详情页免费状态失败：{detail_url} 无响应，请检查站点 Cookie/网络")
                return None
            if getattr(response, "status_code", 200) != 200:
                logger.warning(
                    f"刷流追新读取详情页免费状态失败：{detail_url} HTTP {getattr(response, 'status_code', '?')}，"
                    "请在 MoviePilot 站点管理中更新 Cookie"
                )
                return None
            html = getattr(response, "text", "") or ""
            text = unescape(re.sub(r"<[^>]+>", " ", html))
            detail_item = {"title": raw.get("title", ""), "description": text}
            promotion = normalize_item({**detail_item, "enclosure": raw.get("enclosure") or raw.get("link")}, now)
            return {
                "promotion": promotion["promotion"],
                "free_until": promotion.get("free_until"),
                "promotion_known": True,
            }
        except Exception as err:
            logger.debug(f"刷流追新读取详情页免费状态失败：{detail_url}，{str(err)}")
            return None

    @staticmethod
    def _proxy_config() -> Any:
        """按需读取 MoviePilot 全局代理配置，避免测试环境强依赖 settings。"""
        try:
            from app.core.config import settings
            return settings.PROXY
        except Exception:
            return None

    @staticmethod
    def _detail_url(raw: Dict[str, Any], site: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """优先使用 RSS 详情链接，否则将 NexusPHP download.php 链接转换为 details.php。"""
        link = str(raw.get("link") or "").strip()
        if link and "details.php" in link.lower():
            return BrushFlowTracker._append_site_auth(link, site)
        enclosure = str(raw.get("enclosure") or "").strip()
        parts = urlsplit(link or enclosure)
        if not parts.scheme or not parts.netloc:
            return None
        if "download.php" not in parts.path.lower():
            return None
        query = parse_qs(parts.query)
        torrent_id = (query.get("id") or [None])[0]
        if not torrent_id:
            return None
        detail_pairs = [
            (key, value)
            for key, values in query.items()
            for value in values
            if key.casefold() != "downhash"
        ]
        if not any(key.casefold() == "hit" for key, _value in detail_pairs):
            detail_pairs.append(("hit", "1"))
        return BrushFlowTracker._append_site_auth(
            urlunsplit((parts.scheme, parts.netloc, "/details.php", urlencode(detail_pairs), "")), site
        )

    @staticmethod
    def _append_site_auth(
        url: str, site: Optional[Dict[str, Any]] = None, include_rss_key: bool = False
    ) -> str:
        """为站点请求补齐 uid/passkey，但不覆盖 RSS 地址中已有的身份参数。"""
        if not url or not site:
            return url
        uid = str(site.get("uid") or "").strip()
        passkey = str(site.get("passkey") or "").strip()
        rss_key = str(site.get("rss_key") or "").strip() if include_rss_key else ""
        rss_key_name = str(site.get("rss_key_name") or "rsskey").strip() or "rsskey"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", rss_key_name):
            rss_key_name = "rsskey"
        if not uid and not passkey and not rss_key:
            return url
        # 兼容用户从站点帮助页复制的占位符 URL。
        for token in ("{uid}", "{UID}", "%UID%", "<uid>"):
            if uid:
                url = url.replace(token, uid)
        for token in ("{passkey}", "{PASSKEY}", "%PASSKEY%", "<passkey>"):
            if passkey:
                url = url.replace(token, passkey)
        rss_placeholder_replaced = False
        for token in ("{rsskey}", "{RSSKEY}", "{rss_key}", "%RSSKEY%", "<rsskey>"):
            if rss_key:
                replaced = token in url
                url = url.replace(token, rss_key)
                rss_placeholder_replaced = rss_placeholder_replaced or replaced
        parts = urlsplit(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        keys = {str(key).casefold() for key, _value in pairs}
        if uid and not keys.intersection({"uid", "userid", "user_id"}):
            pairs.append(("uid", uid))
        if passkey and not keys.intersection({"passkey", "pass_key", "authkey"}):
            pairs.append(("passkey", passkey))
        if rss_key and not rss_placeholder_replaced and rss_key_name.casefold() not in keys:
            pairs.append((rss_key_name, rss_key))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))

    @staticmethod
    def _rule_auth_site(site: Dict[str, Any], rule: Dict[str, Any]) -> Dict[str, Any]:
        """合并任务级认证与站点默认认证，任务填写的值优先。"""
        merged = dict(site or {})
        for key in ("uid", "passkey", "rss_key", "rss_key_name", "cookie", "user_agent", "referer"):
            value = str(rule.get(key) or "").strip()
            if value:
                merged[key] = value
        if rule.get("use_proxy") is not None:
            merged["use_proxy"] = bool(rule.get("use_proxy"))
        return merged

    @staticmethod
    def _rss_url(url: str, site: Optional[Dict[str, Any]] = None) -> str:
        return BrushFlowTracker._append_site_auth(url, site, include_rss_key=True)

    @staticmethod
    def _torrent_snapshot(service: Any) -> Optional[Dict[str, Any]]:
        """读取一次 qB 任务快照，供同一批次的多次添加复用。"""
        if not hasattr(service.instance, "get_torrents"):
            return None
        try:
            torrents, failed = service.instance.get_torrents()
        except Exception as error:
            logger.warning(f"刷流追新添加前读取 qB 任务快照失败：{error}")
            return None
        if failed:
            return None
        torrents = list(torrents or [])
        return {
            "torrents": torrents,
            "hashes": {str(row.get("hash") or "").lower() for row in torrents if row.get("hash")},
        }

    def _add_item(
        self,
        site: Dict[str, Any],
        rule: Dict[str, Any],
        item: Dict[str, Any],
        service: Any,
        snapshot: Optional[Dict[str, Any]] = None,
        defer_confirm: bool = False,
    ) -> bool:
        task_name = str(rule.get("name") or "RSS 任务").strip()
        tags = [task_name]
        inferior_hashes = (
            self._inferior_managed_hashes(site["id"], item)
            if self._highest_resolution_dedup
            else []
        )
        if snapshot is None:
            snapshot = self._torrent_snapshot(service)
        before_add: Optional[List[Dict[str, Any]]] = snapshot["torrents"] if snapshot else None
        existing_hashes: Optional[set] = set(snapshot["hashes"]) if snapshot else None
        success, torrent_ids = service.instance.add_torrent(content=item["enclosure"], tag=task_name)
        if not success:
            return False
        hashes = [str(value).lower() for value in torrent_ids or [] if value]
        if not hashes and not defer_confirm:
            hashes = self._find_added_hashes(
                service, task_name, item["title"], existing_hashes=existing_hashes
            )
        if snapshot is not None:
            # 新任务计入快照，避免同批次后续添加把它误认为自己的新任务。
            snapshot["hashes"].update(hashes)
        if hashes and getattr(self, "_fast_start", False):
            self._fast_start_torrents(service.instance, hashes)
        now = datetime.now().astimezone()
        identity = normalize_item(item, now)
        record = {
            "site_id": site["id"],
            "site_name": site["name"],
            "rule_id": rule["id"],
            "rule_name": rule.get("name"),
            "title": item["title"],
            "link": item.get("link") or item.get("enclosure"),
            "resolution": item["resolution"],
            "resolution_rank": item.get("resolution_rank", identity["resolution_rank"]),
            "quality_rank": item.get("quality_rank", identity["quality_rank"]),
            "media_key": item.get("media_key", identity["media_key"]),
            "series_alias": item.get("series_alias"),
            "description": str(item.get("description") or item.get("summary") or item.get("subtitle") or "")[:300],
            "size": item.get("size") or 0,
            "promotion": item["promotion"],
            "free_until": isoformat(item.get("free_until")),
            "tags": tags,
            "added_at": isoformat(now),
        }
        replace_hashes = self._incomplete_replacement_hashes(
            [torrent_hash for torrent_hash in inferior_hashes if torrent_hash not in set(hashes)],
            before_add,
            item["title"],
        )
        if replace_hashes:
            # Keep the old candidate as a recovery path until the new one is complete.
            self._pause_torrents(service.instance, replace_hashes)
        for torrent_hash in hashes:
            managed_record = dict(record)
            if replace_hashes:
                managed_record["replacement_for"] = list(replace_hashes)
            self._state["managed"][torrent_hash] = managed_record
        if not hashes:
            self._state["pending_managed"].append({
                **record,
                "url_key": hashlib.sha1(item["enclosure"].encode("utf-8")).hexdigest(),
                "confirm_attempts": 0,
                "existing_hashes": sorted(existing_hashes or []),
                "replace_hashes": replace_hashes,
            })
        self._append_history({**record, "event": "added", "torrent_hashes": hashes})
        if replace_hashes:
            logger.info(f"刷流追新已暂停旧版本，等待新版本完成后再删除：{item['title']}")
        if item["promotion"] != "normal" and not item.get("free_until"):
            logger.warning(f"刷流追新已添加免费种但无法识别截止时间：{item['title']}")
        logger.info(f"刷流追新已添加：[{site['name']}] {item['title']} ({item['resolution']})")
        return True

    def _log_selection(
        self,
        site: Dict[str, Any],
        rule: Dict[str, Any],
        item: Dict[str, Any],
        outcome: str,
        reason: str,
    ) -> None:
        """记录每个 RSS 条目的最终筛选结果、名称和下载链接。"""
        clean = lambda value: str(value or "").replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
        size = int(item.get("size") or 0)
        size_text = f"{size / 1024 ** 3:.2f} GiB" if size else "未知"
        rule_summary, actual_summary = self._selection_comparison(rule, item)
        logger.info(
            "刷流追新选种 | "
            f"站点={clean(site.get('name'))} | "
            f"任务={clean(rule.get('name'))} | "
            f"结果={clean(outcome)} | "
            f"原因={clean(reason)} | "
            f"体积={size_text} | "
            f"名称={clean(item.get('title'))} | "
            f"链接={clean(item.get('enclosure'))}"
        )
        selection_record = {
            "site_id": site.get("id"),
            "site_name": site.get("name"),
            "rule_id": rule.get("id"),
            "rule_name": rule.get("name"),
            "title": item.get("title"),
            "link": item.get("link") or item.get("enclosure"),
            "resolution": item.get("resolution"),
            "size": size,
            "event": "selection",
            "outcome": outcome,
            "reason": reason,
            "rule_summary": rule_summary,
            "actual_summary": actual_summary,
        }
        if outcome == "添加":
            for history in reversed(self._state.get("history", [])):
                if history.get("event") == "added" and history.get("title") == item.get("title"):
                    history.update(selection_record)
                    history["event"] = "added"
                    break
            else:
                self._append_history(selection_record)
        else:
            self._append_history(selection_record)

    @staticmethod
    def _selection_comparison(rule: Dict[str, Any], item: Dict[str, Any]) -> Tuple[str, str]:
        """生成人可读的规则与种子实际值对照，供日志页面解释筛选结果。"""
        whitelist = split_terms(rule.get("whitelist_keywords") or rule.get("required_keywords"))
        blacklist = split_terms(rule.get("blacklist_keywords") or rule.get("excluded_keywords"))
        haystack = f"{item.get('title', '')}\n{item.get('description', '')}".casefold()
        whitelist_hits = [term for term in whitelist if term.casefold() in haystack]
        whitelist_missing = [term for term in whitelist if term.casefold() not in haystack]
        blacklist_hits = [term for term in blacklist if term.casefold() in haystack]

        time_units = {"seconds": "秒", "minutes": "分钟", "hours": "小时", "days": "天"}
        size_units = {"kib": "KB", "mib": "MB", "gib": "GB", "tib": "TB"}

        def range_text(prefix: str, unit_names: Dict[str, str], default_unit: str) -> str:
            start = rule.get(f"{prefix}_from_value")
            end = rule.get(f"{prefix}_to_value")
            if start is None and end is None:
                return "不限"
            start_text = "不限" if start is None else f"{start:g} {unit_names.get(str(rule.get(f'{prefix}_from_unit') or default_unit), default_unit)}"
            end_text = "不限" if end is None else f"{end:g} {unit_names.get(str(rule.get(f'{prefix}_to_unit') or default_unit), default_unit)}"
            return f"{start_text} 至 {end_text}"

        promotion_names = {
            "any": "不限", "free": "仅免费", "free_or_2xfree": "免费或双倍上传免费", "2xfree": "仅双倍上传免费",
            "normal": "普通", "unknown": "未知",
        }
        rule_parts = [
            f"白名单(全部包含)={', '.join(whitelist) if whitelist else '不限'}",
            f"黑名单(任一排除)={', '.join(blacklist) if blacklist else '不限'}",
            f"画质={', '.join(rule.get('resolutions') or []) or '不限'}",
            f"发种时间={range_text('publish_age', time_units, 'minutes')}",
            f"体积={range_text('size', size_units, 'gib')}",
            f"促销={promotion_names.get(str(rule.get('promotion') or 'any'), str(rule.get('promotion') or '不限'))}",
        ]

        pubdate = item.get("pubdate")
        age_text = "未知"
        if pubdate:
            age_seconds = max(0, (datetime.now().astimezone() - pubdate).total_seconds())
            if age_seconds < 60:
                age_text = f"{age_seconds:.0f} 秒"
            elif age_seconds < 3600:
                age_text = f"{age_seconds / 60:.1f} 分钟"
            elif age_seconds < 86400:
                age_text = f"{age_seconds / 3600:.1f} 小时"
            else:
                age_text = f"{age_seconds / 86400:.1f} 天"
        size = int(item.get("size") or 0)
        actual_parts = [
            f"白名单命中={', '.join(whitelist_hits) if whitelist_hits else '无'}",
            f"白名单缺失={', '.join(whitelist_missing) if whitelist_missing else '无'}",
            f"黑名单命中={', '.join(blacklist_hits) if blacklist_hits else '无'}",
            f"画质={item.get('resolution') or '未知'}",
            f"发种至今={age_text}",
            f"体积={size / 1024 ** 3:.2f} GB" if size else "体积=未知",
            f"促销={promotion_names.get(str(item.get('promotion') or 'unknown'), str(item.get('promotion') or '未知'))}",
        ]
        return "；".join(rule_parts), "；".join(actual_parts)

    @staticmethod
    def _normalize_match_text(text: str) -> str:
        """Strip bracketed category/subtitle segments and normalize separators."""
        cleaned = re.sub(r"\[[^\]]*\]|【[^】]*】", " ", str(text or ""))
        cleaned = re.sub(r"[\._\-:/\\|]+", " ", cleaned)
        return re.sub(r"\s+", " ", cleaned).strip().upper()

    @classmethod
    def _torrent_matches_title(cls, torrent_name: str, rss_title: str) -> bool:
        name = str(torrent_name or "").strip()
        title = str(rss_title or "").strip()
        if not name or not title:
            return False
        if name == title or title in name or name in title:
            return True
        norm_name = cls._normalize_match_text(name)
        norm_title = cls._normalize_match_text(title)
        if norm_name and norm_title and (norm_name == norm_title or norm_title in norm_name or norm_name in norm_title):
            return True
        # 兼容 qB 种子名带中文前缀、去掉 E 集号但保留主剧名/分辨率/制作组的情况。
        name_tokens = set(re.findall(r"[A-Z0-9]{2,}", norm_name))
        title_tokens = set(re.findall(r"[A-Z0-9]{2,}", norm_title))
        if not name_tokens or not title_tokens:
            return False
        res_name = detect_resolution(name)[0]
        res_title = detect_resolution(title)[0]
        if res_name != "OTHER" and res_title != "OTHER" and res_name != res_title:
            return False
        overlap = len(name_tokens & title_tokens)
        smaller = min(len(name_tokens), len(title_tokens))
        return overlap >= 3 and (overlap / smaller) >= 0.6

    def _find_added_hashes(
        self,
        service: Any,
        task_name: str,
        title: str,
        existing_hashes: Optional[set] = None,
    ) -> List[str]:
        # 不依赖 qB 的 tag 过滤参数（旧版 MoviePilot/qB 对 tags 参数支持不一致），
        # 先取全部任务，再按本插件设置的任务标签和名称匹配。
        for _attempt in range(3):
            torrents, failed = service.instance.get_torrents()
            if not failed:
                matches = []
                for item in torrents or []:
                    torrent_hash = str(item.get("hash") or "").lower()
                    if not torrent_hash or (
                        existing_hashes is not None and torrent_hash in existing_hashes
                    ):
                        continue
                    tags = set(split_terms(item.get("tags")))
                    name = str(item.get("name") or "").strip()
                    if task_name not in tags:
                        continue
                    if self._torrent_matches_title(name, title):
                        matches.append(item)
                matches.sort(key=lambda item: int(item.get("added_on") or 0), reverse=True)
                if matches:
                    return [str(matches[0].get("hash") or "").lower()]
            if _attempt < 2:
                time.sleep(0.4)
        return []

    def _site_torrents(
        self, site: Dict[str, Any], force: bool = False
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        service, error = self._qb_service()
        if error:
            return [], error
        torrents, failed = self._ui_torrents(service, force=force)
        if failed:
            return [], "读取 qBittorrent 任务失败"
        self._reconcile_pending_managed(service, torrents)
        self._recover_managed_by_tags(torrents)
        site_labels = {str(rule.get("name") or "").strip() for rule in site.get("rss_rules") or []}
        site_labels.discard("")
        managed_hashes = {
            torrent_hash
            for torrent_hash, record in self._state["managed"].items()
            if record.get("site_id") == site["id"]
        }
        return [
            {
                "hash": item.get("hash"),
                "name": item.get("name"),
                "size": item.get("size") or item.get("total_size") or 0,
                "progress": round(float(item.get("progress") or 0) * 100, 1),
                "state": item.get("state"),
                "ratio": item.get("ratio") or 0,
                "seeding_time": item.get("seeding_time") or 0,
                "dlspeed": item.get("dlspeed") or 0,
                "upspeed": item.get("upspeed") or 0,
                "num_seeds": item.get("num_seeds"),
                "num_complete": item.get("num_complete"),
                "num_incomplete": item.get("num_incomplete"),
                "tags": split_terms(item.get("tags")),
                "free_until": (self._state["managed"].get(str(item.get("hash") or "").lower()) or {}).get("free_until"),
            }
            for item in torrents or []
            if str(item.get("hash") or "").lower() in managed_hashes
            or bool(site_labels.intersection(split_terms(item.get("tags"))))
        ], None

    def _ui_torrents(self, service: Any, force: bool = False) -> Tuple[List[Dict[str, Any]], bool]:
        """Reuse one short-lived qB snapshot while loading/switching site pages."""
        signature = (
            self._downloader_mode,
            self._downloader,
            self._config.get("custom_qb_url"),
            self._config.get("custom_qb_host"),
            self._config.get("custom_qb_port"),
            self._config.get("custom_qb_username"),
        )
        now = time.monotonic()
        with self._torrent_cache_lock:
            cached = self._torrent_cache
            if (
                not force
                and cached.get("signature") == signature
                and not cached.get("failed")
                and now - float(cached.get("loaded_monotonic") or 0) < 8
            ):
                return list(cached.get("torrents") or []), False
        torrents, failed = service.instance.get_torrents()
        if not failed:
            with self._torrent_cache_lock:
                self._torrent_cache = {
                    "signature": signature,
                    "loaded_monotonic": time.monotonic(),
                    "torrents": list(torrents or []),
                    "failed": False,
                }
        return list(torrents or []), bool(failed)

    def _recover_managed_by_tags(self, torrents: List[Dict[str, Any]]) -> None:
        """用任务名称标签恢复旧版本未保存成功的托管 hash。"""
        label_rules: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
        for site in self._sites:
            for rule in site.get("rss_rules") or []:
                label = str(rule.get("name") or "").strip()
                if label:
                    label_rules.setdefault(label, []).append((site, rule))
        changed = False
        for torrent in torrents or []:
            torrent_hash = str(torrent.get("hash") or "").lower()
            if not torrent_hash or torrent_hash in self._state["managed"]:
                continue
            matches = []
            for tag in split_terms(torrent.get("tags")):
                matches.extend(label_rules.get(tag) or [])
            site_ids = {matched_site["id"] for matched_site, _rule in matches}
            if len(site_ids) != 1 or not matches:
                continue
            matched_site, matched_rule = matches[0]
            self._state["managed"][torrent_hash] = {
                "site_id": matched_site["id"],
                "site_name": matched_site["name"],
                "rule_id": matched_rule["id"],
                "rule_name": matched_rule.get("name"),
                "title": torrent.get("name"),
                "resolution": None,
                "promotion": "unknown",
                "free_until": None,
                "tags": split_terms(torrent.get("tags")),
                "added_at": isoformat(datetime.now().astimezone()),
                "recovered": True,
            }
            changed = True
        if changed:
            self._migrate_managed_dedup_records()
            try:
                ThreadHelper().submit(self._save_state_safely, "task_recovery")
            except Exception as err:
                logger.warning(f"刷流追新提交托管任务状态保存失败：{err}")

    def _reconcile_pending_managed(
        self, service: Any, torrents: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """补登记 qB 添加接口未立即返回 hash 的插件任务。"""
        pending = list(self._state.get("pending_managed") or [])
        if not pending:
            return
        if torrents is None:
            torrents, failed = service.instance.get_torrents()
            if failed:
                return
        remaining = []
        for record in pending:
            task_name = str(record.get("rule_name") or "").strip()
            title = str(record.get("title") or "").strip()
            existing_hashes = {
                str(value).lower() for value in record.get("existing_hashes") or [] if value
            }
            matched_hash = None
            for item in torrents or []:
                torrent_hash = str(item.get("hash") or "").lower()
                if not torrent_hash or torrent_hash in existing_hashes:
                    continue
                tags = set(split_terms(item.get("tags")))
                name = str(item.get("name") or "").strip()
                if task_name in tags and self._torrent_matches_title(name, title):
                    matched_hash = torrent_hash
                    if matched_hash:
                        break
            if matched_hash:
                managed_record = dict(record)
                replace_hashes = [
                    str(value).lower()
                    for value in managed_record.pop("replace_hashes", []) or []
                    if value and str(value).lower() != matched_hash
                ]
                replace_hashes = self._incomplete_replacement_hashes(
                    replace_hashes, torrents, title
                )
                managed_record.pop("existing_hashes", None)
                managed_record.pop("url_key", None)
                managed_record.pop("confirm_attempts", None)
                if replace_hashes:
                    managed_record["replacement_for"] = list(replace_hashes)
                self._state["managed"][matched_hash] = managed_record
                if getattr(self, "_fast_start", False):
                    self._fast_start_torrents(service.instance, [matched_hash])
                if replace_hashes:
                    self._pause_torrents(service.instance, replace_hashes)
                    logger.info(f"刷流追新新任务已确认，旧版本已暂停，等待新版本完成：{title}")
            else:
                attempts = int(record.get("confirm_attempts") or 0) + 1
                added_at = parse_datetime(record.get("added_at"), datetime.now().astimezone())
                age_seconds = (
                    (datetime.now().astimezone() - added_at).total_seconds()
                    if added_at else 0
                )
                if attempts >= 3 or age_seconds >= 300:
                    url_key = str(record.get("url_key") or "").strip()
                    if not url_key and record.get("link"):
                        url_key = hashlib.sha1(str(record["link"]).encode("utf-8")).hexdigest()
                    if url_key:
                        self._state["processed_urls"].pop(url_key, None)
                    self._append_history({
                        **record,
                        "event": "retry",
                        "outcome": "重试",
                        "reason": "qBittorrent 中未确认到已提交任务，已解除下载链接记录",
                    })
                    logger.warning(f"刷流追新未在 qBittorrent 确认到任务，将允许 RSS 重试：{title}")
                else:
                    record["confirm_attempts"] = attempts
                    remaining.append(record)
        self._state["pending_managed"] = remaining

    def _qb_service(
        self, downloader: Optional[str] = None, config: Optional[Dict[str, Any]] = None
    ) -> Tuple[Optional[Any], Optional[str]]:
        active_config = config or self._config
        if active_config.get("downloader_mode", self._downloader_mode) == "custom":
            return self._custom_qb_service(active_config)
        downloader_name = downloader or self._downloader
        if not downloader_name:
            return None, "请先选择一个 qBittorrent 下载器"
        service = DownloaderHelper().get_service(name=downloader_name, type_filter="qbittorrent")
        if not service:
            return None, f"qBittorrent 下载器 [{downloader_name}] 不存在、未启用或连接失败"
        return service, None

    def _custom_qb_service(self, config: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], Optional[str]]:
        """创建一次性 qBittorrent Web API 适配器，接口与 MoviePilot 下载器保持一致。"""
        config = config or self._config
        url = str(config.get("custom_qb_url") or "").strip()
        host = str(config.get("custom_qb_host") or "").strip()
        port = int(config.get("custom_qb_port") or 8080)
        if not url:
            url = host or "127.0.0.1"
            if "://" not in url:
                url = f"http://{url}"
            if urlsplit(url).port is None:
                url = f"{url.rstrip('/')}:{port}"
        signature = (
            url,
            str(config.get("custom_qb_username") or ""),
            str(config.get("custom_qb_password") or ""),
            str(config.get("custom_qb_save_path") or ""),
            self._request_timeout_seconds,
        )
        with self._custom_qb_cache_lock:
            cached = self._custom_qb_cache
            if (
                cached.get("signature") == signature
                and cached.get("service") is not None
                and time.monotonic() - float(cached.get("loaded_monotonic") or 0) < 300
            ):
                return cached["service"], None
        try:
            from qbittorrentapi import Client

            client = Client(
                host=url,
                username=str(config.get("custom_qb_username") or ""),
                password=str(config.get("custom_qb_password") or ""),
                VERIFY_WEBUI_CERTIFICATE=False,
                REQUESTS_ARGS={"timeout": (10, self._request_timeout_seconds)},
            )
            client.auth_log_in()
            client.app_version()
            adapter = _CustomQBAdapter(client, str(config.get("custom_qb_save_path") or "").strip())
            service = SimpleNamespace(name="custom-qBittorrent", instance=adapter)
            with self._custom_qb_cache_lock:
                self._custom_qb_cache = {
                    "signature": signature,
                    "loaded_monotonic": time.monotonic(),
                    "service": service,
                }
            return service, None
        except Exception as err:
            logger.warning(f"刷流追新自定义 qBittorrent 连接失败：{err}")
            return None, f"自定义 qBittorrent 连接失败：{err}"

    def _downloader_options(self) -> List[Dict[str, str]]:
        if time.monotonic() - self._downloader_options_cached_at < 30:
            return list(self._downloader_options_cached)
        try:
            services = DownloaderHelper().get_services(type_filter="qbittorrent")
            options = [{"title": name, "value": name} for name in services]
            self._downloader_options_cached = options
            self._downloader_options_cached_at = time.monotonic()
            return list(options)
        except Exception as err:
            logger.warning(f"刷流追新读取 qBittorrent 服务失败：{str(err)}")
            return list(self._downloader_options_cached)

    def _target_sites(self, site_id: Optional[str]) -> List[Dict[str, Any]]:
        return [site for site in self._sites if site.get("enabled") and (not site_id or site["id"] == site_id)]

    def _find_site(self, site_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return next((site for site in self._sites if site["id"] == site_id), None)

    def _site_summary(self, site: Dict[str, Any]) -> Dict[str, Any]:
        stats = self._state["site_stats"].get(site["id"], {})
        return {
            "id": site["id"],
            "name": site["name"],
            "enabled": site["enabled"],
            "rss_rule_count": len(site.get("rss_rules") or []),
            "cleanup_rule_count": len(site.get("cleanup_rules") or []),
            "managed_count": sum(1 for row in self._state["managed"].values() if row.get("site_id") == site["id"]),
            "stats": stats,
        }

    def _archive_managed(
        self,
        torrent_hash: str,
        reason: str,
        torrent: Optional[Dict[str, Any]] = None,
        site_id: Optional[str] = None,
    ) -> None:
        record = self._state["managed"].pop(torrent_hash.lower(), {})
        self._append_history(
            {
                **record,
                "site_id": record.get("site_id") or site_id,
                "title": record.get("title") or (torrent or {}).get("name"),
                "event": "deleted",
                "reason": reason,
                "torrent_hashes": [torrent_hash],
            }
        )

    def _append_history(self, record: Dict[str, Any]) -> None:
        record["time"] = isoformat(datetime.now().astimezone())
        self._state["history"].append(record)
        self._state["history"] = self._state["history"][-self._history_limit :]

    def _record_run(
        self,
        operation: str,
        site_id: Optional[str],
        started: datetime,
        result: Dict[str, Any],
        error: Optional[str],
    ) -> None:
        self._state["last_runs"][f"{operation}:{site_id or 'all'}"] = {
            "operation": operation,
            "site_id": site_id,
            "started_at": isoformat(started),
            "finished_at": isoformat(datetime.now().astimezone()),
            "result": result,
            "error": error,
        }

    def _start_job(self, operation: str, site_id: Optional[str]) -> Tuple[Optional[str], int]:
        """Claim a job slot and recover a slot abandoned by a blocked I/O call.

        Python cannot safely kill the thread that is blocked in a third-party
        downloader or RSS client.  A lease therefore protects normal runs but
        expires eventually, so one wedged request cannot disable this plugin
        forever.  The token prevents the old thread from clearing a newer run.
        """
        now = time.monotonic()
        timeout = self._job_timeouts[operation]
        with self._job_guard:
            current = self._running_jobs.get(operation)
            if current:
                elapsed = max(0, int(now - current["started_monotonic"]))
                if elapsed < timeout:
                    return None, elapsed
                logger.error(
                    f"刷流追新 {operation} 任务已运行 {elapsed} 秒，超过 {timeout} 秒保护时限；"
                    "本轮将继续执行。请检查 RSS、qBittorrent 或插件数据存储的网络连接。"
                )
            token = uuid.uuid4().hex
            self._running_jobs[operation] = {
                "token": token,
                "site_id": site_id,
                "started_monotonic": now,
                "started_at": isoformat(datetime.now().astimezone()),
                "thread_id": threading.get_ident(),
            }
            return token, 0

    def _finish_job(self, operation: str, token: str) -> None:
        """Release the job slot before persistence so a stuck save cannot block work."""
        with self._job_guard:
            current = self._running_jobs.get(operation)
            if current and current.get("token") == token:
                self._running_jobs.pop(operation, None)
        self._save_state_safely(operation)

    def _running_job_status(self) -> Dict[str, Dict[str, Any]]:
        """Expose current job leases to the management page and status API."""
        now = time.monotonic()
        with self._job_guard:
            return {
                operation: {
                    "site_id": entry.get("site_id"),
                    "started_at": entry.get("started_at"),
                    "running_seconds": max(0, int(now - entry["started_monotonic"])),
                    "timeout_seconds": self._job_timeouts.get(operation),
                }
                for operation, entry in self._running_jobs.items()
            }

    def _save_state_safely(self, operation: str) -> None:
        """Persist state without letting storage failures hold a task lease forever."""
        if not self._state_save_lock.acquire(blocking=False):
            logger.warning(f"刷流追新 {operation} 状态保存仍在进行，本轮跳过保存")
            return
        try:
            self._save_state()
        except Exception as err:
            logger.error(f"刷流追新 {operation} 状态保存失败：{err}\n{traceback.format_exc()}")
        finally:
            self._state_save_lock.release()

    def _prune_stale_managed(self, torrents: List[Dict[str, Any]]) -> int:
        """Remove managed entries that no longer exist in qBittorrent (after grace period)."""
        active_hashes = {
            str(item.get("hash") or "").lower()
            for item in torrents or []
            if item.get("hash")
        }
        now = datetime.now().astimezone()
        removed = 0
        for torrent_hash, record in list(self._state.get("managed", {}).items()):
            if str(torrent_hash).lower() in active_hashes:
                continue
            added_at = parse_datetime(record.get("added_at"), now)
            if added_at and (now - added_at).total_seconds() < 3600:
                continue
            self._state["managed"].pop(torrent_hash, None)
            removed += 1
        return removed

    def _prune_state(self) -> None:
        """Bound persisted runtime_state collections so SQLite state never bloats."""
        now = datetime.now().astimezone()
        self._state["processed_urls"] = dict(list(self._state.get("processed_urls", {}).items())[-20000:])
        self._state["dead_seed_urls"] = dict(list(self._state.get("dead_seed_urls", {}).items())[-5000:])

        # 1. dead_seed_fallbacks: TTL + strip bloated description + cap count
        fb_ttl_minutes = max(int(getattr(self, "_dead_seed_wait_minutes", 120) or 120) * 4, 48 * 60)
        fb_cutoff = now - timedelta(minutes=min(fb_ttl_minutes, 7 * 24 * 60))
        pruned_fb: List[Tuple[datetime, str, List[Dict[str, Any]]]] = []
        for key, rows in (self._state.get("dead_seed_fallbacks") or {}).items():
            kept = []
            newest = None
            for row in rows or []:
                saved_at = parse_datetime(row.get("saved_at"), now)
                if saved_at and saved_at < fb_cutoff:
                    continue
                if isinstance(row.get("item"), dict):
                    item_dict = row["item"]
                    needs_clean = (
                        "description" in item_dict
                        or isinstance(item_dict.get("pubdate"), datetime)
                        or isinstance(item_dict.get("free_until"), datetime)
                    )
                    if needs_clean:
                        cleaned_item = {k: v for k, v in item_dict.items() if k != "description"}
                        if isinstance(cleaned_item.get("pubdate"), datetime):
                            cleaned_item["pubdate"] = isoformat(cleaned_item["pubdate"])
                        if isinstance(cleaned_item.get("free_until"), datetime):
                            cleaned_item["free_until"] = isoformat(cleaned_item["free_until"])
                        row = {**row, "item": cleaned_item}
                kept.append(row)
                if saved_at and (newest is None or saved_at > newest):
                    newest = saved_at
            if kept:
                pruned_fb.append((newest or now, key, kept[:5]))
        pruned_fb.sort(key=lambda entry: entry[0], reverse=True)
        self._state["dead_seed_fallbacks"] = {key: rows for _ts, key, rows in pruned_fb[:1000]}

        # 2. dedup_records: keep recent 30 days and cap to 5000 entries
        dedup_cutoff = now - timedelta(days=30)
        pruned_dedup: List[Tuple[datetime, str, Dict[str, Any]]] = []
        for key, record in (self._state.get("dedup_records") or {}).items():
            updated_at = parse_datetime(record.get("updated_at"), now) if isinstance(record, dict) else None
            if updated_at and updated_at < dedup_cutoff:
                continue
            pruned_dedup.append((updated_at or now, key, record))
        pruned_dedup.sort(key=lambda entry: entry[0], reverse=True)
        self._state["dedup_records"] = {key: rec for _ts, key, rec in pruned_dedup[:5000]}

    @classmethod
    def _sanitize_json_state(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            return isoformat(value)
        if isinstance(value, dict):
            for k, v in list(value.items()):
                if isinstance(v, (datetime, dict, list)):
                    value[k] = cls._sanitize_json_state(v)
            return value
        if isinstance(value, list):
            for idx, v in enumerate(value):
                if isinstance(v, (datetime, dict, list)):
                    value[idx] = cls._sanitize_json_state(v)
            return value
        return value

    def _save_state(self) -> None:
        self._prune_state()
        self._sanitize_json_state(self._state)
        self.save_data(self.STATE_KEY, self._state)

    @staticmethod
    def _normalize_config(config: Dict[str, Any]) -> Dict[str, Any]:
        raw_config = copy.deepcopy(config)
        # 兼容早期/手工配置中常见的 qb_mode、qb_url、qb_path 命名。
        if "downloader_mode" not in raw_config and raw_config.get("qb_mode"):
            raw_config["downloader_mode"] = raw_config.get("qb_mode")
        if "custom_qb_url" not in raw_config and raw_config.get("qb_url"):
            raw_config["custom_qb_url"] = raw_config.get("qb_url")
        if "custom_qb_save_path" not in raw_config:
            raw_config["custom_qb_save_path"] = raw_config.get("custom_qb_path", "")
        if raw_config.get("downloader_mode") not in {"moviepilot", "custom"}:
            raw_config["downloader_mode"] = "moviepilot"
        for site in raw_config.get("sites") or []:
            if "uid" not in site and site.get("site_uid"):
                site["uid"] = site.get("site_uid")
            if "passkey" not in site and site.get("site_passkey"):
                site["passkey"] = site.get("site_passkey")
            for rule in site.get("rss_rules") or []:
                if "whitelist_keywords" not in rule:
                    rule["whitelist_keywords"] = rule.get("required_keywords") or []
                if "blacklist_keywords" not in rule:
                    rule["blacklist_keywords"] = rule.get("excluded_keywords") or []
                rule.pop("required_keywords", None)
                rule.pop("excluded_keywords", None)
                if "publish_age_to_minutes" not in rule and rule.get("max_age_minutes") is not None:
                    rule["publish_age_from_minutes"] = 0
                    rule["publish_age_to_minutes"] = rule.get("max_age_minutes")
                if "size_from_gib" not in rule and rule.get("min_size_gib") is not None:
                    rule["size_from_gib"] = rule.get("min_size_gib")
                    rule["size_to_gib"] = None
                if "publish_age_from_value" not in rule:
                    rule["publish_age_from_value"] = rule.get("publish_age_from_minutes")
                    rule["publish_age_from_unit"] = "minutes"
                if "publish_age_to_value" not in rule:
                    rule["publish_age_to_value"] = rule.get("publish_age_to_minutes")
                    rule["publish_age_to_unit"] = "minutes"
                if "size_from_value" not in rule:
                    rule["size_from_value"] = rule.get("size_from_gib")
                    rule["size_from_unit"] = "gib"
                if "size_to_value" not in rule:
                    rule["size_to_value"] = rule.get("size_to_gib")
                    rule["size_to_unit"] = "gib"
                for legacy_key in (
                    "publish_age_from_minutes", "publish_age_to_minutes", "size_from_gib", "size_to_gib",
                    "max_age_minutes", "min_size_gib",
                ):
                    rule.pop(legacy_key, None)
        data = SettingsPayload(**raw_config).model_dump()
        seen_sites = set()
        for site in data["sites"]:
            site["id"] = site.get("id") or uuid.uuid4().hex
            if site["id"] in seen_sites:
                site["id"] = uuid.uuid4().hex
            seen_sites.add(site["id"])
            seen_rules = set()
            for collection in ("rss_rules", "cleanup_rules"):
                for rule in site[collection]:
                    rule["id"] = rule.get("id") or uuid.uuid4().hex
                    if rule["id"] in seen_rules:
                        rule["id"] = uuid.uuid4().hex
                    seen_rules.add(rule["id"])
            task_names = [rule["name"] for rule in site["rss_rules"]]
            for rule in site["cleanup_rules"]:
                labels = [label for label in split_terms(rule.get("labels")) if label in task_names]
                rule["labels"] = labels or list(task_names)
        return data
