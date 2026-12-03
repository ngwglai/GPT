"""Reproducible experiment matrix and training-only parameter selection.

python -m mahjong.game.experiments --suite --workers 3 --output work/research
python -m mahjong.game.experiments --tune --workers 3 --output work/tuning
Validation uses disjoint seeds and is never used to select parameters.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import time

from .arena import run_match, summarize

VARIANTS = {
    'v1': {'structural_dp': False}, 'no_defense': {'defense': 0}, 'no_efficiency': {'efficiency': 0},
    'no_gold': {'gold_gate': 0}, 'no_match': {'match_strategy': 0},
    'search128': {'search_nodes': 128}, 'search512': {'search_nodes': 512},
    'cautious': {'defense': 2}, 'attack': {'defense': 0.5},
}


def experiment(pool, output, label, strategies, seeds, start, base=1, rotations=0, configs=None):
    options = {'strategies': strategies.split(','), 'configs': configs or VARIANTS,
               'base': base, 'rotations': rotations, 'hands': 1, 'max_hands': 1000,
               'strict': False, 'trace': False}
    jobs = [(start+i, r, options) for i in range(seeds) for r in range(4)]
    began = time.perf_counter(); matches = []
    with (output/f'{label}.jsonl').open('w', encoding='utf-8') as stream:
        try:
            for match in pool.map(run_match, jobs):
                stream.write(json.dumps(match, separators=(',', ':'))+'\n'); stream.flush()
                matches.append(match)
                if len(matches) % 100 == 0:
                    print(label, len(matches), '/', len(jobs), flush=True)
        except Exception as exc:
            (output/f'{label}.error.json').write_text(json.dumps({'error':str(exc),'completed':len(matches)}))
            raise
    report = {'options':options, 'seed_start':start, 'independent_seeds':seeds,
              'rounds':sum(len(m['records']) for m in matches), 'matches':len(matches),
              'elapsed_seconds':time.perf_counter()-began, 'summary':summarize(matches),
              'cpu_seconds':sum(m['cpu_seconds'] for m in matches)}
    (output/f'{label}.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(label, report['rounds'], {k:round(v['net_per_round'],3) for k,v in report['summary'].items()}, flush=True)
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers',type=int,default=3)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--suite',action='store_true')
    parser.add_argument('--tune',action='store_true')
    parser.add_argument('--scale',type=float,default=1)
    args=parser.parse_args()
    if not (args.suite or args.tune) or args.scale<=0 or args.workers<1:
        parser.error('choose --suite or --tune and positive resources')
    args.output.mkdir(parents=True,exist_ok=True)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        if args.tune:
            train = experiment(pool,args.output,'train','advanced,cautious,attack,no_defense',max(1,int(100*args.scale)),10000)
            best=max(train['summary'],key=lambda n:train['summary'][n]['net_per_round'])
            chosen=VARIANTS.get(best,{})
            (args.output/'selected.json').write_text(json.dumps({'selected':chosen,'train_winner':best,'train_seed_start':10000,'validation_seed_start':90000},indent=2)+'\n')
            experiment(pool,args.output,'validation','selected,normal,normal,normal',max(1,int(100*args.scale)),90000,configs={'selected':chosen})
        if args.suite:
            matrix=[
                ('normal','advanced,normal,normal,normal',1000,100000,1,0),
                ('legacy','advanced,legacy_advanced,legacy_advanced,legacy_advanced',500,200000,1,0),
                ('ablation','advanced,no_defense,no_efficiency,no_gold',125,300000,1,0),
                ('budgets','advanced,v1,search128,search512',125,400000,1,0),
                ('base5','advanced,normal,normal,normal',500,500000,5,0),
                ('match1','advanced,no_match,normal,legacy_advanced',12,600000,1,1),
                ('match2','advanced,no_match,normal,legacy_advanced',12,700000,5,2),
            ]
            reports=[]
            for label,strategies,seeds,start,base,rotations in matrix:
                reports.append(experiment(pool,args.output,label,strategies,max(1,int(seeds*args.scale)),start,base,rotations))
            (args.output/'index.json').write_text(json.dumps({'rounds':sum(r['rounds'] for r in reports),'reports':[r['summary'] for r in reports]},indent=2)+'\n')


if __name__=='__main__':
    from multiprocessing import freeze_support
    freeze_support()
    main()
