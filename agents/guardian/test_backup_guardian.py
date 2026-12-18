"""Run: python3 -m unittest agents/guardian/test_backup_guardian.py  (no network, no WhatsApp)."""
import importlib.util, os, tempfile, time, unittest
from unittest import mock

_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup_guardian.py")
_spec = importlib.util.spec_from_file_location("backup_guardian", _p)
bg = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(bg)


def info(fail=False, b2="daily"):
    return {"host": "x", "timestamp": "20261218_030000", "weekly": False,
            "status": "partial" if fail else "success", "duration": "1min 0s", "total_size": "2.0GB",
            "items": {"a": {"status": "FAIL" if fail else "OK", "size": "1GB", "bytes": 1, "b2": b2},
                      "b": {"status": "OK", "size": "1GB", "bytes": 1, "b2": b2}}}


def fake_run(cfg, inf):
    """run_backup with every side effect stubbed; returns the list of WhatsApp texts sent."""
    sent = []
    d = tempfile.mkdtemp()
    cfg = dict(cfg, backup_dir=d, local_keep=1, b2_daily_keep=3, b2_weekly_keep=3, weekly_weekday=5,
               host_label="t", b2={"bucket": "b"}, exclude_patterns=[], tar_excludes=[])
    produce = lambda folder: (not inf["items"]["a"]["status"] == "FAIL", "/dev/null", 1)
    with mock.patch.object(bg, "backup_jobs", return_value=[("a", "tar", produce), ("b", "tar", produce)]), \
         mock.patch.object(bg, "b2_client", side_effect=RuntimeError("no b2")), \
         mock.patch.object(bg, "wait_quiet_hours"), \
         mock.patch.object(bg, "STATUS_LOCAL", os.path.join(d, "status.json")), \
         mock.patch.object(bg, "send_whatsapp", side_effect=lambda c, m: sent.append(m) or True):
        bg.run_backup(cfg)
    return sent, os.path.join(d, "status.json")


class T(unittest.TestCase):
    def test_success_digest_mode_sends_nothing(self):
        sent, st = fake_run({"whatsapp": {"success_mode": "digest"}}, info())
        self.assertEqual(sent, [])
        self.assertTrue(os.path.exists(st))

    def test_failure_digest_mode_sends_now(self):
        sent, _ = fake_run({"whatsapp": {"success_mode": "digest"}}, info(fail=True))
        self.assertEqual(len(sent), 1)
        self.assertIn("⚠️", sent[0])

    def test_default_mode_unchanged(self):
        sent, _ = fake_run({"whatsapp": {}}, info())
        self.assertEqual(len(sent), 1)

    def test_digest_line(self):
        now = time.time()
        ok = lambda h, e=0: {"host": h, "epoch": now - e, "good": True, "ok": 2, "total": 2, "size": "1GB"}
        self.assertEqual(bg.digest_line([ok("oracle"), ok("coolify")], now),
                         "🛡️ Backup ✅ coolify 2/2 · 1GB; oracle 2/2 · 1GB")
        self.assertIn("⚠️", bg.digest_line([ok("oracle", 40 * 3600)], now))
        self.assertIn("sem backup há 40h", bg.digest_line([ok("oracle", 40 * 3600)], now))
        bad = dict(ok("oracle"), good=False)
        self.assertIn("com falha", bg.digest_line([bad], now))
        self.assertEqual(bg.digest_line([], now), "")


if __name__ == "__main__":
    unittest.main()
