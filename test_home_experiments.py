import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from types import SimpleNamespace

import backyard_now as nc
import reef_satellite as sat


class ExperimentTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.loc = SimpleNamespace(tz=ZoneInfo('America/New_York'), id='home')
        self.loc.key = lambda t: t.astimezone(self.loc.tz).strftime('%Y-%m-%dT%H:00')
        self.t = datetime(2026, 12, 26, 18, 41, tzinfo=timezone.utc)
        self.keys = [self.loc.key(self.t + timedelta(hours=h)) for h in range(24)]
        self.obs = {k: dict(zip(nc.VARS, (72, 64, 1))) for k in self.keys}
        self.data = dict(times=self.keys, generated=self.t.isoformat(), verification=dict(scores={}),
                         sources=dict(ml=dict(kind='ml',series={v:[x]*24 for v,x in zip(nc.VARS,(68,62,5))})))

    def run_now(self):
        return nc.experiment(self.data, self.obs, self.loc, self.root.name,
                             lambda p, o: Path(p).write_text(json.dumps(o)))

    def test_taper(self):
        frames = self.run_now()['frames']
        self.assertEqual(frames[0]['pred'], [72,64,1])
        self.assertEqual(frames[3]['pred'], [70,63,4])
        self.assertEqual(frames[6]['pred'], frames[6]['base'])

    def test_flags_and_missing(self):
        self.obs[self.keys[0]]['sun_heated'] = True
        self.assertIsNone(self.run_now()['frames'][1]['pred'][0])
        del self.obs[self.keys[0]]
        self.assertIsNone(self.run_now())

    def test_first_issue_frozen_and_scored_only_later(self):
        self.assertEqual(self.run_now()['scores']['1'][0]['n'],0)
        self.obs[self.keys[0]][nc.VARS[0]]=50
        self.run_now()
        self.data['generated'] = (self.t+timedelta(hours=2)).isoformat()
        score=self.run_now()['scores']
        self.assertEqual(score['1'][0],dict(n=1,mae=[4,0.67]))
        self.assertEqual(score['3'][0]['n'],0)

    def test_satellite(self):
        for kind, units, value, result in [('sst','degree_C',20,68),('chl','mg m^-3',1,1)]:
            name, field, axes, days=sat.PRODUCTS[kind]
            csv='time,latitude,longitude,'+field+'\nUTC,degrees_north,degrees_east,'+units+'\n'
            csv+='2026-12-25T12:00:00Z,34.2,-77.7,'+str(value)+'\n2026-12-25T12:00:00Z,34.1,-77.6,NaN\n'
            mock=SimpleNamespace(get=lambda *a,**k: SimpleNamespace(text=csv,raise_for_status=lambda:None))
            grid=sat.subset(kind,mock,self.t)
            self.assertEqual(grid['frames'][0]['values'],[result,None,None,None])
            with self.assertRaises(ValueError):
                sat.subset(kind,mock,self.t+timedelta(days=10))

if __name__ == "__main__":
    unittest.main()
