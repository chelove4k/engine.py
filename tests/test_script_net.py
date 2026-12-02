"""Тесты скриптового `self.Net`, событий и звука.

Запуск из каталога движка::

    python -m unittest tests.test_script_net -v
"""

from __future__ import annotations

import os
import queue
import sys
import types
import unittest
import wave
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pyengine.audio import (
    AudioManager,
    ScriptAudio,
    SoundSource,
    _resolve,
)
from net.engine_world import EngineWorld
from net.script_api import ScriptNet
from pyengine.scripter_runner import scripter_runner as Runner


class ScriptNetTests(unittest.TestCase):
    def test_solo_defaults(self):
        net = ScriptNet()
        self.assertEqual(net.role, "solo")
        self.assertTrue(net.is_solo)
        self.assertFalse(net.is_server)
        self.assertFalse(net.is_client)
        self.assertFalse(net.is_online)
        self.assertIsNone(net.player_id)
        self.assertEqual(net.owner_render_id, 0)
        self.assertEqual(net.player_count, 1)
        self.assertEqual(net.max_players, 1)
        self.assertFalse(net.is_owner(1))
        self.assertFalse(net.is_owner(1))

    def test_client_role_and_ownership(self):
        net = ScriptNet(
            role="client",
            player_id=7,
            owner_render_id=42,
            max_players=8,
        )
        self.assertTrue(net.is_client)
        self.assertTrue(net.is_online)
        self.assertEqual(net.player_id, 7)
        self.assertEqual(net.owner_render_id, 42)
        self.assertEqual(net.player_count, 8)
        self.assertEqual(net.max_players, 8)
        self.assertTrue(net.is_owner(42))
        self.assertTrue(net.is_owner(types.SimpleNamespace(_render_id=42)))
        self.assertTrue(net.is_owner({"render_id": 42}))
        self.assertFalse(net.is_owner(43))
        self.assertFalse(net.is_owner(None))

    def test_server_role_uses_live_player_count(self):
        counts = [2]
        net = ScriptNet(
            role="server",
            player_count_provider=lambda: counts[0],
        )
        self.assertTrue(net.is_server)
        self.assertIsNone(net.player_id)
        self.assertEqual(net.player_count, 2)
        counts[0] = 5
        self.assertEqual(net.player_count, 5)
        self.assertFalse(net.is_owner(1))

    def test_send_event_routes_payload_and_wraps_non_dict(self):
        sent = []
        net = ScriptNet(role="server", send=lambda name, payload: sent.append(
            (name, payload)
        ))

        self.assertTrue(net.send_event("boom", {"x": 1}))
        self.assertTrue(net.send_event("ping"))
        self.assertTrue(net.send_event("value", 5))

        self.assertEqual(sent, [
            ("boom", {"x": 1}),
            ("ping", {}),
            ("value", {"value": 5}),
        ])

    def test_send_event_rejects_empty_name(self):
        net = ScriptNet(send=lambda name, payload: None)
        with self.assertRaises(ValueError):
            net.send_event("")
        with self.assertRaises(ValueError):
            net.send_event(None)

    def test_send_event_without_transport_is_safe(self):
        self.assertFalse(ScriptNet().send_event("x", {}))

    def test_send_event_to_server_targets_one_client(self):
        calls = []
        net = ScriptNet(
            role="server",
            send=lambda name, payload: calls.append(("all", name, payload)),
            send_to=lambda target, name, payload: (
                calls.append((target, name, payload)) or True
            ),
        )

        self.assertTrue(net.send_event_to(7, "hit", {"x": 1}))
        self.assertTrue(net.send_event_to(7, "value", 5))

        self.assertEqual(calls, [
            (7, "hit", {"x": 1}),
            (7, "value", {"value": 5}),
        ])

    def test_send_event_to_client_is_local(self):
        sent = []
        net = ScriptNet(
            role="client",
            player_id=3,
            send=lambda name, payload: sent.append((name, payload)),
            send_to=lambda *args: False,
        )

        self.assertTrue(net.send_event_to(99, "boom", {"x": 1}))
        self.assertEqual(sent, [("boom", {"x": 1})])

    def test_send_event_to_validates_name_and_target(self):
        net = ScriptNet(role="server", send_to=lambda *args: True)
        with self.assertRaises(ValueError):
            net.send_event_to(1, "")
        for target in (0, -1, None, "abc"):
            with self.assertRaises(ValueError):
                net.send_event_to(target, "x", {})

    def test_send_event_to_without_transport_is_safe(self):
        self.assertFalse(ScriptNet(role="server").send_event_to(1, "x", {}))

    def test_spawn_for_server_calls_spawn(self):
        calls = []
        created = object()
        net = ScriptNet(
            role="server",
            spawn=lambda target, data: calls.append((target, data)) or created,
        )

        self.assertIs(net.spawn_for(3, {"object_type": "x"}), created)
        self.assertEqual(calls, [(3, {"object_type": "x"})])

    def test_spawn_for_is_server_only(self):
        for role in ("solo", "client"):
            net = ScriptNet(role=role, spawn=lambda *args: object())
            with self.assertRaises(RuntimeError):
                net.spawn_for(1, {})

    def test_spawn_for_validates_player_and_transport(self):
        net = ScriptNet(role="server", spawn=lambda *args: object())
        for target in (0, -1, None, "abc"):
            with self.assertRaises(ValueError):
                net.spawn_for(target, {})
        with self.assertRaises(RuntimeError):
            ScriptNet(role="server").spawn_for(1, {})

    def test_set_owner_render_id_updates_ownership(self):
        net = ScriptNet(role="client", owner_render_id=0)
        self.assertFalse(net.is_owner(9))
        self.assertEqual(net.set_owner_render_id(9), 9)
        self.assertTrue(net.is_owner(9))
        self.assertEqual(net.set_owner_render_id(None), 0)
        self.assertFalse(net.is_owner(9))


class ScriptAudioTests(unittest.TestCase):
    def make_audio(self):
        sent = []

        class Net:
            def send_event(self, name, payload):
                sent.append((name, payload))
                return True

        return ScriptAudio(Net()), sent

    def test_play_translates_to_event(self):
        audio, sent = self.make_audio()
        self.assertTrue(audio.play("hit.wav", volume=0.5, pan=-1.0))
        self.assertEqual(sent, [(
            "audio.play",
            {
                "path": "hit.wav",
                "volume": 0.5,
                "pan": -1.0,
                "loop": False,
                "speed": 1.0,
            },
        )])

    def test_positional_play_includes_source_in_payload(self):
        audio, sent = self.make_audio()
        self.assertTrue(audio.play(
            "shot",
            volume=0.8,
            source=(10.0, 20.0),
            min_distance=5.0,
            max_distance=100.0,
            rolloff=2.0,
        ))
        name, payload = sent[0]
        self.assertEqual(name, "audio.play")
        self.assertTrue(payload["spatial"])
        self.assertEqual(payload["source"], {
            "x": 10.0,
            "y": 20.0,
            "min_distance": 5.0,
            "max_distance": 100.0,
            "rolloff": 2.0,
        })

    def test_explicit_non_spatial_drops_source(self):
        audio, sent = self.make_audio()
        audio.play("shot", source=(1.0, 2.0), spatial=False)
        self.assertNotIn("source", sent[0][1])
        self.assertNotIn("spatial", sent[0][1])

    def test_set_spatial_translates_to_event(self):
        audio, sent = self.make_audio()
        audio.set_spatial(False)
        self.assertEqual(sent, [("audio.spatial", {"enabled": False})])

    def test_play_accepts_object_with_visual_position(self):
        audio, sent = self.make_audio()
        obj = types.SimpleNamespace(
            Visual=types.SimpleNamespace(
                position=types.SimpleNamespace(x=3.0, y=4.0)
            )
        )
        audio.play("hit", source=obj)
        self.assertEqual(sent[0][1]["source"]["x"], 3.0)
        self.assertEqual(sent[0][1]["source"]["y"], 4.0)

    def test_music_stop_and_volume_translate_to_events(self):
        audio, sent = self.make_audio()
        audio.play_music("theme.ogg", volume=0.4)
        audio.music("other.ogg")
        audio.stop("hit.wav")
        audio.stop()
        audio.stop_music()
        audio.stop_all()
        audio.set_volume(0.2)

        self.assertEqual([name for name, _ in sent], [
            "audio.music",
            "audio.music",
            "audio.stop",
            "audio.stop",
            "audio.stop_music",
            "audio.stop_all",
            "audio.volume",
        ])
        self.assertEqual(sent[0][1], {
            "path": "theme.ogg", "volume": 0.4, "loop": True,
        })
        self.assertEqual(sent[2][1], {"path": "hit.wav"})
        self.assertEqual(sent[3][1], {})
        self.assertEqual(sent[6][1], {"volume": 0.2})

    def test_none_net_is_noop(self):
        audio = ScriptAudio(None)
        self.assertFalse(audio.play("x.wav"))
        self.assertFalse(audio.stop_all())

    def test_transport_errors_are_swallowed(self):
        class Broken:
            def send_event(self, name, payload):
                raise RuntimeError("boom")

        self.assertFalse(ScriptAudio(Broken()).play("x.wav"))


class EngineWorldScriptEventsTests(unittest.TestCase):
    def make_world(self, events=None, sink=None):
        return EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            script_events=events,
            event_sink=sink,
        )

    def test_poll_drains_events_and_skips_invalid(self):
        events = queue.Queue()
        events.put({"name": "one", "payload": {"x": 1}})
        events.put("bad")
        events.put({"name": "", "payload": {}})
        events.put({"name": "two", "payload": None})
        events.put({"name": "three", "payload": 7})
        received = []
        world = self.make_world(events, lambda name, payload: received.append(
            (name, payload)
        ))

        self.assertEqual(world.poll_script_events(), 3)
        self.assertEqual(received, [
            ("one", {"x": 1}),
            ("two", {}),
            ("three", {"value": 7}),
        ])
        self.assertEqual(world.poll_script_events(), 0)

    def test_sink_failure_does_not_stop_other_events(self):
        events = queue.Queue()
        events.put({"name": "first", "payload": {}})
        events.put({"name": "second", "payload": {}})
        received = []

        def sink(name, payload):
            if name == "first":
                raise RuntimeError("transport")
            received.append(name)

        world = self.make_world(events, sink)
        self.assertEqual(world.poll_script_events(), 1)
        self.assertEqual(received, ["second"])

    def test_no_queue_and_no_sink_are_safe(self):
        self.assertEqual(self.make_world().poll_script_events(), 0)
        events = queue.Queue()
        events.put({"name": "lost", "payload": {}})
        world = self.make_world(events, None)
        self.assertEqual(world.poll_script_events(), 0)

    def test_scene_reset_drops_stale_events(self):
        events = queue.Queue()
        events.put({"name": "old", "payload": {}})
        world = self.make_world(events, lambda name, payload: None)
        world._drain_script_events()
        self.assertTrue(events.empty())

    def test_targeted_event_uses_targeted_sink(self):
        events = queue.Queue()
        events.put({"name": "hit", "payload": {"x": 1}, "target": 7})
        received = []
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            script_events=events,
            event_sink=lambda name, payload: received.append(
                ("all", name, payload)
            ),
            targeted_event_sink=lambda client_id, name, payload: (
                received.append((client_id, name, payload))
            ),
        )

        self.assertEqual(world.poll_script_events(), 1)
        self.assertEqual(received, [(7, "hit", {"x": 1})])

    def test_targeted_event_without_sink_is_dropped(self):
        events = queue.Queue()
        events.put({"name": "hit", "payload": {}, "target": 7})
        received = []
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            script_events=events,
            event_sink=lambda name, payload: received.append(name),
        )

        self.assertEqual(world.poll_script_events(), 0)
        self.assertEqual(received, [])

    def test_rejected_targeted_event_is_not_counted(self):
        events = queue.Queue()
        events.put({"name": "hit", "payload": {}, "target": 7})
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            script_events=events,
            targeted_event_sink=lambda *args: 0,
        )

        self.assertEqual(world.poll_script_events(), 0)

    def test_invalid_target_is_ignored(self):
        events = queue.Queue()
        events.put({"name": "hit", "payload": {}, "target": "abc"})
        events.put({"name": "hit", "payload": {}, "target": 0})
        received = []
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            script_events=events,
            targeted_event_sink=lambda *args: received.append(args),
        )

        self.assertEqual(world.poll_script_events(), 0)
        self.assertEqual(received, [])


class EngineWorldDynamicOwnersTests(unittest.TestCase):
    def make_world(self, network_events):
        return EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            network_events=network_events,
        )

    def test_claim_event_binds_owner(self):
        events = queue.Queue()
        events.put({
            "render_id": 42,
            "owner_client_id": 3,
            "has_visual": False,
        })
        world = self.make_world(events)

        world.poll_network_events()

        self.assertEqual(world.owner_of(42), 3)

    def test_removed_event_drops_dynamic_owner(self):
        events = queue.Queue()
        events.put({"render_id": 42, "owner_client_id": 3})
        world = self.make_world(events)
        world.poll_network_events()

        events.put({"render_id": 42, "removed": True})
        world.poll_network_events()

        self.assertIsNone(world.owner_of(42))

    def test_spawn_event_is_forwarded_to_owner(self):
        events = queue.Queue()
        events.put({
            "render_id": 42,
            "owner_client_id": 3,
            "spawn": {
                "data": {"object_type": "dynamic_object"},
                "object_key": "bullet",
            },
        })
        received = []
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            network_events=events,
            targeted_event_sink=lambda client_id, name, payload: (
                received.append((client_id, name, payload))
            ),
        )

        world.poll_network_events()

        self.assertEqual(
            received,
            [(
                3,
                "engine.net_spawn",
                {
                    "render_id": 42,
                    "object": {"object_type": "dynamic_object"},
                    "object_key": "bullet",
                },
            )],
        )

    def test_removal_notifies_owner_to_drop_prediction(self):
        events = queue.Queue()
        events.put({"render_id": 42, "owner_client_id": 3})
        received = []
        world = EngineWorld(
            worker_queue=queue.SimpleQueue(),
            visual_cache=types.SimpleNamespace(),
            network_events=events,
            targeted_event_sink=lambda client_id, name, payload: (
                received.append((client_id, name, payload))
            ),
        )
        world.poll_network_events()

        events.put({"render_id": 42, "removed": True})
        world.poll_network_events()

        self.assertEqual(
            received[-1],
            (3, "engine.net_despawn", {"render_id": 42}),
        )

    def test_owned_by_lists_player_and_dynamic_ids(self):
        world = self.make_world(queue.Queue())
        world.owner_by_client[3] = 7
        world.client_by_owner.update({7: 3, 42: 3, 43: 5})

        self.assertEqual(sorted(world.owned_by(3)), [7, 42])
        self.assertEqual(world.owned_by(9), ())

    def test_leave_drops_all_dynamic_owners_of_client(self):
        world = self.make_world(queue.Queue())
        world.client_by_owner.update({42: 3, 43: 3, 44: 5})

        world.on_leave(3)

        self.assertIsNone(world.owner_of(42))
        self.assertIsNone(world.owner_of(43))
        self.assertEqual(world.owner_of(44), 5)

    def test_scene_reset_drops_dynamic_owners(self):
        world = self.make_world(queue.Queue())
        world.client_by_owner.update({42: 3})

        world.apply_scene(owner_slots=[], replicated_ids=[], client_ids=[])

        self.assertIsNone(world.owner_of(42))


class RunnerScriptNetTests(unittest.TestCase):
    def make_runner(self, role, player_id=None, owner=0, max_players=0):
        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.net = None
        runner.net_role = role
        runner.net_player_id = player_id
        runner.net_owner_render_id = owner
        runner.net_max_players = max_players
        runner.net_script_events = queue.Queue()
        runner.render_in_stream = queue.Queue()
        runner.script_net = runner._scripter_runner__build_script_net()
        return runner

    def test_server_net_writes_to_script_event_queue(self):
        runner = self.make_runner("server", max_players=4)
        runner.net = types.SimpleNamespace(sources={1: object(), 2: object()})
        net = runner.script_net

        self.assertTrue(net.is_server)
        self.assertEqual(net.player_count, 2)
        self.assertTrue(net.send_event("boom", {"x": 1}))
        self.assertEqual(
            runner.net_script_events.get_nowait(),
            {"name": "boom", "payload": {"x": 1}},
        )

    def test_server_net_targets_event_to_one_client(self):
        runner = self.make_runner("server")
        net = runner.script_net

        self.assertTrue(net.send_event_to(4, "private", {"x": 1}))
        self.assertEqual(
            runner.net_script_events.get_nowait(),
            {"name": "private", "payload": {"x": 1}, "target": 4},
        )

    def test_server_net_rejects_unknown_target(self):
        runner = self.make_runner("server")
        runner.net = types.SimpleNamespace(sources={1: object()})
        net = runner.script_net

        self.assertFalse(net.send_event_to(2, "private", {}))
        self.assertTrue(runner.net_script_events.empty())
        self.assertTrue(net.send_event_to(1, "private", {}))
        self.assertEqual(
            runner.net_script_events.get_nowait()["target"], 1
        )

    def test_client_net_writes_engine_event_locally(self):
        runner = self.make_runner("client", player_id=3, owner=55, max_players=8)
        net = runner.script_net

        self.assertTrue(net.is_client)
        self.assertEqual(net.player_id, 3)
        self.assertTrue(net.is_owner(55))
        self.assertEqual(net.player_count, 8)
        self.assertTrue(net.send_event("audio.play", {"path": "x.wav"}))
        self.assertEqual(runner.render_in_stream.get_nowait(), {
            "command": "engine_event",
            "name": "audio.play",
            "payload": {"path": "x.wav"},
        })

    def test_solo_net_is_local(self):
        runner = self.make_runner("solo")
        net = runner.script_net

        self.assertTrue(net.is_solo)
        self.assertIsNone(net.player_id)
        self.assertTrue(net.send_event("hello", {}))
        self.assertEqual(
            runner.render_in_stream.get_nowait()["command"],
            "engine_event",
        )

    def test_set_net_owner_updates_live_script_net(self):
        runner = self.make_runner("client", player_id=3, owner=55)
        net = runner.script_net

        runner._scripter_runner__handle_worker_message({
            "proc_id": 0,
            "command": "set_net_owner",
            "owner_render_id": 77,
        })

        # Живые скрипты держат ссылку на тот же объект `self.Net`.
        self.assertIs(runner.script_net, net)
        self.assertEqual(runner.net_owner_render_id, 77)
        self.assertEqual(net.owner_render_id, 77)
        self.assertTrue(net.is_owner(77))
        self.assertFalse(net.is_owner(55))

    def test_spawn_for_creates_object_and_claims_owner(self):
        runner = self.make_runner("server")
        source = object()
        runner.net = types.SimpleNamespace(
            sources={5: source},
            bindings={},
        )
        runner.net_object_events = queue.Queue()

        class Existing:
            GameObject = types.SimpleNamespace(_render_id=101)

            def __init__(self):
                self.sources = []

            def bind_input(self, current):
                self.sources.append(current)

        existing = Existing()
        runner._scripts = {0: (existing, 0, "existing.py")}
        created = types.SimpleNamespace(_render_id=101)

        with patch(
            "pyengine.scripter_runner.create_object", return_value=created
        ) as create, patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            result = runner.script_net.spawn_for(5, {"object_type": "x"})

        self.assertIs(result, created)
        create.assert_called_once_with(
            {"object_type": "x"}, deps={}
        )
        self.assertEqual(runner.net.bindings, {101: 5})
        self.assertEqual(existing.sources, [source])
        self.assertEqual(
            runner.net_object_events.get_nowait(),
            {
                "render_id": 101,
                "owner_client_id": 5,
                "has_visual": False,
            },
        )

    def test_spawn_for_sends_prediction_payload_to_owner(self):
        runner = self.make_runner("server")
        runner.net = types.SimpleNamespace(sources={5: object()}, bindings={})
        runner.net_object_events = queue.Queue()
        runner._scripts = {}
        created = types.SimpleNamespace(
            _render_id=101,
            _id="bullet",
            dict_data={
                "object_type": "dynamic_object",
                "scripting": {
                    "scripts": [],
                    "network": {
                        "authority": "server",
                        "replication": "all",
                        "prediction": "owner",
                        "input": "owner",
                    },
                },
            },
        )

        with patch(
            "pyengine.scripter_runner.create_object", return_value=created
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            runner.script_net.spawn_for(5, {"object_type": "dynamic_object"})

        event = runner.net_object_events.get_nowait()
        self.assertEqual(event["render_id"], 101)
        self.assertEqual(event["owner_client_id"], 5)
        self.assertEqual(event["spawn"]["object_key"], "bullet")
        self.assertEqual(
            event["spawn"]["data"]["scripting"]["network"]["prediction"],
            "owner",
        )

    def test_spawn_for_skips_payload_for_non_predicted_object(self):
        runner = self.make_runner("server")
        runner.net = types.SimpleNamespace(sources={}, bindings={})
        runner.net_object_events = queue.Queue()
        runner._scripts = {}
        created = types.SimpleNamespace(
            _render_id=9,
            _id="npc",
            dict_data={
                "scripting": {
                    "network": {
                        "authority": "server",
                        "replication": "all",
                    },
                },
            },
        )

        with patch(
            "pyengine.scripter_runner.create_object", return_value=created
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            runner.script_net.spawn_for(3, {"object_type": "npc"})

        self.assertNotIn("spawn", runner.net_object_events.get_nowait())

    def test_spawn_before_net_start_is_applied_later(self):
        runner = self.make_runner("server")
        runner.net = None
        runner.net_object_events = queue.Queue()
        runner._scripts = {}
        created = types.SimpleNamespace(_render_id=9)

        with patch(
            "pyengine.scripter_runner.create_object", return_value=created
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            runner.script_net.spawn_for(4, {"object_type": "x"})

        self.assertEqual(runner._pending_owner_claims, {9: 4})

        runner._scripter_runner__start_net({"repeat_ticks": 0})

        self.assertEqual(runner.net.bindings, {9: 4})
        self.assertEqual(runner._pending_owner_claims, {})

    def test_spawn_for_claims_every_object_in_list(self):
        runner = self.make_runner("server")
        runner.net = types.SimpleNamespace(sources={}, bindings={})
        runner.net_object_events = queue.Queue()
        runner._scripts = {}
        created = [
            types.SimpleNamespace(_render_id=11),
            types.SimpleNamespace(_render_id=12),
        ]

        with patch(
            "pyengine.scripter_runner.create_object", return_value=created
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            self.assertIs(
                runner.script_net.spawn_for(2, [{"object_type": "a"}]),
                created,
            )

        self.assertEqual(runner.net.bindings, {11: 2, 12: 2})

    def test_leave_removes_objects_spawned_for_player(self):
        from net.simulation import ServerSimulation

        runner = self.make_runner("server")
        runner.net = ServerSimulation()
        runner.net.join(5, 10)
        runner.net_object_events = queue.Queue()
        runner._scripts = {}

        class Spawned:
            def __init__(self, render_id):
                self._render_id = render_id
                self.removed = 0

            def remove(self):
                self.removed += 1

        first = Spawned(11)
        second = Spawned(12)
        with patch(
            "pyengine.scripter_runner.create_object", return_value=[first, second]
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            runner.script_net.spawn_for(5, [{"object_type": "a"}])

        runner._scripter_runner__handle_worker_message({
            "command": "net_leave", "client_id": 5,
        })

        self.assertEqual((first.removed, second.removed), (1, 1))
        self.assertEqual(runner._spawned_objects, {})
        self.assertEqual(runner.net.bindings, {})

    def test_leave_sends_remove_for_real_game_object_without_holding_it(self):
        from net.simulation import ServerSimulation

        runner = self.make_runner("server")
        runner.net = ServerSimulation()
        runner.net.join(5, 10)
        runner.net_object_events = queue.Queue()
        runner._scripts = {}
        stream = queue.Queue()

        class Spawned:
            _render_id = 11
            _id = "spawned-item"
            _generation = 3
            _main_in_stream = stream

        with patch(
            "pyengine.scripter_runner.create_object", return_value=Spawned()
        ), patch.object(
            Runner,
            "_scripter_runner__spawn_dependencies",
            return_value={},
        ):
            runner.script_net.spawn_for(5, {"object_type": "item"})

        # В трекинге лежит команда, а не сам GameObject.
        self.assertIsInstance(runner._spawned_objects[5][0], tuple)

        runner._scripter_runner__handle_worker_message({
            "command": "net_leave", "client_id": 5,
        })

        self.assertEqual(stream.get_nowait(), {
            "command": "remove",
            "id": "spawned-item",
            "generation": 3,
        })
        self.assertEqual(runner._spawned_objects, {})

    def test_net_scene_reset_drops_spawn_tracking_without_removing(self):
        from net.simulation import ServerSimulation

        runner = self.make_runner("server")
        runner.net = ServerSimulation()
        runner._scripts = {}

        class Spawned:
            def __init__(self):
                self.removed = 0

            def remove(self):
                self.removed += 1

        spawned = Spawned()
        runner._spawned_objects = {5: [spawned]}
        runner._net_repeat_ticks = 0

        runner._scripter_runner__handle_worker_message({
            "command": "net_scene_reset",
        })

        self.assertEqual(spawned.removed, 0)
        self.assertEqual(runner._spawned_objects, {})
        self.assertIsInstance(runner.net, ServerSimulation)


class PlayerLifecyclePipelineTests(unittest.TestCase):
    """Сквозной путь EngineWorld → worker → хуки скрипта → spawn/cleanup."""

    class Spawned:
        def __init__(self, render_id):
            self._render_id = int(render_id)
            self.removed = 0

        def remove(self):
            self.removed += 1

    class HookScript:
        def __init__(self, runner):
            self.runner = runner
            self.GameObject = types.SimpleNamespace(_render_id=10)
            self.joins = []
            self.leaves = []
            self.bound = "unset"
            self.created = []

        def set_strict_tick(self, enabled=True):
            pass

        def bind_input(self, source):
            self.bound = source

        def dispatch_player_event(self, data):
            if data.get("action") == "join":
                self.joins.append(dict(data))
                self.created.append(
                    self.runner.script_net.spawn_for(
                        data["client_id"], {"object_type": "item"}
                    )
                )
            else:
                self.leaves.append(dict(data))

    def make_runner(self, worker_queue, script):
        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.worker_queue = worker_queue
        runner._scripts = {0: (script, 0, "hook.py")}
        runner._spawned_objects = {}
        runner.net = None
        runner.net_role = "server"
        runner.net_player_id = None
        runner.net_owner_render_id = 0
        runner.net_max_players = 4
        runner.net_script_events = queue.Queue()
        runner.net_object_events = queue.Queue()
        runner.render_in_stream = queue.Queue()
        runner.script_net = runner._scripter_runner__build_script_net()
        return runner

    @staticmethod
    def pump(world, runner):
        while True:
            try:
                message = world.worker_queue.get_nowait()
            except queue.Empty:
                return
            proc_id = message.get("proc_id")
            if proc_id is not None and int(proc_id) != runner.id:
                continue
            runner._scripter_runner__handle_worker_message(message)

    def test_join_spawn_and_leave_cleanup_through_real_world(self):
        worker_queue = queue.Queue()
        world = EngineWorld(
            worker_queue=worker_queue,
            visual_cache=None,
            owner_slots=[10],
            replicated_ids=[10],
        )
        script = self.HookScript(runner=None)
        runner = self.make_runner(worker_queue, script)
        script.runner = runner
        runner._scripter_runner__handle_worker_message({
            "proc_id": 0, "command": "net_start",
        })

        created = []
        next_id = iter((20, 21, 22))

        def make_object(_data, deps=None):
            item = self.Spawned(next(next_id))
            created.append(item)
            return item

        world.set_player_name(1, "Алиса")
        with patch("pyengine.scripter_runner.create_object", side_effect=make_object), \
                patch.object(
                    Runner,
                    "_scripter_runner__spawn_dependencies",
                    return_value={},
                ):
            world.on_join(1)
            self.pump(world, runner)

            self.assertEqual(len(script.joins), 1)
            self.assertEqual(script.joins[0]["name"], "Алиса")
            self.assertEqual(script.joins[0]["render_id"], 10)
            self.assertFalse(script.joins[0]["scene_reset"])
            self.assertEqual(script.created, [created[0]])
            self.assertEqual(runner.net.bindings[20], 1)
            self.assertEqual(runner._spawned_objects[1], [created[0]])

            world.on_leave(1)
            self.pump(world, runner)

            self.assertEqual(created[0].removed, 1)
            self.assertEqual(runner._spawned_objects, {})
            self.assertEqual(len(script.leaves), 1)
            self.assertEqual(script.leaves[0]["name"], "Алиса")
            self.assertNotIn(20, runner.net.bindings)

            world.apply_scene(
                owner_slots=[10],
                replicated_ids=[10],
                client_ids=[1],
            )
            self.pump(world, runner)

            self.assertEqual(len(script.joins), 2)
            self.assertTrue(script.joins[1]["scene_reset"])
            self.assertEqual(script.created[1], created[1])
            self.assertEqual(runner.net.bindings[21], 1)


class SoundSourceTests(unittest.TestCase):
    def test_gain_falls_between_distances(self):
        source = SoundSource(100.0, 0.0, min_distance=50.0, max_distance=250.0)
        self.assertAlmostEqual(source.gain_to((100.0, 0.0)), 1.0)
        self.assertAlmostEqual(source.gain_to((150.0, 0.0)), 1.0)
        self.assertAlmostEqual(source.gain_to((200.0, 0.0)), 0.75)
        self.assertAlmostEqual(source.gain_to((300.0, 0.0)), 0.25)
        self.assertEqual(source.gain_to((350.0, 0.0)), 0.0)

    def test_rolloff_makes_falloff_faster(self):
        soft = SoundSource(0.0, 0.0, max_distance=100.0, rolloff=1.0)
        steep = SoundSource(0.0, 0.0, max_distance=100.0, rolloff=2.0)
        self.assertGreater(
            soft.gain_to((50.0, 0.0)), steep.gain_to((50.0, 0.0))
        )
        self.assertAlmostEqual(steep.gain_to((50.0, 0.0)), 0.25)

    def test_zero_rolloff_disables_attenuation(self):
        source = SoundSource(0.0, 0.0, max_distance=100.0, rolloff=0.0)
        self.assertEqual(source.gain_to((99.0, 0.0)), 1.0)
        self.assertEqual(source.gain_to((200.0, 0.0)), 0.0)

    def test_pan_follows_direction_to_source(self):
        source = SoundSource(100.0, 0.0)
        self.assertAlmostEqual(source.pan_to((150.0, 0.0)), -1.0)
        self.assertAlmostEqual(source.pan_to((50.0, 0.0)), 1.0)
        self.assertEqual(source.pan_to((100.0, 0.0)), 0.0)
        self.assertEqual(source.pan_to((100.0, 50.0)), 0.0)
        self.assertAlmostEqual(
            source.pan_to((0.0, 100.0)), 2 ** -0.5, places=5
        )

    def test_payload_roundtrip_and_overrides(self):
        source = SoundSource(
            1.0, 2.0, min_distance=3.0, max_distance=4.0, rolloff=5.0
        )
        restored = SoundSource.from_value(source.to_payload())
        self.assertEqual(
            (
                restored.x,
                restored.y,
                restored.min_distance,
                restored.max_distance,
                restored.rolloff,
            ),
            (1.0, 2.0, 3.0, 4.0, 5.0),
        )
        overridden = SoundSource.from_value(
            source.to_payload(), max_distance=50.0
        )
        self.assertEqual(overridden.max_distance, 50.0)
        self.assertEqual(overridden.min_distance, 3.0)

    def test_invalid_values_are_safe(self):
        self.assertIsNone(SoundSource.from_value(None))
        self.assertIsNone(SoundSource.from_value(object()))
        source = SoundSource(0.0, 0.0, min_distance=100.0, max_distance=10.0)
        self.assertEqual(source.max_distance, 100.0)


class AudioPathResolutionTests(unittest.TestCase):
    def test_logical_name_finds_packaged_sound(self):
        from pathlib import Path

        for name in ("shot", "shot.wav", "hit"):
            path = Path(_resolve(name))
            self.assertTrue(path.is_file(), path)
            self.assertEqual(path.parent.name, "sounds")

    def test_explicit_path_is_kept(self):
        from pathlib import Path

        target = (
            Path(__file__).resolve().parents[1]
            / "access"
            / "resources"
            / "sounds"
            / "shot.wav"
        )
        self.assertEqual(Path(_resolve(str(target))), target.resolve())

    def test_missing_sound_does_not_raise(self):
        from pathlib import Path

        self.assertFalse(Path(_resolve("definitely_missing")).is_file())


class _FakeSound:
    def __init__(self):
        self.plays = []
        self.stops = []
        self.volumes = []

    def play(self, **kwargs):
        player = types.SimpleNamespace(**kwargs)
        self.plays.append((kwargs, player))
        return player

    def stop(self, player):
        self.stops.append(player)

    def set_volume(self, volume, player):
        self.volumes.append((volume, player))


class AudioManagerTests(unittest.TestCase):
    def make_manager(self, sound=None, loader_error=None):
        sound = sound or _FakeSound()

        def load_sound(path, streaming=False):
            if loader_error is not None:
                raise loader_error
            return sound

        fake = types.SimpleNamespace(load_sound=load_sound)
        patcher = patch.dict(sys.modules, {"arcade": fake})
        patcher.start()
        self.addCleanup(patcher.stop)
        return AudioManager(), sound

    def test_play_clamps_volume_and_remembers_player(self):
        manager, sound = self.make_manager()
        player = manager.play("hit.wav", volume=2.0, pan=-3.0, loop=True)
        self.assertIsNotNone(player)
        self.assertEqual(sound.plays[0][0], {
            "volume": 1.0, "pan": -1.0, "loop": True, "speed": 1.0,
        })
        self.assertEqual(manager.loaded, 1)
        self.assertEqual(manager.stop("hit.wav"), 1)
        self.assertEqual(sound.stops, [player])

    def test_music_replaces_previous_and_stops(self):
        manager, sound = self.make_manager()
        first = manager.play_music("a.ogg")
        second = manager.play_music("b.ogg")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIn(first, sound.stops)
        self.assertTrue(manager.is_music_playing)
        manager.stop_music()
        self.assertFalse(manager.is_music_playing)

    def test_missing_file_is_cached_as_failure(self):
        manager, _sound = self.make_manager(loader_error=OSError("missing"))
        self.assertIsNone(manager.play("missing.wav"))
        self.assertIsNone(manager.play("missing.wav"))
        self.assertEqual(manager.loaded, 0)

    def test_stop_all_stops_effects_and_music(self):
        manager, sound = self.make_manager()
        manager.play("a.wav")
        manager.play("b.wav")
        manager.play_music("theme.ogg")
        self.assertGreaterEqual(manager.stop_all(), 3)
        self.assertFalse(manager.is_music_playing)

    def test_set_volume_updates_master_and_music(self):
        manager, sound = self.make_manager()
        manager.play_music("theme.ogg")
        self.assertEqual(manager.set_volume(0.25), 0.25)
        self.assertEqual(manager.volume, 0.25)
        self.assertTrue(sound.volumes)

    def test_spatial_play_attenuates_by_listener_distance(self):
        manager, sound = self.make_manager()
        manager.set_listener((0.0, 0.0))
        player = manager.play(
            "hit.wav", volume=1.0, source=(300.0, 0.0), spatial=True
        )
        self.assertIsNotNone(player)
        # max_distance по умолчанию 512: (512 - 300) / 512.
        self.assertAlmostEqual(
            sound.plays[0][0]["volume"], (512.0 - 300.0) / 512.0, places=5
        )
        self.assertAlmostEqual(sound.plays[0][0]["pan"], 1.0)

    def test_moving_listener_updates_spatial_volume(self):
        manager, sound = self.make_manager()
        manager.set_listener((0.0, 0.0))
        manager.play(
            "hit.wav", volume=1.0, source=(300.0, 0.0), spatial=True
        )
        sound.volumes.clear()
        manager.set_listener((300.0, 0.0))
        self.assertTrue(sound.volumes)
        self.assertAlmostEqual(sound.volumes[-1][0], 1.0, places=5)

    def test_far_source_is_not_played(self):
        manager, sound = self.make_manager()
        manager.set_listener((0.0, 0.0))
        self.assertIsNone(manager.play(
            "hit.wav",
            source=SoundSource(1000.0, 0.0, max_distance=100.0),
            spatial=True,
        ))
        self.assertEqual(sound.plays, [])

    def test_spatial_can_be_disabled(self):
        manager, sound = self.make_manager()
        manager.set_listener((0.0, 0.0))
        manager.set_spatial(False)
        manager.play(
            "hit.wav", volume=0.5, source=(300.0, 0.0), spatial=True
        )
        self.assertAlmostEqual(sound.plays[0][0]["volume"], 0.5)
        self.assertFalse(manager.spatial_enabled)
        manager.set_spatial(True)
        self.assertTrue(manager.spatial_enabled)

    def test_stop_removes_spatial_voice(self):
        manager, sound = self.make_manager()
        manager.play("hit.wav", source=(100.0, 0.0), spatial=True)
        sound.volumes.clear()
        manager.set_listener((50.0, 0.0))
        self.assertTrue(sound.volumes)
        sound.volumes.clear()
        manager.stop("hit.wav")
        manager.set_listener((10.0, 0.0))
        self.assertEqual(sound.volumes, [])


class DemoSoundAssetTests(unittest.TestCase):
    """Демо-скрипты ссылаются на существующие корректные WAV-файлы."""

    @property
    def root(self):
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_sound_files_are_valid_wav(self):
        for name in ("shot.wav", "hit.wav"):
            path = os.path.join(
                self.root, "access", "resources", "sounds", name
            )
            with wave.open(path, "rb") as handle:
                self.assertEqual(handle.getnchannels(), 1)
                self.assertEqual(handle.getsampwidth(), 2)
                self.assertGreaterEqual(handle.getframerate(), 22050)
                self.assertGreater(handle.getnframes(), 0)

    def test_demo_scripts_use_the_sound_assets(self):
        bullet = os.path.join(
            self.root, "access", "scripts", "net_prediction_bullet.py"
        )
        with open(bullet, encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("access/resources/sounds/shot.wav", source)
        self.assertIn("access/resources/sounds/hit.wav", source)


class RenderEngineEventTests(unittest.TestCase):
    class FakeAudio:
        def __init__(self):
            self.calls = []

        def play(self, path, **kwargs):
            self.calls.append(("play", path, kwargs))

        def play_music(self, path, **kwargs):
            self.calls.append(("music", path, kwargs))

        def stop(self, path=None):
            self.calls.append(("stop", path))

        def stop_music(self):
            self.calls.append(("stop_music",))

        def stop_all(self):
            self.calls.append(("stop_all",))

        def set_volume(self, volume):
            self.calls.append(("volume", volume))

        def set_spatial(self, enabled=True):
            self.calls.append(("spatial", enabled))

        def set_listener(self, position=None, y=None):
            self.calls.append(("listener", position, y))

    class FakeRenderer:
        _apply_engine_event = None
        _apply_net_events = None
        _reload_local_scene = None

        def __init__(self):
            self.audio = RenderEngineEventTests.FakeAudio()
            self.messages = []

        def print(self, message):
            self.messages.append(str(message))

    def setUp(self):
        import pyengine.render as render

        self.render = render
        self.FakeRenderer._apply_engine_event = render.Game._apply_engine_event
        self.FakeRenderer._apply_net_events = render.Game._apply_net_events
        self.FakeRenderer._reload_local_scene = render.Game._reload_local_scene
        self.FakeRenderer._update_audio_listener = (
            render.Game._update_audio_listener
        )

    def test_audio_events_reach_audio_manager(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("audio.play", {
            "path": "hit.wav", "volume": "0.5", "pan": 1, "loop": 1,
        })
        obj._apply_engine_event("audio.music", {"path": "theme.ogg"})
        obj._apply_engine_event("audio.stop", {"path": "hit.wav"})
        obj._apply_engine_event("audio.stop_music", {})
        obj._apply_engine_event("audio.stop_all", {})
        obj._apply_engine_event("audio.volume", {"volume": 0.3})

        self.assertEqual(obj.audio.calls, [
            ("play", "hit.wav", {
                "volume": 0.5, "pan": 1.0, "loop": True, "speed": 1.0,
            }),
            ("music", "theme.ogg", {"volume": 1.0, "loop": True}),
            ("stop", "hit.wav"),
            ("stop_music",),
            ("stop_all",),
            ("volume", 0.3),
        ])

    def test_positional_audio_event_passes_source(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("audio.play", {
            "path": "shot",
            "spatial": True,
            "source": {
                "x": 1.0,
                "y": 2.0,
                "min_distance": 0.0,
                "max_distance": 100.0,
                "rolloff": 1.0,
            },
        })
        kind, path, kwargs = obj.audio.calls[0]
        self.assertEqual(kind, "play")
        self.assertEqual(path, "shot")
        self.assertTrue(kwargs["spatial"])
        self.assertEqual(kwargs["source"]["x"], 1.0)

    def test_spatial_toggle_event_reaches_audio_manager(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("audio.spatial", {"enabled": False})
        self.assertEqual(obj.audio.calls, [("spatial", False)])

    def test_listener_follows_camera(self):
        obj = self.FakeRenderer()
        obj.camera = types.SimpleNamespace(position=(4.0, 5.0))
        obj._update_audio_listener()
        self.assertEqual(
            obj.audio.calls, [("listener", (4.0, 5.0), None)]
        )

    def test_events_without_path_are_ignored(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("audio.play", {})
        obj._apply_engine_event("audio.music", {})
        self.assertEqual(obj.audio.calls, [])

    def test_unknown_event_is_ignored(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("custom.ui", {"x": 1})
        self.assertEqual(obj.audio.calls, [])

    def test_application_event_is_forwarded_to_scripts(self):
        obj = self.FakeRenderer()
        incoming = queue.Queue()
        obj.main_in_stream = incoming

        obj._apply_engine_event("explosion", {"x": 5, "power": 2.0})

        self.assertEqual(obj.audio.calls, [])
        self.assertEqual(incoming.get_nowait(), {
            "command": "dispatch_event",
            "name": "explosion",
            "payload": {"x": 5, "power": 2.0},
        })

    def test_audio_event_is_not_forwarded_to_scripts(self):
        obj = self.FakeRenderer()
        incoming = queue.Queue()
        obj.main_in_stream = incoming

        obj._apply_engine_event("audio.play", {"path": "a.wav"})

        self.assertTrue(incoming.empty())

    def test_net_application_event_is_forwarded_to_scripts(self):
        obj = self.FakeRenderer()
        incoming = queue.Queue()
        obj.main_in_stream = incoming
        obj.net_client = types.SimpleNamespace(
            drain_events=lambda: [("boom", {"x": 1})]
        )

        obj._apply_net_events()

        self.assertEqual(incoming.get_nowait(), {
            "command": "dispatch_event",
            "name": "boom",
            "payload": {"x": 1},
        })

    def test_scene_error_is_printed(self):
        obj = self.FakeRenderer()
        obj._apply_engine_event("engine.scene", {
            "ok": False, "error": "нет доступа",
        })
        self.assertEqual(obj.messages, ["scene: нет доступа"])

    def test_scene_reload_forwards_new_owner_to_stream(self):
        obj = self.FakeRenderer()
        obj._net_owner_render_id = 77
        incoming = queue.Queue()
        obj.main_in_stream = incoming

        obj._reload_local_scene(
            types.SimpleNamespace(action=1, scene="new.json")
        )

        message = incoming.get_nowait()
        self.assertEqual(message["command"], "scene")
        self.assertEqual(message["action"], "load")
        self.assertTrue(message["remote"])
        self.assertEqual(message["owner_render_id"], 77)
        self.assertEqual(message["path"], "new.json")

    def test_net_events_are_drained_and_dispatched(self):
        obj = self.FakeRenderer()
        obj.net_client = types.SimpleNamespace(
            drain_events=lambda: [
                ("audio.play", {"path": "a.wav"}),
                ("engine.scene", {"ok": False, "error": "bad"}),
            ]
        )
        obj._apply_net_events()
        self.assertEqual(obj.audio.calls, [
            ("play", "a.wav", {
                "volume": 1.0, "pan": 0.0, "loop": False, "speed": 1.0,
            }),
        ])
        self.assertEqual(obj.messages, ["scene: bad"])

    def test_broken_event_does_not_stop_the_rest(self):
        obj = self.FakeRenderer()

        def drain():
            return [("audio.play", {"path": "a.wav"})]

        obj.net_client = types.SimpleNamespace(drain_events=drain)
        obj.audio.play = lambda path, **kwargs: (_ for _ in ()).throw(
            RuntimeError("device lost")
        )
        with patch("pyengine.render.traceback.print_exc"):
            obj._apply_net_events()
        self.assertTrue(obj.messages)
        self.assertIn("audio.play", obj.messages[0])


class PredictionDemoScriptTests(unittest.TestCase):
    """Сквозная проверка сцены-демо `spawn_for` без запуска окна."""

    @staticmethod
    def load(name):
        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        path = root / "access" / "scripts" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(
            f"_demo_{name}", path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_demo_scene_uses_predicted_owner_objects(self):
        import json
        from pathlib import Path

        from net.directives import parse_network_directives
        from pyengine.scene import validate_object_data

        root = Path(__file__).resolve().parents[1]
        scene_path = root / "access" / "scenes" / "net_prediction_demo.json"
        objects = json.loads(scene_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(objects), 3)

        # Каждый скрипт сцены должен существовать и совпадать с именем класса:
        # scripter_runner берёт класс по stem файла.
        scripts = set()
        for item in objects:
            validate_object_data(item)
            for path in (item.get("scripting") or {}).get("scripts", []):
                scripts.add(path)
        self.assertTrue(scripts)
        for path in scripts:
            script_path = root / path
            self.assertTrue(script_path.is_file(), path)
            module = self.load(script_path.stem)
            self.assertTrue(hasattr(module, script_path.stem), path)

        players = [
            item for item in objects
            if item["id"]["class"] == "net_prediction_player"
        ]
        self.assertEqual(len(players), 2)
        for item in players:
            role = parse_network_directives(item["scripting"]["network"])
            self.assertEqual(role.prediction, "owner")
            self.assertEqual(role.input, "owner")
            self.assertEqual(role.replication, "all")

        managers = [
            item for item in objects
            if item["id"]["class"] == "net_prediction_manager"
        ]
        self.assertEqual(len(managers), 1)
        manager_role = parse_network_directives(
            managers[0]["scripting"]["network"]
        )
        self.assertTrue(manager_role.server_only)

    def test_bullet_description_is_precomputed_for_owner(self):
        module = self.load("net_prediction_bullet")
        data = module.projectile_data(3, 7, 10.0, 20.0, 90.0)

        network = data["scripting"]["network"]
        self.assertEqual(network["prediction"], "owner")
        self.assertEqual(network["replication"], "all")
        self.assertEqual(network["input"], "owner")
        # Ствол вынесен вперёд по направлению выстрела.
        x, y = data["visual"]["position"]
        self.assertAlmostEqual(x, 10.0, delta=0.01)
        self.assertAlmostEqual(y, 20.0 + module.MUZZLE_OFFSET, delta=0.01)
        self.assertEqual(data["id"]["name"], "shot_3_7")

    def test_projectile_moves_and_expires(self):
        from pyengine import FIXED_DT, Vector2

        module = self.load("net_prediction_projectile")
        cls = module.net_prediction_projectile

        class GameObject:
            def __init__(self):
                self.Visual = types.SimpleNamespace(
                    position=Vector2(0.0, 0.0), rotation=0.0
                )
                self.removed = False

            def remove(self):
                self.removed = True

        class Net:
            is_server = True
            is_solo = False

        class Audio:
            def __init__(self):
                self.calls = []

            def play(self, path, **kwargs):
                self.calls.append((path, kwargs))

        class Probe(cls):
            def __init__(self):
                self.GameObject = GameObject()
                self._pressed = frozenset()
                self.Net = Net()
                self.Audio = Audio()

            def get_pressed_keys(self):
                return self._pressed

        probe = Probe()
        cls.start(probe)
        cls.fixed_update(probe)

        self.assertAlmostEqual(
            probe.GameObject.Visual.position.x, cls.SPEED * FIXED_DT, delta=1e-6
        )
        self.assertEqual(probe.GameObject.Visual.position.y, 0.0)

        steps = int(cls.LIFETIME / FIXED_DT) + 1
        for _ in range(steps):
            cls.fixed_update(probe)
        self.assertTrue(probe.GameObject.removed)
        # Звук окончания жизни — один раз и только на сервере/solo.
        self.assertEqual(len(probe.Audio.calls), 1)
        self.assertTrue(probe.Audio.calls[0][0].endswith("hit.wav"))

    def test_manager_spawns_predicted_bullet_with_cooldown(self):
        module = self.load("net_prediction_manager")
        cls = module.net_prediction_manager

        class Net:
            is_server = True

            def __init__(self):
                self.calls = []

            def spawn_for(self, client_id, data):
                self.calls.append((client_id, data))

        class Audio:
            def __init__(self):
                self.calls = []

            def play(self, path, **kwargs):
                self.calls.append((path, kwargs))

        class Probe(cls):
            def __init__(self):
                self.Net = Net()
                self.Audio = Audio()
                self._serial = 0
                self._last_shot = {}

        probe = Probe()
        event = types.SimpleNamespace(
            name="shoot",
            client_id=3,
            payload={"x": 5.0, "y": 6.0, "rotation": 0.0},
            time=10.0,
        )
        cls.on_client_command(probe, event)

        self.assertEqual(len(probe.Net.calls), 1)
        self.assertEqual(len(probe.Audio.calls), 1)
        self.assertTrue(probe.Audio.calls[0][0].endswith("shot.wav"))
        client_id, data = probe.Net.calls[0]
        self.assertEqual(client_id, 3)
        self.assertEqual(
            data["scripting"]["network"]["prediction"], "owner"
        )

        # Повтор в пределах кулдауна отбрасывается.
        cls.on_client_command(probe, event)
        self.assertEqual(len(probe.Net.calls), 1)
        self.assertEqual(len(probe.Audio.calls), 1)

        event.time = 10.5
        cls.on_client_command(probe, event)
        self.assertEqual(len(probe.Net.calls), 2)
        self.assertEqual(len(probe.Audio.calls), 2)

    def test_solo_shot_plays_sound(self):
        from pyengine import Vector2

        module = self.load("net_prediction_player")
        cls = module.net_prediction_player
        created = []
        sounds = []
        original = module.create_object
        module.create_object = created.append
        self.addCleanup(setattr, module, "create_object", original)

        class Net:
            is_solo = True
            is_client = False
            player_id = 7

        class Audio:
            def play(self, path, **kwargs):
                sounds.append((path, kwargs))

        probe = cls.__new__(cls)
        probe.Net = Net()
        probe.Audio = Audio()
        probe.Mouse = types.SimpleNamespace(
            position=Vector2(10.0, 0.0)
        )
        probe._serial = 5
        probe._spawn_local(Vector2(0.0, 0.0))

        self.assertEqual(len(created), 1)
        self.assertEqual(len(sounds), 1)
        self.assertTrue(sounds[0][0].endswith("shot.wav"))


if __name__ == "__main__":
    unittest.main()
