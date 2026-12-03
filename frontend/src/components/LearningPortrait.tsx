import {useEffect,useMemo,useRef,useState} from 'react';
import {ArrowUpRight,ChevronRight,X} from 'lucide-react';
import {CodeBlock} from './ui';
import {KnowledgeDetails} from './KnowledgeDetails';
import {MasteryOverview as Mastery} from './MasteryRings';
import {shortTime} from '../lib/time';
import type {KnowledgeItem,LearningPortraitData,PortraitDimension,PortraitRecord} from '../types';

const centre={x:205,y:174},radius=127;
function point(i:number,value:number,n=6){const a=-Math.PI/2+i*2*Math.PI/n;return{x:centre.x+Math.cos(a)*radius*value,y:centre.y+Math.sin(a)*radius*value};}
function line(values:(number|null)[],close=false){
 if(!values.length)return '';
 const complete=values.every(v=>v!==null);
 let previous=false,out='';
 values.forEach((v,i)=>{if(v===null){previous=false;return;}const p=point(i,v,values.length);out+=(previous?'L':'M')+p.x+','+p.y;previous=true;});
 return out+(complete&&close?'Z':'');
}
function axisLabel(i:number,name:string,n:number){const p=point(i,1.27,n);return <text x={p.x} y={p.y} dy={i===0?-2:i===n/2?12:5} textAnchor={i===0||i===n/2?'middle':i<n/2?'start':'end'} className="portrait-axis-label">{name}</text>;}
type Panel={title:string;records?:PortraitRecord[];facts?:PortraitDimension['facts'];points?:KnowledgeItem[];allPoints?:boolean;dimension?:PortraitDimension;dimensions?:PortraitDimension[]};
function Header({title,sub,action}:{title:string;sub:string;action?:React.ReactNode}){return <header className="portrait-head"><div><h2>{title}</h2><p>{sub}</p></div>{action}</header>;}

function Radar({dimensions,history,currentLabel='本周表现',onSelect}:{dimensions:PortraitDimension[];history?:boolean;currentLabel?:string;onSelect:(dimension:PortraitDimension)=>void}){
 const n=dimensions.length,values=dimensions.map(d=>d.value);
 const low=dimensions.map(d=>d.low??null),high=dimensions.map(d=>d.high??null);
 const fullRange=low.length>0&&low.every(v=>v!==null)&&high.every(v=>v!==null);
 return <div className="portrait-radar-layout"><svg viewBox="0 0 410 355" role="group" aria-label={history?'代码风格：历史范围和最近一周表现':'六项能力分布'}>
  {(history?[.33,.66,1]:[.25,.5,.75,1]).map(r=>history?<circle key={r} cx={centre.x} cy={centre.y} r={radius*r} className="portrait-gridline"/>:<path key={r} d={line(dimensions.map(()=>r),true)} className="portrait-gridline"/>)}
  {dimensions.map((d,i)=>{const p=point(i,1,n);return <line key={d.id} x1={centre.x} y1={centre.y} x2={p.x} y2={p.y} className="portrait-spoke"/>;})}
  {history&&<>{fullRange&&<path d={line(high,true)+line(low,true)} fillRule="evenodd" className="portrait-range-band"/>}<path d={line(high,true)} className="portrait-range-high"><title>各项历史最高</title></path><path d={line(low,true)} className="portrait-range-low"><title>各项历史最低</title></path></>}
  <path d={line(values,true)} style={values.some(v=>v===null)?{fill:'none'}:undefined} className={history?'portrait-week-line':'portrait-ability-line'}/>
  {dimensions.map((d,i)=>{const p=d.value!==null?point(i,d.value,n):null;return <g key={d.id} role="button" tabIndex={0} aria-label={`查看${d.name}依据`} onClick={()=>onSelect(d)} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();onSelect(d);}}} className="portrait-radar-control">
   {p&&<><circle cx={p.x} cy={p.y} r={16} className="portrait-hit"/><circle cx={p.x} cy={p.y} r={4.5} className={history?'portrait-week-point':'portrait-ability-point'}/></>}
   {axisLabel(i,d.name,n)}<title>{d.name}：{d.value===null?(d.state||'暂无可用记录'):`${Math.round(100*d.value)} 分 · ${d.state||''}`}</title>
  </g>;})}
 </svg><div className="portrait-dimensions-wrap">{history&&<div className="portrait-legends"><span><i className="portrait-legend-range"/>历史范围</span><span><i className="portrait-legend-week"/>{currentLabel}</span></div>}<div className="portrait-dimensions" aria-label={history?'代码风格细项':'能力细项'}>{dimensions.map(d=><button type="button" key={d.id} onClick={()=>onSelect(d)}><span>{!history&&<i className={'portrait-status-dot '+(d.value===null||d.count===0?'none':d.value>=.75?'good':d.value>=.5?'basic':'weak')}/>} {d.name}</span><small>{d.value!==null&&`${Math.round(100*d.value)} 分 · `}{d.state||(d.value===null?'分析待完成':d.value>=.75?'较规范':d.value>=.5?'基本规范':'待改进')}</small><ChevronRight size={12}/></button>)}</div></div></div>;
}

export default function LearningPortrait({data,knowledge,onPractice}:{data:LearningPortraitData;knowledge:{topic:string;items:KnowledgeItem[]}[];onPractice?:(key:string)=>void}){
 const [panel,setPanel]=useState<Panel|null>(null),[period,setPeriod]=useState<'week'|'all'>('week'),[limit,setLimit]=useState(6);
 const dialog=useRef<HTMLDialogElement>(null),trigger=useRef<HTMLElement|null>(null);
 const points=useMemo(()=>knowledge.flatMap(g=>g.items),[knowledge]);
 const open=(next:Panel)=>{trigger.current=document.activeElement as HTMLElement;setLimit(6);setPanel(next);};
 const close=()=>{dialog.current?.close();setPanel(null);trigger.current?.focus({preventScroll:true});};
 useEffect(()=>{if(panel&&!dialog.current?.open)dialog.current?.showModal();},[panel]);
 const mis=data.misconceptions,style=data.style;
 const records=mis.records.filter(r=>period==='all'||r.time!==null&&r.time>=mis.weekStart);
 const counts=mis.patterns.map(p=>mis.domains.map(d=>records.filter(r=>r.pattern===p.id&&r.domain===d)));
 const maxHeat=Math.max(0,...counts.flatMap(row=>row.map(items=>items.length)));
 const heat=(n:number)=>n===0?'var(--surface)':`color-mix(in srgb, var(--portrait-heat-5) ${100*n/(maxHeat||1)}%, var(--surface))`;
 const endpoint=getComputedStyle(document.documentElement).getPropertyValue('--portrait-heat-5').trim();
 const end=/^#[0-9a-f]{6}$/i.test(endpoint)?[1,3,5].map(i=>parseInt(endpoint.slice(i,i+2),16)):null;
 const heatText=(n:number)=>{
  const t=n/(maxHeat||1);
  if(!end)return t>.7?'var(--on-dark)':'var(--ink)';
  const rgb=end.map(c=>(255+(c-255)*t)/255).map(c=>c<=.04045?c/12.92:((c+.055)/1.055)**2.4);
  return .2126*rgb[0]+.7152*rgb[1]+.0722*rgb[2]>.179?'var(--portrait-heat-ink)':'var(--on-dark)';
 };
 const inspect=(d:PortraitDimension,dimensions:PortraitDimension[])=>open({title:d.name,dimension:d,dimensions});
 const selected=panel?.dimension,shownRecords=selected?.records||panel?.records,shownFacts=selected?.facts||panel?.facts;
 const analysis=data.analysis;
 const efficiency=style.efficiency;
 const status=analysis&&analysis.ready<analysis.total?`已分析 ${analysis.ready} / ${analysis.total} 份代码${analysis.pending?' · 分析处理中':analysis.failed?' · 部分分析暂未完成':''}`:'';
 return <><div className="learning-portrait" aria-label="四项学情画像">
  <section className="card portrait-card"><Header title="能力分布" sub="理解题意、完成代码与同类题表现" action={<span className="portrait-mini-legend"><i/>当前表现</span>}/><Radar dimensions={data.abilities} onSelect={d=>inspect(d,data.abilities)}/><footer className="portrait-footer"><span>{status||'OJ 练习为主 · 对话与复习补充'}</span><button onClick={()=>inspect(data.abilities[0],data.abilities)}>查看依据<ArrowUpRight size={12}/></button></footer></section>
  <Mastery points={points} open={open}/>
  <section className="card portrait-card portrait-misconceptions"><Header title="误区分布" sub="提交错误与复习误判，集中在哪些知识上" action={<div className="portrait-period" aria-label="误区统计范围">{(['week','all'] as const).map(p=><button key={p} aria-pressed={period===p} onClick={()=>setPeriod(p)}>{p==='week'?'本周':'本学期'}</button>)}</div>}/>
   <div className="portrait-matrix-caption">{records.length?`记录到 ${records.length} 条相关问题`:'当前范围暂无已记录的问题'}</div>
   <div className="portrait-matrix-scroll"><table className="portrait-matrix"><caption className="sr-only">误区类别与知识领域，数字为记录次数，点选查看依据</caption><thead><tr><th>误区类别</th>{mis.domains.map(d=><th key={d}>{d}</th>)}</tr></thead><tbody>{mis.patterns.map((p,r)=><tr key={p.id}><th scope="row">{p.name}</th>{mis.domains.map((d,c)=>{const entries=counts[r][c],observed=mis.observed.includes(d);return <td key={d}><button type="button" className={entries.length>=4?'portrait-heat-strong':observed?'':'portrait-unobserved'} style={{background:heat(entries.length),color:observed?heatText(entries.length):'var(--ink-3)'}} aria-label={`${p.name}，${d}，${observed?entries.length+' 条记录':'暂无观察'}`} onClick={()=>open({title:d+' · '+p.name,records:entries})} onKeyDown={e=>{const delta=e.key==='ArrowRight'?1:e.key==='ArrowLeft'?-1:e.key==='ArrowDown'?mis.domains.length:e.key==='ArrowUp'?-mis.domains.length:e.key==='Home'?-c:e.key==='End'?mis.domains.length-c-1:0;if(delta){e.preventDefault();const all=[...e.currentTarget.closest('tbody')!.querySelectorAll<HTMLButtonElement>('td button')],index=r*mis.domains.length+c,target=all[Math.max(0,Math.min(all.length-1,index+delta))];target?.focus({preventScroll:true});target?.scrollIntoView({block:'nearest',inline:'nearest'});}}}>{observed?entries.length:'—'}</button></td>;})}</tr>)}</tbody></table></div>
   <footer className="portrait-footer"><div className="portrait-heat-scale" aria-label={`颜色范围：0 至 ${maxHeat} 次`}><span>0</span><i style={{background:maxHeat?'linear-gradient(90deg,var(--surface),var(--portrait-heat-5))':'var(--surface)'}}/><span>{maxHeat} 次</span></div><span>点选格子查看记录</span></footer>
  </section>
  <section className="card portrait-card"><Header title="代码风格" sub="本周表现与本学期的历史范围" action={<span className="portrait-date">{style.shownWeek?style.shownWeek.slice(5).replace('-','.'):'暂无代码'}</span>}/><Radar dimensions={style.dimensions} history currentLabel={style.isCurrent?'本周表现':'最近一周'} onSelect={d=>inspect(d,style.dimensions)}/><footer className="portrait-footer"><span>{style.shownWeek?(style.isCurrent?'本周':'最近一周')+' '+style.count+' 道题':'还没有可分析的代码'}{status?' · '+status:''}</span><div className="portrait-footer-actions">{efficiency&&<button onClick={()=>inspect(efficiency,[efficiency])}>运行效率 {efficiency.value!==null?`${Math.round(100*efficiency.value)} 分`:''}<ChevronRight size={12}/></button>}<button onClick={()=>inspect(style.dimensions[0],style.dimensions)}>表现与建议<ArrowUpRight size={12}/></button></div></footer></section>
 </div>
 <dialog ref={dialog} className={"portrait-dialog"+(panel?.points?" knowledge-dialog":"")} aria-labelledby="portrait-dialog-title" onCancel={e=>{e.preventDefault();close();}}><header><div><span>学情依据</span><h2 id="portrait-dialog-title">{selected?.name||panel?.title}</h2></div><button className="icon-btn" aria-label="关闭学情依据" onClick={close}><X size={20}/></button></header><div className="portrait-dialog-body">
  {panel?.dimensions&&<div className="portrait-detail-tabs" aria-label="选择查看的维度">{panel.dimensions.map(d=><button key={d.id} aria-pressed={selected?.id===d.id} onClick={()=>{setLimit(6);setPanel({...panel,dimension:d});}}>{d.name}</button>)}</div>}
  {selected&&<div className="portrait-detail-overview"><b>{selected.value!==null&&`${Math.round(100*selected.value)} 分 · `}{selected.state||(selected.value===null?(selected.records.length?'暂无适用评分':'分析尚未完成'):(selected.value>=.75?'较规范':selected.value>=.5?'基本规范':'待改进'))}</b><span>{selected.count?`来自 ${selected.count} 项实际记录`:selected.records.length?`来自 ${selected.records.length} 条记录的分析说明`:status||'目前没有可评估的记录'}</span></div>}
  {shownFacts&&shownFacts.length>0&&<div className="portrait-evidence-facts">{shownFacts.map(f=><div key={f.label}><span>{f.label}</span><b>{f.d?`${f.n} / ${f.d}`:'暂无记录'}</b></div>)}</div>}
  {panel?.points&&<KnowledgeDetails key={panel.title} groups={knowledge.map(group=>({...group,items:group.items.filter(k=>panel.allPoints||panel.points!.some(p=>(p.id||p.name)===(k.id||k.name)))}))} onPractice={onPractice?key=>{close();onPractice(key);}:undefined}/>}
  {shownRecords?.length===0&&<p className="note">{status||'目前还没有可展示的分析记录。'}</p>}
  {shownRecords?.slice(0,limit).map((record,i)=><article className="portrait-record" key={i}>
   <div><strong>{record.title||record.problem?.title||record.source}</strong><small>{record.source}{record.time?' · '+shortTime(record.time):''}</small></div>
   <p>{record.text}</p>
   {record.related&&<p>对照此前同类题：{record.related.title}</p>}
   {record.next&&<div className="portrait-next-step"><b>下一次可以这样改</b><p>{record.next}</p></div>}
   {!!record.lines?.length&&<details className="portrait-source-details"><summary>查看相关代码</summary><SourceExcerpt record={record}/></details>}
   {(selected?.id==='efficiency'||panel?.dimensions===style.dimensions)&&(record.timeComplexity||record.spaceComplexity)&&<details open={selected?.id==='efficiency'} className="portrait-source-details"><summary>查看这道题的复杂度</summary><div className="portrait-complexity">{[record.timeComplexity,record.spaceComplexity].map((value,j)=>value&&<div key={j}><span>{j===0?'时间复杂度':'空间复杂度'}</span><b>{value.value||'暂无结论'}</b><p>{value.variable}</p><p>{value.reason}</p></div>)}</div></details>}
  </article>)}
  {shownRecords&&shownRecords.length>limit&&<button className="portrait-more-records" onClick={()=>setLimit(limit+6)}>再看 {Math.min(6,shownRecords.length-limit)} 条记录（共 {shownRecords.length} 条）</button>}
 </div></dialog></>;
}

function SourceExcerpt({record}:{record:PortraitRecord}){
 const marks=record.mark||[],lines=record.lines||[];
 const from=marks.length?Math.max(0,Math.min(...marks)-3):0,to=marks.length?Math.min(lines.length,Math.max(...marks)+2):lines.length;
 return <CodeBlock caption="对应提交的相关代码" start={from+1} lines={lines.slice(from,to)} mark={marks}/>;
}
