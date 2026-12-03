import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import gainer_beta as g


def fixture():
    d = {'symbol': 'TEST', 'fundamental': {'rating': 6.6, 'breakdown': {'pillars': []}},
         'technical': {'rating': 7.4, 'breakdown': {'pillars': []}}}
    section = 'fundamental'
    for name, score in g.THRESHOLDS.items():
        if name == 'Technical Rating Breakdown': section = 'technical'
        if 'Rating Breakdown' not in name:
            d[section]['breakdown']['pillars'].append({'label': name, 'score': score, 'max': 2})
    return {'data': d}


class Tests(unittest.TestCase):
    def test_no_index_fallback(self):
        with self.assertRaises(ValueError): g.all_security_rows({'NIFTY': {'data': []}})
        rows = [{'symbol': 'SMALL'}, {'symbol': 'LARGE'}]
        self.assertEqual(g.all_security_rows({'allSec': {'data': rows}}), rows)

    def test_ratings_and_missing(self):
        p = fixture()
        self.assertTrue(g.parse_ratings(p, 'TEST')['passed'])
        self.assertFalse(g.parse_ratings(p, 'OTHER')['passed'])
        p['data']['technical']['breakdown']['pillars'][0]['score'] = 1.9
        self.assertFalse(g.parse_ratings(p, 'TEST')['passed'])
        p['data']['technical']['breakdown']['pillars'] = []
        self.assertEqual(g.parse_ratings(p, 'TEST')['status'], 'ratings_missing')

    def test_higher_scores_do_not_match(self):
        p = fixture()
        p['data']['fundamental']['rating'] = 6.7
        self.assertFalse(g.parse_ratings(p, 'TEST')['passed'])
        p = fixture()
        p['data']['technical']['breakdown']['pillars'][1]['score'] = 1.5
        self.assertFalse(g.parse_ratings(p, 'TEST')['passed'])

    def test_display_rounding(self):
        p = fixture()
        p['data']['fundamental']['breakdown']['pillars'][4]['score'] = .567338
        self.assertTrue(g.parse_ratings(p, 'TEST')['passed'])

    def test_same_day_exact_symbol(self):
        data = [{'symbol': 'TEST', 'an_dt': '03-Dec-2026 10:00:00'},
                {'symbol': 'OLD', 'an_dt': '02-Dec-2026 10:00:00'},
                {'symbol': 'BAD', 'an_dt': ''}]
        self.assertEqual(set(g.same_day_filings(data, '2026-12-03')), {'TEST'})

    def test_dedup_upgrade_recording_and_retry(self):
        clock = lambda: dt.datetime(2026,12,3,10,0,tzinfo=dt.timezone(dt.timedelta(hours=5,minutes=30)))
        rows = [{'symbol':'TEST','ltp':100,'perChange':5}]
        get = lambda *args: [{'symbol':'TEST','an_dt':'03-Dec-2026 09:55:00','desc':'Update'}]
        ep = {'status':'unavailable','passed':False,'values':{}}
        with tempfile.TemporaryDirectory() as temp, patch.object(g,'ROOT',Path(temp)), patch.object(g,'ep_snapshot',return_value=ep), patch.object(g,'telegram') as send:
            g.poll(None,rows,get,clock);g.poll(None,rows,get,clock)
            self.assertEqual(send.call_count,1)
            ep['passed']=True;ep['status']='ok'
            send.side_effect=RuntimeError('offline')
            g.poll(None,rows,get,clock)
            send.side_effect=None
            g.poll(None,rows,get,clock);g.poll(None,rows,get,clock)
            self.assertEqual(send.call_count,3)
            obs=Path(temp,'2026-12-03','observations.jsonl').read_text().splitlines()
            self.assertEqual(len(obs),5)
            state=json.loads(Path(temp,'2026-12-03','state.json').read_text())
            self.assertEqual(len(state['sent']),2)

    def test_no_filing_no_alert(self):
        clock=lambda:dt.datetime(2026,12,3,10,0)
        with tempfile.TemporaryDirectory() as temp, patch.object(g,'ROOT',Path(temp)), patch.object(g,'ep_snapshot',return_value={'passed':True}), patch.object(g,'telegram') as send:
            g.poll(None,[{'symbol':'TEST'}],lambda *args:[],clock)
            send.assert_not_called()

if __name__ == '__main__': unittest.main()
