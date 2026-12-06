"""Логика шлюза без Telegram и без реального сервера.

Подменяется только транспорт (api/send), сама логика шлюза выполняется
настоящая. Запуск: python3 deployment/telegram-gateway/test_openhands_tg_gateway.py
"""
import importlib.util
import os
import shutil
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "oh_gateway", os.path.join(HERE, "openhands-tg-gateway.py"))
gw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gw)

CHAT = 587849523


class FakeCanvas:
    def __init__(self):
        self.calls = []
        self.created_body = None
        self.created = 0
        self.conv_status = {}
        self.counts = {}
        self.last_user = {}
        self.finals = {}
        self.search_items = []
        self.post_events = []
        self.post_events_status = 200
        self.count_unavailable = False

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        parts = path.split("/")

        if method == "POST" and path == "/api/conversations":
            self.created_body = body
            workspace = body.get("workspace")
            if not isinstance(workspace, dict):
                return 500, {"detail": "'str' object has no attribute 'pop'"}
            self.created += 1
            cid = "conv%d" % self.created
            self.conv_status[cid] = "idle"
            self.counts[cid] = 0
            return 201, {"id": cid, "workspace": workspace}
        if method == "PATCH":
            return 200, {"success": True}
        if method == "GET" and path.startswith("/api/conversations/search"):
            return 200, {"items": self.search_items, "next_page_id": None}
        if path.endswith("/events/count"):
            if self.count_unavailable:
                return 0, None
            return 200, self.counts.get(parts[3], 0)
        if "/events/search" in path:
            cid = parts[3]
            text = self.last_user.get(cid)
            items = [] if text is None else [{
                "source": "user", "kind": "MessageEvent",
                "llm_message": {"role": "user",
                                "content": [{"type": "text", "text": text}]}}]
            return 200, {"items": items}
        if method == "POST" and path.endswith("/events"):
            cid = parts[3]
            if self.post_events_status != 200:
                return self.post_events_status, None
            self.post_events.append((cid, body))
            self.counts[cid] = self.counts.get(cid, 0) + 1
            return 200, {"success": True}
        if path.endswith("/agent_final_response"):
            return 200, {"response": self.finals.get(parts[3], "")}
        if method == "GET" and path.startswith("/api/conversations/"):
            cid = parts[3]
            status = self.conv_status.get(cid)
            if status is None:
                return 404, {"detail": "Conversation not found"}
            return 200, {"id": cid, "execution_status": status}
        raise AssertionError("unexpected call: " + method + " " + path)


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.canvas = FakeCanvas()
        self.sent = []
        gw.STATE_PATH = os.path.join(self.tmp, "state.json")
        gw.STATE = {"last_update_id": 0, "conv_id": None, "inflight": None}
        gw.api = self.canvas
        gw.send = lambda chat_id, text: self.sent.append(text) or True

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def msg(self, text="привет", uid=CHAT, chat_type="private"):
        return {"chat": {"id": CHAT, "type": chat_type},
                "from": {"id": uid}, "text": text}

    def inflight(self, **kw):
        gw.STATE["conv_id"] = "conv1"
        base = {"update_id": 10, "chat_id": CHAT, "conv_id": "conv1",
                "text": "задача", "phase": "sent", "events_before": 3,
                "started_at": time.time(), "notified": False,
                "detached": False, "attempts": 0}
        base.update(kw)
        gw.STATE["inflight"] = base
        self.canvas.conv_status["conv1"] = "idle"
        return base

    # --- создание диалога --------------------------------------------------

    def test_create_uses_object_workspace_and_profile(self):
        cid = gw.find_conversation(CHAT)
        self.assertEqual(cid, "conv1")
        body = self.canvas.created_body
        self.assertEqual(body["workspace"],
                         {"kind": "LocalWorkspace", "working_dir": "/projects"})
        self.assertEqual(body["agent_profile_id"],
                         "f8d9c25a-7235-4809-b0ff-692416343ca1")
        self.assertEqual(body["tags"], {"source": "telegram", "chat": str(CHAT)})
        self.assertIs(body["autotitle"], False)

    def test_string_workspace_is_what_used_to_fail(self):
        status, _ = self.canvas("POST", "/api/conversations",
                                {"workspace": "/projects"})
        self.assertEqual(status, 500)

    def test_reuses_conversation_found_by_tags(self):
        self.canvas.search_items = [
            {"id": "other", "tags": {"source": "telegram", "chat": "999"}},
            {"id": "conv9", "tags": {"source": "telegram", "chat": str(CHAT)}},
        ]
        self.canvas.conv_status["conv9"] = "finished"
        self.assertEqual(gw.find_conversation(CHAT), "conv9")
        self.assertEqual(self.canvas.created, 0)

    def test_stored_conversation_gone_creates_new(self):
        gw.STATE["conv_id"] = "conv1"
        self.canvas.created = 4
        self.assertEqual(gw.find_conversation(CHAT), "conv5")
        self.assertEqual(self.canvas.created, 5)
        self.assertNotEqual(gw.STATE["conv_id"], "conv1")

    # --- защита от повторного выполнения -----------------------------------

    def test_ambiguous_send_detected_as_sent(self):
        self.inflight(phase="sending", events_before=3)
        self.canvas.counts["conv1"] = 6
        self.canvas.last_user["conv1"] = "задача"
        gw.resolve_inflight()
        self.assertEqual(self.canvas.post_events, [])
        self.assertEqual(gw.STATE["inflight"]["phase"], "sent")

    def test_ambiguous_send_repeated_when_event_absent(self):
        self.inflight(phase="sending", events_before=3)
        self.canvas.counts["conv1"] = 3
        self.canvas.last_user["conv1"] = "прошлая задача"
        gw.resolve_inflight()
        self.assertEqual(len(self.canvas.post_events), 1)
        self.assertTrue(self.canvas.post_events[0][1]["run"])
        self.assertEqual(self.canvas.post_events[0][1]["content"],
                         [{"type": "text", "text": "задача"}])

    def test_ambiguous_send_waits_when_count_unknown(self):
        self.inflight(phase="sending", events_before=3)
        self.canvas.count_unavailable = True
        gw.resolve_inflight()
        self.assertEqual(self.canvas.post_events, [])
        self.assertEqual(gw.STATE["inflight"]["phase"], "sending")

    def test_sent_task_is_never_reposted(self):
        self.inflight(phase="sent")
        self.canvas.conv_status["conv1"] = "running"
        for _ in range(3):
            gw.resolve_inflight()
        self.assertEqual(self.canvas.post_events, [])

    def test_timeout_waits_and_notifies_once(self):
        self.inflight(phase="sent", started_at=time.time() - 700)
        self.canvas.conv_status["conv1"] = "running"
        gw.resolve_inflight()
        gw.resolve_inflight()
        self.assertEqual(self.canvas.post_events, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ещё выполняется", self.sent[0])
        self.assertIsNotNone(gw.STATE["inflight"])
        self.assertTrue(gw.STATE["inflight"]["detached"])

    def test_late_result_is_delivered_after_timeout(self):
        self.inflight(phase="sent", started_at=time.time() - 700, detached=True,
                      notified=True)
        self.canvas.conv_status["conv1"] = "finished"
        self.canvas.finals["conv1"] = "готово"
        gw.resolve_inflight()
        self.assertEqual(self.sent, ["готово"])
        self.assertIsNone(gw.STATE["inflight"])

    # --- результат ---------------------------------------------------------

    def test_finished_result_delivered_and_cleared(self):
        self.inflight(phase="sent")
        self.canvas.conv_status["conv1"] = "finished"
        self.canvas.finals["conv1"] = "DONE"
        gw.resolve_inflight()
        self.assertEqual(self.sent, ["DONE"])
        self.assertIsNone(gw.STATE["inflight"])

    def test_terminal_without_text_sends_fallback(self):
        self.inflight(phase="sent")
        self.canvas.conv_status["conv1"] = "error"
        gw.resolve_inflight()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("error", self.sent[0])

    def test_deleted_conversation_clears_inflight(self):
        self.inflight(phase="sent")
        self.canvas.conv_status.pop("conv1")
        gw.resolve_inflight()
        self.assertIsNone(gw.STATE["inflight"])
        self.assertIn("удалён", self.sent[0])

    def test_waiting_for_confirmation_does_not_confirm(self):
        self.inflight(phase="sent")
        self.canvas.conv_status["conv1"] = "waiting_for_confirmation"
        gw.resolve_inflight()
        gw.resolve_inflight()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("подтверждения", self.sent[0])
        self.assertEqual(self.canvas.post_events, [])
        self.assertIsNotNone(gw.STATE["inflight"])

    # --- входящие сообщения ------------------------------------------------

    def test_duplicate_update_ignored(self):
        gw.STATE["last_update_id"] = 10
        gw.handle_update(10, self.msg())
        self.assertEqual(self.canvas.created, 0)
        self.assertIsNone(gw.STATE["inflight"])
        self.assertEqual(self.sent, [])

    def test_foreign_user_denied(self):
        gw.handle_update(11, self.msg(uid=1))
        self.assertEqual(self.sent, ["Доступ запрещён."])
        self.assertIsNone(gw.STATE["inflight"])

    def test_new_message_rejected_while_task_running(self):
        self.inflight(phase="sent")
        gw.handle_update(11, self.msg("вторая задача"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ещё выполняется", self.sent[0])
        self.assertEqual(gw.STATE["inflight"]["text"], "задача")

    def test_request_persisted_before_network_call(self):
        gw.handle_update(11, self.msg("новая задача"))
        saved = gw.STATE["inflight"]
        self.assertEqual(saved["phase"], "sent")
        self.assertEqual(saved["update_id"], 11)
        self.assertEqual(len(self.canvas.post_events), 1)

    def test_state_survives_reload(self):
        self.inflight(phase="sent", text="задача")
        gw.state_save()
        gw.STATE = {"last_update_id": 0, "conv_id": None, "inflight": None}
        gw.state_load()
        self.assertEqual(gw.STATE["inflight"]["text"], "задача")
        self.assertEqual(gw.STATE["conv_id"], "conv1")

    # --- отсутствие старого поведения --------------------------------------

    def test_source_does_not_scan_conversation_dirs(self):
        with open(os.path.join(HERE, "openhands-tg-gateway.py")) as f:
            source = f.read()
        for forbidden in ("listdir", "conv_dir", "ask_agent", "cids[-1]"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
