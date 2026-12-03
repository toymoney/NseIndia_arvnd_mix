"""Export sampled price outcomes and all observed ratings; no inferred target hits."""
import csv,json,sys
from pathlib import Path
folder=Path(sys.argv[1] if len(sys.argv)>1 else 'research')
records=[]
for file in sorted(folder.rglob('observations.jsonl')):
    for line in file.read_text().splitlines():
        x=json.loads(line); ep=x['equitypandit']
        row={'observed_at':x['observed_at'],'symbol':x['symbol'],'category':x['category'],
             'in_gainers':x['in_all_securities_gainers'],'ltp':x['nse'].get('ltp'),
             'change_pct':x['nse'].get('perChange'),'ep_status':ep.get('status'),
             'ep_observed_at':ep.get('observed_at'),'ep_updated_at':ep.get('source_updated_at'),
             'ep_calculated_at':ep.get('source_calculated_at'),'ep_cached':ep.get('cached'),
             'filing_count':len(x['announcements'])}
        for name,value in ep.get('values',{}).items(): row[name]=value['score']
        records.append(row)
if not records: raise SystemExit('No recordings found')
keys=list(dict.fromkeys(k for row in records for k in row))
out=folder/'beta_review.csv'
with out.open('w',newline='') as f:
    writer=csv.DictWriter(f,fieldnames=keys);writer.writeheader();writer.writerows(records)
print(out)
