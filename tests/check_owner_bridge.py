"""Bound writer integration tests. Only isolated mailbox fixtures are used."""
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import json
import queue
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import check_attention  # Configure the same Coura source as the offline tests.
from chick_owner import Binding, OwnerBridge, Replies


class RoutingTests(unittest.TestCase):
    def test_interleaved_replies_and_server_requests(self):
        writes = queue.Queue()
        routes = Replies(lambda data, budget: writes.put(data["id"]))
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {key:pool.submit(routes.request, dict(id=key), 3) for key in ("one", "two")}
            first, second = writes.get(timeout=2), writes.get(timeout=2)
            self.assertFalse(routes.receive(dict(method="call", id=first)))
            self.assertFalse(routes.receive(dict(id="not-ours")))
            for key in (second, first):
                self.assertTrue(routes.receive(dict(id=key,result=key)))
                self.assertEqual(jobs[key].result(timeout=2)["result"], key)
                self.assertFalse(routes.receive(dict(id=key,result="duplicate")))

    def test_timeout_and_close_do_not_reassign_replies(self):
        writes = queue.Queue()
        routes = Replies(lambda data, budget: writes.put(data["id"]))
        # Force the timeout after the write, independent of scheduler load.
        with patch.object(Future,"result",side_effect=TimeoutError), self.assertRaises(TimeoutError):
            routes.request(dict(id="lost"), 3)
        self.assertEqual(writes.get(timeout=1), "lost")
        with ThreadPoolExecutor(max_workers=1) as pool:
            current = pool.submit(routes.request, dict(id="current"), 3)
            self.assertEqual(writes.get(timeout=1), "current")
            self.assertFalse(routes.receive(dict(id="lost",result="old")))
            with self.assertRaises(ConnectionError):
                routes.request(dict(id="current"), 1)
            routes.close()
            with self.assertRaises(ConnectionError):
                current.result(timeout=2)
            with self.assertRaises(ConnectionError):
                routes.request(dict(id="after"), 1)
        self.assertTrue(writes.empty())


class BridgeTests(unittest.TestCase):
    def setUp(self):
        # The routing tests also run on hosts without the optional batch mailbox.
        from check_batch_host import intents, rpc, wake

        self.wake = wake
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "wake"
        self.thread, self.sender = str(uuid4()), "codex:" + str(uuid4())
        self.history = intents.OwnerIntentHistory.provision_new(
            self.state, owner_route="native", owner_profile="isolated")
        self.grant = Binding(self.thread,"native","isolated",self.history.generation)
        self.calls = []
        self.ready = True
        self.active = False
        self.bridge = OwnerBridge(
            wake,self.state,self.thread,route="native",profile="isolated",
            history=self.history,current=lambda:self.grant,
            rpc=lambda frame,budget:self.calls.append(frame),rpc_type=rpc.AckHoldOwnerRpc,
            turn_open=lambda t:self.active,due=lambda t,n:self.ready)
        _, self.box = wake.codex_mailbox(self.thread,self.state)
        self.notice = self.box.put(uuid4().hex,self.sender,"one","body",direct_wake=True)

    def kept(self, expected):
        self.assertEqual(self.bridge.deliver(self.notice)["status"], expected)
        self.assertEqual(self.calls, [])
        self.assertIsNotNone(self.box.ready_wake_source(self.notice))

    def test_pause_sleep_and_delivery_decision(self):
        with patch.object(self.wake,"codex_paused",return_value="pause"):
            self.kept("paused")
        with patch.object(self.wake,"mail_wake_allowed",return_value=False):
            self.kept("paused")
        self.ready = False
        self.kept("deferred")
        self.ready = 1
        self.kept("deferred")

    def test_midturn_unknown_and_active(self):
        (self.state / self.wake.MIDTURN_PILOT).write_text(
            json.dumps(dict(threads=[self.thread])),encoding="utf-8")
        self.active = True
        self.kept("at_boundary")
        self.active = None
        self.kept("turn_unknown")

    def test_wrong_profile_generation_and_writer(self):
        for grant in (None, Binding(self.thread,"other","isolated",self.history.generation),
                      Binding(self.thread,"native","another",self.history.generation),
                      Binding(self.thread,"native","isolated",str(uuid4())),
                      Binding(str(uuid4()),"native","isolated",self.history.generation)):
            self.grant = grant
            self.kept("owner_not_authorized")

    def test_turn_reopens_before_submission(self):
        (self.state / self.wake.MIDTURN_PILOT).write_text(
            json.dumps(dict(threads=[self.thread])),encoding="utf-8")
        self.active = True
        with self.assertRaises(PermissionError):
            self.bridge._rpc(dict(method="thread/queue/placeMailWithReceipt",
                                  params={"threadId":self.thread}), 1)
        self.assertEqual(self.calls, [])

    def test_owner_history_must_be_continuous(self):
        self.history.journal.write_bytes(b"")
        self.kept("history_unconfirmed")

    def test_cross_thread_or_generic_mutation_forbidden(self):
        for method, thread in (("prepareAck",str(uuid4())),("delete",self.thread),("add",self.thread)):
            with self.assertRaises(PermissionError):
                self.bridge._rpc(dict(method="thread/queue/"+method, params={"threadId":thread}), 1)
        self.assertEqual(self.calls, [])


if __name__=="__main__":
    unittest.main()
