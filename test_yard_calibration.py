"""Offline regression tests for the guarded Tempest fallback."""
import unittest
from datetime import datetime, timedelta
from yard_calibration import assess, fallback, fit, VARIABLES


class CalibrationTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 26, 15)
        self.times = [(self.now + timedelta(hours=i)).isoformat(timespec='minutes') for i in range(75)]
        self.keys = [(self.now - timedelta(hours=i)).isoformat(timespec='minutes') for i in range(1, 169)]
        self.obs = {k: dict(zip(VARIABLES, (68, 55, 3))) for k in self.keys}
        self.ml = {v: [x]*75 for v, x in zip(VARIABLES, (71, 60, 10))}
        self.archive = {v: {"1": dict.fromkeys(self.keys, vals[0])} for v, vals in self.ml.items()}

    def run_case(self, yard=None):
        return fallback(self.times, self.times[0], self.ml, self.archive, self.obs, yard)

    def test_strict_issue_cutoff(self):
        hours = [(self.now - timedelta(hours=i), 70, 68) for i in range(48)]
        self.assertIsNone(fit(hours, self.now, False))
        self.assertIsNotNone(fit(hours, self.now + timedelta(hours=1), False))

    def test_lead_limits_and_wind(self):
        yard, scores = self.run_case()
        self.assertEqual(scores[VARIABLES[0]]['1']['n'], 96)
        self.assertAlmostEqual(yard['series'][VARIABLES[2]][24], 3)
        self.assertIsNone(yard['series'][VARIABLES[0]][36])
        self.assertIsNone(yard['series'][VARIABLES[2]][72])
        self.assertEqual(self.ml[VARIABLES[2]][24], 10)

    def test_stale_cache_sparse_data_and_duplicates(self):
        for k in self.keys[:8]:
            del self.obs[k]
        duplicate = {"series": {v: xs[:] for v, xs in self.ml.items()}}
        self.assertIsNone(self.run_case(duplicate)[0])
        self.obs = {k: self.obs[k] for k in self.keys[-25:]}
        self.assertIsNone(self.run_case()[0])

    def test_keep_real_airport_adjustment(self):
        airport = {"series": {v: xs[:] for v, xs in self.ml.items()}}
        airport['series'][VARIABLES[0]][24] = 69.5
        yard, _ = self.run_case(airport)
        self.assertEqual(yard['series'][VARIABLES[0]][24], 69.5)

    def test_no_skill_no_correction(self):
        v = VARIABLES[0]
        perfect = dict.fromkeys(self.keys, 68)
        r = assess(perfect, self.obs, v, 1, self.now)
        self.assertFalse(r['active'])
        self.assertGreater(r['n'], 48)


if __name__ == "__main__":
    unittest.main()
