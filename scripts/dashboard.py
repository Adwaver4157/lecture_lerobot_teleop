import csv, json, sys
from pathlib import Path
from statistics import mean
from html import escape

def build(run, model=None):
    with (run/"metrics.csv").open() as f:
        rows=list(csv.DictReader(f))
    if not rows: return
    steps=[int(r['steps']) for r in rows]
    cfgpath=(model or run/'model')/'checkpoints/last/pretrained_model/train_config.json'
    cfg=json.loads(cfgpath.read_text()) if cfgpath.exists() else {}
    labels=[('loss','総 loss'),('l1_loss','動作予測の L1 誤差'),('kld_loss','KL 項（重み付け前）'),('grad_norm','勾配ノルム'),('step_s','1ステップの時間（秒）'),('dataloading_s','データ読み込み時間（秒）'),('samples_per_s','処理速度（サンプル/秒）'),('lr','学習率')]
    html='''<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>LeRobot | 学習ログ</title>
<style>*{box-sizing:border-box}body{margin:auto;padding:28px 4%;max-width:1320px;background:#f3f5fa;color:#182641;font:15px system-ui}header{color:#4659ad;font-weight:700;letter-spacing:.09em}h1{margin:8px 0;font-size:30px}aside{position:sticky;top:0;background:#182641;color:white;padding:13px 18px;border-radius:12px;display:flex;align-items:center;gap:16px;flex-wrap:wrap;z-index:1}input{accent-color:#9fbaff}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,410px),1fr));gap:16px}article{background:white;border:1px solid #dde2ee;border-radius:16px;padding:16px}b{font-size:17px}output{display:block;color:#455570;font:14px monospace;margin:8px 0}svg{width:100%;display:block;cursor:crosshair}text{font:13px system-ui;fill:#536480}polyline{fill:none;stroke-linejoin:round}p{line-height:1.7}</style>
<header>LEROBOT / TRAINING</header>'''
    pol=cfg.get('policy',{})
    html+=f"<h1>{escape(pol.get('type','policy').upper())} · {escape(cfg.get('dataset',{}).get('repo_id',run.name))}</h1><p>{escape(run.name)}　 |　{escape(str(pol.get('device','—')).upper())}　 |　batch {cfg.get('batch_size','—')}　 |　{steps[-1]} steps</p>"
    html+='''<aside><label for="windowSize">移動平均　<span id="count">10</span> 点</label><input id="windowSize" type="range" min="1" max="50" value="10"><strong id="cursor"></strong></aside>
<p>横軸は学習ステップ。薄線は記録値、濃線は直近の記録値の平均です。先頭では利用できる点だけを使います。グラフにカーソルを合わせると全指標が連動します。</p><main>'''
    data=[]
    for k,title in labels:
        if k not in rows[0]: continue
        vals=[float(r[k]) for r in rows]
        hi=max(vals)*1.05 or 1
        color=['#3856c4','#007e76','#ab4a1c','#8743ae'][len(data)%4]
        xs=[65+415*(s-steps[0])/max(1,steps[-1]-steps[0]) for s in steps]
        html+=f'<article><b>{title}</b><output>最終値 {vals[-1]:.5g}</output><svg viewBox="0 0 505 202">'
        for j in range(5):
            y=170-39*j
            html+=f'<path d="M65 {y}h415" stroke="#e4e8ef"/><text x="58" y="{y+4}" text-anchor="end">{hi*j/4:.3g}</text>'
        for i in sorted(set(round((len(xs)-1)*j/4) for j in range(5))):
            html+=f'<text x="{xs[i]}" y="194" text-anchor="middle">{steps[i]}</text>'
        for w,alpha,width in [(1,.36,1.6),(10,1,2.5)]:
            points=' '.join(f'{x:.2f},{170-156*mean(vals[max(0,i+1-w):i+1])/hi:.2f}' for i,x in enumerate(xs))
            html+=f'<polyline stroke="{color}" opacity="{alpha}" stroke-width="{width}" points="{points}"/>'
        html+=f'<line y1="14" y2="170" stroke="#8593ac" stroke-dasharray="4 3"/><circle r="4" fill="{color}"/></svg></article>'
        data.append([hi,vals])
    html+='</main><script>const [steps,x,data,elapsed]='+json.dumps([steps,xs,data,[float(r['elapsed_s']) for r in rows]])+''';
const cards=[...document.querySelectorAll('article')], slider=document.querySelector('input');
let index=x.length-1;
function show(i){
 index=i;
 document.getElementById('cursor').textContent='Step '+steps[i]+'　·　経過 '+elapsed[i].toFixed(1)+' 秒';
 cards.forEach((c,j)=>{
 const [h,v,m]=data[j],l=c.querySelector('line'),dot=c.querySelector('circle');
 l.setAttribute('x1',x[i]);l.setAttribute('x2',x[i]);dot.setAttribute('cx',x[i]);dot.setAttribute('cy',170-156*v[i]/h);
 c.querySelector('output').textContent='記録値 '+v[i].toPrecision(5)+'　平均 '+m[i].toPrecision(5);
 });
}
slider.oninput=()=>{
 const w=Number(slider.value);document.getElementById('count').textContent=w;
 data.forEach(([h,v],j)=>{
 let sum=0;
 const m=v.map((a,i)=>{sum+=a-(i>=w?v[i-w]:0);return sum/Math.min(w,i+1)});
 data[j][2]=m;
 cards[j].querySelectorAll('polyline')[1].setAttribute('points',m.map((a,i)=>x[i]+','+(170-156*a/h)).join(' '));
 });show(index);
};
cards.forEach(c=>{const s=c.querySelector('svg');s.onpointermove=e=>{
 const r=s.getBoundingClientRect(),p=(e.clientX-r.left)*505/r.width;
 show(x.reduce((best,a,i)=>Math.abs(a-p)<Math.abs(x[best]-p)?i:best,0));
}});
slider.oninput();
</script></html>'''
    (run/'dashboard.html').write_text(html)
    print(run/'dashboard.html')

if __name__=='__main__': build(Path(sys.argv[1]))
