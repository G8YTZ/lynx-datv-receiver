"""The USB Minitiouner must not disturb the Remote Rx list.

remote_sources_cfg() and its helpers are lifted out of lynx_app.py, as
test_slave_staleness.py does, because importing lynx_app starts the
whole receiver.
"""
import ast
import os
import tempfile
import unittest

APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lynx_app.py")
WANT = {"local_slave_conf", "remote_sources_cfg", "remote_is_local",
        "remote_is_hidden", "LOCAL_MINI_STATUS_PORT", "LOCAL_SLAVE_CONF"}


def load():
    src = open(APP).read()
    code = []
    for n in ast.parse(src).body:
        name = getattr(n, "name", None)
        if name is None and isinstance(n, ast.Assign) \
                and isinstance(n.targets[0], ast.Name):
            name = n.targets[0].id
        if name in WANT:
            code.append(ast.get_source_segment(src, n))
    ns = {}
    exec("\n".join(code), ns)
    return ns


class RemoteRxUnchanged(unittest.TestCase):
    def setUp(self):
        self.ns = load()
        d = tempfile.mkdtemp()
        self.conf = os.path.join(d, "lynx-slave.conf")
        with open(self.conf, "w") as f:
            f.write('LYNX_HOST="127.0.0.1"\nSTATUS_PORT="10897"\n'
                    'KEY="k123"\nLOCAL="yes"\n')
        self.ns["LOCAL_SLAVE_CONF"] = self.conf

    def cfg(self, c):
        self.ns["config"] = c
        return self.ns["remote_sources_cfg"]()

    def test_no_minitiouner_means_exactly_the_old_list(self):
        remote = {"enabled": True, "status_port": 10997, "key": "x"}
        self.assertEqual([], self.cfg({}))
        self.assertEqual([remote], self.cfg({"remote_sources": [remote]}))
        self.assertEqual([remote], self.cfg({"remote_source": remote}))
        two = [remote, dict(remote, status_port=11097)]
        self.assertEqual(two, self.cfg({"remote_sources": two}))

    def test_remote_rx_stays_first_with_the_minitiouner_added(self):
        remote = {"enabled": True, "status_port": 10997, "key": "x"}
        out = self.cfg({"remote_sources": [remote],
                        "local_minitiouner": {"enabled": True}})
        self.assertEqual(remote, out[0])
        self.assertTrue(out[1]["local"])
        self.assertEqual(10897, out[1]["status_port"])
        self.assertEqual("k123", out[1]["key"])

    def test_minitiouner_alone_keeps_slot_0_for_a_remote_rx(self):
        out = self.cfg({"local_minitiouner": {"enabled": True}})
        self.assertTrue(out[0].get("_placeholder"))
        self.assertFalse(out[0]["enabled"])
        self.assertTrue(out[1]["local"])
        self.ns["remote_states"] = [{"enabled": False}, {"enabled": True}]
        self.assertTrue(self.ns["remote_is_hidden"](0))
        self.assertFalse(self.ns["remote_is_hidden"](1))

    def test_ports_never_collide(self):
        out = self.cfg({"remote_sources": [{"enabled": True}],
                        "local_minitiouner": {"enabled": True}})
        ports = [c.get("status_port", 10997) for c in out]
        self.assertEqual(len(ports), len(set(ports)))

    def test_not_installed_still_gives_a_slot(self):
        self.ns["LOCAL_SLAVE_CONF"] = "/nonexistent"
        out = self.cfg({"local_minitiouner": {"enabled": True}})
        self.assertEqual("", out[1]["key"])
        self.assertEqual(10897, out[1]["status_port"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
