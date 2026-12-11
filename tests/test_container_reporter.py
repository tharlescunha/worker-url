import logging
import unittest

from app.runtime.container_reporter import ContainerRegistry, ContainerReporter, build_report


class FakeApi:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def report_containers(self, items, replace=False):
        if self.fail:
            raise RuntimeError("rede")
        self.calls.append((items, replace))


class ContainerReporterTests(unittest.TestCase):
    def setUp(self):
        self.reg = ContainerRegistry()
        self.log = logging.getLogger("t")

    def test_live_container_is_reported_with_samples(self):
        self.reg.add("c1", 7, "img:1", sampler=lambda: (42.123, 180.55))
        (item,) = build_report(self.reg)
        self.assertEqual((item["name"], item["task_id"], item["state"]), ("c1", 7, "running"))
        self.assertEqual((item["cpu_percent"], item["memory_mb"]), (42.1, 180.6))

    def test_removed_is_reported_once(self):
        self.reg.add("c1", 7, None)
        self.reg.remove("c1")
        first = build_report(self.reg)
        self.assertEqual([i["state"] for i in first], ["removed"])
        self.assertEqual(build_report(self.reg), [])

    def test_failed_sampler_does_not_break_report(self):
        def boom():
            raise RuntimeError("x")
        self.reg.add("c1", None, None, sampler=boom)
        (item,) = build_report(self.reg)
        self.assertNotIn("cpu_percent", item)
        self.assertNotIn("task_id", item)

    def test_nothing_to_say_sends_nothing_but_startup_sends_replace(self):
        api = FakeApi()
        rep = ContainerReporter(api, self.log, self.reg)
        rep.report_once()
        self.assertEqual(api.calls, [])
        rep.report_once(replace=True)
        self.assertEqual(api.calls, [([], True)])

    def test_failed_send_keeps_removed_for_next_cycle(self):
        self.reg.add("c1", 7, "img")
        self.reg.remove("c1")
        api = FakeApi(fail=True)
        rep = ContainerReporter(api, self.log, self.reg)
        self.assertFalse(rep.report_once())
        api.fail = False
        self.assertTrue(rep.report_once())
        self.assertEqual(api.calls[0][0][0]["state"], "removed")

    def test_payload_has_no_secret_fields(self):
        self.reg.add("c1", 7, "img")
        (item,) = build_report(self.reg)
        self.assertFalse(set(item) & {"env", "command", "token", "password"})


if __name__ == "__main__":
    unittest.main()
