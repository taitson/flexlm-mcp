"""
Parser and analysis tests against a synthetic lmstat capture.

The fixture reproduces the shapes that matter — a saturated bundle with 100-day linger, a user
holding two seats through a hostname spelling, an idle sibling bundle, a feature with zero
checkouts, a permanent feature, short linger — with invented users and hosts.
"""

from __future__ import annotations

import json
import pathlib
import unittest

from flexlm_mcp import analysis
from flexlm_mcp.parser import normalize_host, parse_lmstat

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "lmstat_sample.txt"


class ParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.report = parse_lmstat(FIXTURE.read_text(encoding="utf-8"))

    def test_server_block(self) -> None:
        r = self.report
        self.assertEqual(r.server_host, "licsrv01")
        self.assertEqual(r.server_port, 27000)
        self.assertEqual(r.server_status, "UP")
        self.assertEqual(r.lmgrd_version, "11.19.0")
        self.assertEqual([d.name for d in r.daemons], ["acmelmd"])
        self.assertEqual(r.generated_at, "Mon 8/17/2026 11:29")

    def test_features_and_counts(self) -> None:
        names = [f.name for f in self.report.features]
        self.assertEqual(
            names,
            ["CAD5000", "CAD5000_checker", "CAD3000", "CAD3000_checker", "visualizer_pro", "file_translator", "gateway_id"],
        )
        cad = self.report.feature("cad5000")  # case-insensitive lookup
        assert cad is not None
        self.assertEqual((cad.issued, cad.in_use, cad.free), (10, 10, 0))
        self.assertEqual(cad.utilization, 1.0)
        self.assertEqual(cad.expiry, "31-dec-2026")
        self.assertEqual(cad.license_type, "floating license")
        self.assertEqual(len(cad.checkouts), 10)

        gw = self.report.feature("gateway_id")
        assert gw is not None
        self.assertEqual(gw.expiry, "permanent(no expiration date)")

        empty = self.report.feature("file_translator")
        assert empty is not None
        self.assertEqual((empty.issued, empty.in_use, len(empty.checkouts)), (28, 0, 0))

    def test_checkout_fields_and_linger_math(self) -> None:
        cad = self.report.feature("CAD5000")
        assert cad is not None
        alice = cad.checkouts[0]
        self.assertEqual((alice.user, alice.host, alice.display), ("alice", "WS-0101", "WS-0101.0"))
        self.assertEqual(alice.version, "v2026.12")
        self.assertEqual(alice.server, "licsrv01/27000")
        self.assertEqual(alice.handle, 8801)
        self.assertEqual(alice.start, "Wed 8/5 15:52")
        self.assertEqual(alice.linger_total_s, 8751540)
        self.assertEqual(alice.linger_remaining_s, 7727858)
        # total − remaining = time since checkout: 1,023,682 s ≈ 11.85 days, matching 8/5 → 8/17
        self.assertEqual(alice.held_for_s, 1023682)
        self.assertAlmostEqual(alice.linger_total_days or 0, 101.3, places=1)

    def test_nothing_important_left_unparsed(self) -> None:
        self.assertEqual(self.report.unparsed, [])

    def test_normalize_host(self) -> None:
        self.assertEqual(normalize_host("WS-0106"), normalize_host("WS-106"))
        self.assertEqual(normalize_host("ws-0106.corp.local"), "WS-106")
        self.assertNotEqual(normalize_host("WS-0106"), normalize_host("WS-0107"))
        self.assertEqual(normalize_host("AC-N01"), "AC-N01")  # non-numeric segments untouched


class AnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.report = parse_lmstat(FIXTURE.read_text(encoding="utf-8"))
        self.findings = analysis.all_findings(self.report)

    def kinds_for(self, feature: str) -> set[str]:
        return {f.kind for f in self.findings if f.feature == feature}

    def test_bundles(self) -> None:
        self.assertEqual(analysis.bundle_of("CAD5000_checker"), "CAD5000")
        self.assertEqual(analysis.bundle_of("CAD5000"), "CAD5000")
        self.assertIsNone(analysis.bundle_of("visualizer_pro"))
        self.assertEqual(set(analysis.bundles(self.report)), {"CAD5000", "CAD3000"})

    def test_saturation(self) -> None:
        self.assertIn("saturated", self.kinds_for("CAD5000"))
        self.assertIn("saturated", self.kinds_for("CAD5000_checker"))  # 9/10 = 90%
        self.assertNotIn("saturated", self.kinds_for("CAD3000"))
        self.assertNotIn("saturated", self.kinds_for("visualizer_pro"))

    def test_long_linger_is_a_configuration_finding(self) -> None:
        cad = next(f for f in self.findings if f.kind == "long_linger" and f.feature == "CAD5000")
        self.assertEqual(cad.severity, "high")  # saturated + long linger
        self.assertGreaterEqual(cad.data["linger_total_days_max"], 100)
        self.assertEqual(cad.data["seats_affected"], 10)
        self.assertIn("LINGER", cad.action)
        # Short linger (900 s) must not be reported.
        self.assertNotIn("long_linger", self.kinds_for("CAD3000"))
        # visualizer_pro mixes 100-day and 15-minute linger: only the long ones count.
        vis = next(f for f in self.findings if f.kind == "long_linger" and f.feature == "visualizer_pro")
        self.assertEqual(vis.data["seats_affected"], 2)
        self.assertEqual(vis.severity, "medium")

    def test_duplicate_seat_through_hostname_spelling(self) -> None:
        dup = [f for f in self.findings if f.kind == "duplicate_seat"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0].feature, "CAD5000")
        self.assertEqual(dup[0].data["user"], "frank")
        self.assertTrue(dup[0].data["same_machine_suspected"])
        self.assertEqual(dup[0].data["hosts"], ["WS-0106", "WS-106"])
        self.assertEqual(dup[0].severity, "high")

    def test_idle_bundle_next_to_saturated_one(self) -> None:
        idle = [f for f in self.findings if f.kind == "idle_bundle"]
        self.assertEqual([f.feature for f in idle], ["CAD3000"])
        self.assertEqual(idle[0].data["saturated_bundles"], ["CAD5000"])
        self.assertEqual(idle[0].data["free"], 16)

    def test_summary(self) -> None:
        s = analysis.summarize(self.report)
        self.assertEqual(s["server"], "27000@licsrv01")
        self.assertEqual(s["status"], "UP")
        self.assertEqual(s["features_total"], 7)
        self.assertEqual(s["bundles"]["CAD5000"], {"root_issued": 10, "root_in_use": 10, "features": 2})
        self.assertIn("CAD5000", s["saturated_features"])
        json.dumps(s)  # must be serializable as-is

    def test_findings_sorted_high_first(self) -> None:
        sev = [f.severity for f in self.findings]
        order = {"high": 0, "medium": 1, "low": 2}
        self.assertEqual(sev, sorted(sev, key=order.__getitem__))


class ErrorOutputTests(unittest.TestCase):
    def test_unreachable_server(self) -> None:
        text = (
            "lmutil - Copyright (c) 1989-2022 Flexera. All Rights Reserved.\n"
            "Flexible License Manager status on Mon 8/17/2026 11:03\n\n"
            "[Detecting lmgrd processes...]\n"
            "Error getting status: Cannot connect to license server system. (-15,10032)\n"
        )
        r = parse_lmstat(text)
        self.assertIn("Cannot connect", r.server_status)
        self.assertEqual(r.features, [])
        health = analysis.server_health(r)
        self.assertEqual(health[0].kind, "server_down")
        self.assertIn("DNS", health[0].detail)

    def test_hostname_not_found_after_connect(self) -> None:
        text = (
            "Flexible License Manager status on Mon 8/17/2026 11:25\n\n"
            "[Detecting lmgrd processes...]\n"
            "License server status: 27000@LICSRV01\n"
            "    License file(s) on LICSRV01: 27000@10.0.0.5:\n\n"
            "lmgrd is not running: License server machine is down or not responding. "
            "(-96,7:11001 \"WinSock: Host not found (HOST_NOT_FOUND)\")\n"
        )
        r = parse_lmstat(text)
        self.assertEqual(r.server_host, "LICSRV01")
        self.assertIn("HOST_NOT_FOUND", r.server_status)


if __name__ == "__main__":
    unittest.main()
