"""Export compact, auditable tournament summaries and per-hand CSV from matrix JSONL."""
import argparse
import csv
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mahjong.game.arena import summarize, interval


def export(source, output):
    output.mkdir(parents=True, exist_ok=True)
    reports = {}
    with (output/'rounds.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['experiment','seed','rotation','hand','east','south','west','north',
                         'score_e','score_s','score_w','score_n','winner','source','method','turn','patterns'])
        for path in sorted(source.glob('*.jsonl')):
            metadata = path.with_suffix('.json')
            if not metadata.exists():
                raise ValueError(f'incomplete experiment: {path.stem}')
            matches = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            report = json.loads(metadata.read_text(encoding='utf-8'))
            report['summary'] = summarize(matches)
            by_seed = {}
            for m in matches:
                group = by_seed.setdefault(m['seed'], {})
                for seat, name in enumerate(m['strategies']):
                    pair = group.setdefault(name, [0, 0])
                    pair[0] += m['totals'][seat]
                    pair[1] += len(m['records'])
            report['paired_seed_rate_differences'] = {}
            for name in report['summary']:
                if name != 'advanced' and 'advanced' in report['summary']:
                    differences = [g['advanced'][0]/g['advanced'][1] - g[name][0]/g[name][1]
                                   for g in by_seed.values() if name in g and 'advanced' in g]
                    report['paired_seed_rate_differences'][name] = interval(differences)
            reports[path.stem] = report
            for m in matches:
                for i,r in enumerate(m['records']):
                    writer.writerow([path.stem,m['seed'],m['rotation'],i,*m['strategies'],*r['scores'],
                                     r['winner'],r['source'],r['method'],r['turn'],'+'.join(r['patterns'])])
    (output/'summary.json').write_text(json.dumps(reports,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    lines=['# 实测统计表','', '区间按独立种子聚类；所有得分含本局杠分。首末位平分均摊。', '',
           '| 实验 | 策略 | 席位局数 | 每局净分（95% CI） | 平均排名 | 首位/末位 | 胡牌率 | 放铳率 | 平均/最大决策 ms |',
           '| --- | --- | ---: | --- | ---: | --- | ---: | ---: | --- |']
    for label,r in reports.items():
        for name,s in r['summary'].items():
            ci=s['seed_cluster_net_per_round']['ci95']
            score=f"{s['net_per_round']:.3f}"+(f' [{ci[0]:.3f}, {ci[1]:.3f}]' if ci else ' [样本不足]')
            lines.append(f"| {label} | {name} | {s['seat_rounds']} | {score} | {s['average_rank']:.3f} | "
                         f"{s['first_rate']:.2%}/{s['last_rate']:.2%} | {s['win_rate']:.2%} | {s['deal_in_rate']:.2%} | "
                         f"{s['decision_mean_ms']:.3f}/{s['decision_max_ms']:.3f} |")
    lines+=['',f"实际完整牌局合计：{sum(r['rounds'] for r in reports.values())}。",'',
            '更多指标（自摸、荣胡、胡牌净收益、点炮净损失、胡牌周期、杠/吃碰/报听频率、十三幺、比赛净分与耗时分位数）见 summary.json。',
            '逐局结果见 rounds.csv；重新运行的耗时受机器负载影响，动作和得分应保持一致。','']
    (output/'TABLES.md').write_text('\n'.join(lines),encoding='utf-8')
    return reports


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--input',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    args=p.parse_args()
    export(args.input,args.output)
