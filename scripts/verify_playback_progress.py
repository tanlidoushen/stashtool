#!/usr/bin/env python3
"""Emby 播放进度回写 → Stash 专项（照 Stash 官方 track-activity.ts 语义）。

覆盖：起播/进度/暂停/继续/停止、playDuration 增量累加、≥98% 清续播位、
sceneAddPlay 每场只计一次、minimumPlayPercent 门槛、静音事件合并、
单次增量封顶、会话缺 PlaySessionId 兜底、缺 Playing 直接 Stopped、
开关关闭不写库、时长查询回落与缓存。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from stashtool.app import create_app  # noqa: E402
from stashtool.emby.endpoints import playback_progress as pp  # noqa: E402
from stashtool.settings import Settings  # noqa: E402

DURATION = 100.0


class FakeStash:
    async def query(self, *_args, **_kwargs):
        return {}

    async def fetch_image(self, *_args, **_kwargs):
        return {"body": b"", "content_type": "image/jpeg"}

    async def open(self, *_args, **_kwargs):
        raise AssertionError("progress 测试不应打开视频流")


class ProgressTests(unittest.TestCase):
    def setUp(self):
        pp.reset_sessions()
        self.tmp = tempfile.TemporaryDirectory(prefix="stashtool-progress-")
        self.settings = Settings(self.tmp.name)
        self.settings.update({"PLAY_TRACK_ACTIVITY": True, "PLAY_MINIMUM_PERCENT": 0})
        self.app = create_app("emby", settings=self.settings, stash=FakeStash())
        self.client = TestClient(self.app, follow_redirects=False)
        self.headers = {"X-Emby-Token": str(self.settings.get("ACCESS_TOKEN"))}
        self.calls: list[tuple[str, dict]] = []
        self.clock = [10_000.0]
        self.duration_queries = 0
        self._patches = [
            patch.object(pp, "_now", new=lambda: self.clock[0]),
            patch.object(pp, "stash_query", new=self._fake_query),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        pp.reset_sessions()
        self.client.close()
        self.tmp.cleanup()

    async def _fake_query(self, query, variables=None):
        variables = variables or {}
        if "findScene(id: $id)" in query:
            self.duration_queries += 1
            return {"data": {"findScene": {"files": [{"duration": DURATION}]}}}
        if "sceneSaveActivity" in query:
            self.calls.append(("save", dict(variables)))
            return {"data": {"sceneSaveActivity": True}}
        if "sceneAddPlay" in query:
            self.calls.append(("play", dict(variables)))
            return {"data": {"sceneAddPlay": {"count": 1}}}
        raise AssertionError(f"unexpected query: {query}")

    def _tick(self, seconds: float):
        self.clock[0] += seconds

    def _post(self, path: str, item_id: str, position: float = 0.0,
              runtime: float = DURATION, *, event: str | None = None,
              paused: bool = False, session_id: str | None = "sess-1",
              include_position: bool = True):
        play_state = {"IsPaused": paused}
        if include_position:
            play_state["PositionTicks"] = int(position * 10_000_000)
        if session_id is not None:
            play_state["PlaySessionId"] = session_id
        body = {
            "ItemId": item_id,
            "PlayState": play_state,
            "IsPaused": paused,
            "NowPlayingItem": {"RunTimeTicks": int(runtime * 10_000_000)},
        }
        if include_position:
            body["PositionTicks"] = int(position * 10_000_000)
        if event is not None:
            body["EventName"] = event
        resp = self.client.post(f"/emby{path}", json=body, headers=self.headers)
        self.assertEqual(resp.status_code, 204, resp.text)
        return body

    def _saves(self):
        return [v for kind, v in self.calls if kind == "save"]

    def _plays(self):
        return [v for kind, v in self.calls if kind == "play"]

    def test_progress_accumulates_and_clears_at_98_percent(self):
        # 起播 + 10s 首次上报：计一次播放（minimumPlayPercent=0）
        self._post("/Sessions/Playing", "scene-42", 0.0, event="timeupdate")
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-42", 10.0, event="timeupdate")
        self.assertEqual(self._plays(), [{"id": "42"}])
        self.assertEqual(self._saves()[-1],
                         {"id": "42", "resume_time": 10.0, "playDuration": 10.0})

        # 第二次 10s：只累加时长，play_count 不再计；resume_time 覆盖写
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-42", 20.0, event="timeupdate")
        self.assertEqual(len(self._plays()), 1)
        self.assertEqual(self._saves()[-1],
                         {"id": "42", "resume_time": 20.0, "playDuration": 10.0})

        # 拖动：位置变化但墙钟只过 1s，增量仍只算 1s，resume_time 用新位置
        self._tick(1)
        self._post("/Sessions/Playing/Progress", "scene-42", 70.0, event="seek")
        self.assertEqual(self._saves()[-1],
                         {"id": "42", "resume_time": 70.0, "playDuration": 1.0})

        # ≥98%：resume_time 清 0（官方 track-activity：percentCompleted >= 98）
        self._tick(27)
        self._post("/Sessions/Playing/Progress", "scene-42", 97.0, event="timeupdate")
        self.assertEqual(self._saves()[-1]["resume_time"], 97.0)
        self._tick(2)
        self._post("/Sessions/Playing/Progress", "scene-42", 99.0, event="timeupdate")
        self.assertEqual(self._saves()[-1]["resume_time"], 0.0)

        # 停止：会话被清理，增量收尾仍写库
        self._tick(1)
        self._post("/Sessions/Playing/Stopped", "scene-42", 100.0)
        self.assertEqual(self._saves()[-1],
                         {"id": "42", "resume_time": 0.0, "playDuration": 1.0})
        self.assertEqual(pp._SESSIONS, {})
        self.assertEqual(len(self._plays()), 1)

    def test_pause_does_not_count_and_unpause_resumes(self):
        self._post("/Sessions/Playing", "scene-7", 10.0)
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-7", 20.0, event="timeupdate")
        count_before = len(self.calls)

        # 暂停事件：从上次上报到暂停的 5s 属于实际播放，计入
        self._tick(5)
        self._post("/Sessions/Playing/Progress", "scene-7", 25.0,
                   event="pause", paused=True)
        self.assertEqual(self._saves()[-1]["playDuration"], 5.0)
        self.assertEqual(self._saves()[-1]["resume_time"], 25.0)

        # 暂停 120s：继续事件写 resume_time 但不计时长
        self._tick(120)
        self._post("/Sessions/Playing/Progress", "scene-7", 25.0,
                   event="unpause", paused=False)
        self.assertEqual(len(self.calls), count_before + 2)  # pause 那条 + unpause 的 save
        self.assertEqual(self._saves()[-1]["playDuration"], 0.0)
        self.assertEqual(self._saves()[-1]["resume_time"], 25.0)

        # 继续 10s
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-7", 35.0, event="timeupdate")
        self.assertEqual(self._saves()[-1]["playDuration"], 10.0)
        self.assertEqual(self._saves()[-1]["resume_time"], 35.0)

        # Stopped 在暂停状态：不计暂停期间的时长
        self._tick(3)
        self._post("/Sessions/Playing/Progress", "scene-7", 38.0,
                   event="pause", paused=True)
        self._tick(300)
        self._post("/Sessions/Playing/Stopped", "scene-7", 38.0, paused=True)
        self.assertEqual(self._saves()[-1]["playDuration"], 0.0)
        self.assertEqual(self._saves()[-1]["resume_time"], 38.0)

    def test_minimum_play_percent(self):
        self.settings.update({"PLAY_MINIMUM_PERCENT": 50})
        self._post("/Sessions/Playing", "scene-9", 0.0)
        self._tick(30)
        self._post("/Sessions/Playing/Progress", "scene-9", 30.0, event="timeupdate")
        self.assertEqual(self._plays(), [])  # 30% < 50%
        self._tick(25)
        self._post("/Sessions/Playing/Progress", "scene-9", 55.0, event="timeupdate")
        self.assertEqual(self._plays(), [{"id": "9"}])  # 55% >= 50%
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-9", 65.0, event="timeupdate")
        self.assertEqual(len(self._plays()), 1)

    def test_delta_capped_and_quiet_events_batched(self):
        self._post("/Sessions/Playing", "scene-11", 0.0)
        # 界面状态事件不立刻写库，只累计
        self._tick(5)
        self._post("/Sessions/Playing/Progress", "scene-11", 5.0, event="volumechange")
        self.assertEqual(self._saves(), [])
        self._tick(5)
        self._post("/Sessions/Playing/Progress", "scene-11", 10.0, event="timeupdate")
        self.assertEqual(self._saves()[-1]["playDuration"], 10.0)
        # 长时间无上报：单次增量封顶 60s
        self._tick(300)
        self._post("/Sessions/Playing/Progress", "scene-11", 310.0, event="timeupdate")
        self.assertEqual(self._saves()[-1]["playDuration"], 60.0)

    def test_missing_session_id_falls_back_to_item(self):
        self._post("/Sessions/Playing", "scene-12", 0.0, session_id="sess-a")
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-12", 10.0,
                   event="timeupdate", session_id=None)
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-12", 20.0,
                   event="timeupdate", session_id="sess-a")
        deltas = [s["playDuration"] for s in self._saves()]
        self.assertEqual(deltas, [10.0, 10.0])
        self.assertEqual(len(self._plays()), 1)

    def test_stopped_without_prior_events_saves_resume(self):
        self._post("/Sessions/Playing/Stopped", "scene-13", 40.0)
        self.assertEqual(self._saves(), [{"id": "13", "resume_time": 40.0,
                                          "playDuration": 0.0}])
        self.assertEqual(self._plays(), [])

    def test_duration_fallback_query_and_cache(self):
        self._post("/Sessions/Playing", "scene-14", 0.0, runtime=0.0)
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-14", 10.0,
                   event="timeupdate", runtime=0.0)
        self.assertEqual(self.duration_queries, 1)
        self.assertEqual(self._plays(), [{"id": "14"}])  # 已知时长 100s，10s 达 0% 门槛
        # 第二次播放同一场景：时长缓存命中，不再查 GraphQL
        self._post("/Sessions/Playing/Stopped", "scene-14", 20.0, runtime=0.0)
        self._post("/Sessions/Playing", "scene-14", 0.0, runtime=0.0, session_id="sess-2")
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-14", 10.0,
                   event="timeupdate", runtime=0.0, session_id="sess-2")
        self.assertEqual(self.duration_queries, 1)

    def test_toggle_off_and_non_scene_items(self):
        self.settings.update({"PLAY_TRACK_ACTIVITY": False})
        self._post("/Sessions/Playing", "scene-15", 0.0)
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "scene-15", 10.0, event="timeupdate")
        self._post("/Sessions/Playing/Stopped", "scene-15", 12.0)
        self.assertEqual(self.calls, [])
        self.settings.update({"PLAY_TRACK_ACTIVITY": True})

        self._post("/Sessions/Playing", "group-5", 0.0)
        self._tick(10)
        self._post("/Sessions/Playing/Progress", "group-5", 10.0, event="timeupdate")
        self._post("/Sessions/Playing/Stopped", "group-5", 12.0)
        self.assertEqual(self.calls, [])
        self.assertEqual(pp._SESSIONS, {})

    def test_playing_response_is_204_even_with_bad_body(self):
        resp = self.client.post("/emby/Sessions/Playing", content=b"not-json",
                                headers={**self.headers, "Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 204)
        resp = self.client.post("/emby/Sessions/Playing/Ping", headers=self.headers)
        self.assertEqual(resp.status_code, 204)
        # 未认证仍要 401（不能给匿名请求敞口写 Stash）
        resp = self.client.post("/emby/Sessions/Playing/Progress",
                                json={"ItemId": "scene-1", "PositionTicks": 0})
        self.assertEqual(resp.status_code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
