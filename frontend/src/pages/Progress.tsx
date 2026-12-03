import ObservedRecommendation from "../components/ObservedRecommendation";
// 学情：四图画像、错误与针对练习、提交活动和新题首交表现。
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { CircleCheck, History, RotateCcw } from "lucide-react";
import { api } from "../api";
import { ColumnChart, LineChart } from "../components/charts";
import { StudentShell } from "../components/Shell";
import LearningPortrait from "../components/LearningPortrait";
import { Card, Empty, Facts, Loading, Meter, Problem } from "../components/ui";
import { useLoad } from "../lib/hooks";
import { shortTime } from "../lib/time";
import { useSession } from "../session";
import type { NextItem } from "../types";

const STATUS_PILL: Record<string, string> = { 已改正: "pill pill-pass", 改正后又出现: "pill pill-fail", 还没解决: "pill pill-warn" };
const actionKey = (item: NextItem) => item.kind === "review" ? `review:${item.reviewId}` : item.problem.key;

export default function Progress() {
  const { me } = useSession();
  const navigate = useNavigate();
  const progress = useLoad(() => api.progress(), [], 60000, false, "s:progress");
  const [errorFilter, setErrorFilter] = useState("all"), [domain, setDomain] = useState(""), [range, setRange] = useState(8);
  const p = progress.data;
  const practice = (key: string) => { void api.event("practice", key); navigate(`/homework/${key}`); };
  const act = (item: NextItem) => {
    if (item.kind === "review") { void api.event("practice", `review:${item.reviewId}`); navigate(`/review/i${item.reviewId}`); }
    else practice(item.problem.key);
  };
  const weeks = p?.activity.weeks.slice(-range) ?? [];
  const domains = [...new Set([...(p?.activity.weeks.flatMap(w => Object.keys(w.domains ?? {})) ?? []), ...(p?.errors.map(e => e.domain).filter((d): d is string => !!d) ?? [])])].sort();
  const first = weeks.map(w => domain ? w.domains?.[domain] ?? { tried: 0, passed: 0 } : { tried: w.firstTried ?? 0, passed: w.firstPassed ?? 0 });
  const errors = p?.errors.filter(e => errorFilter === "all" || (errorFilter === "fixed" ? e.status === "已改正" : e.status !== "已改正")) ?? [];
  const assigned = new Set(p?.errors.flatMap(e => [e.last.key, ...(e.action?.reviewId ? [`review:${e.action.reviewId}`] : [])]) ?? []);
  const other = p?.next.filter(item => item.kind === "review" && !assigned.has(actionKey(item))) ?? [];
  return <StudentShell><main className="page"><div className="page-inner">
    <div className="page-head"><div><h1>我的学情</h1><p className="page-sub">{me?.courseName}</p></div><Link to="/submissions" className="btn btn-primary" onClick={() => void api.event("open_records", "progress")}><History size={16} aria-hidden="true" />全部提交记录</Link></div>
    {progress.loading && !p && <div className="card card-body"><Loading what="正在整理学情" /></div>}
    {progress.error && <Problem message={progress.error} onRetry={progress.reload} />}
    {p && <div className="stack">
      <Facts label="做题情况" items={[
        { label: "作业里的题", value: <>已通过 {p.summary.passed} 题，共 {p.summary.total} 题</>, note: <span className="bar bar-pass" aria-hidden="true"><span style={{ width: `${p.summary.total ? 100 * p.summary.passed / p.summary.total : 0}%` }} /></span> },
        { label: "平均几次改对", value: p.summary.avgToPass === null ? "还没有数据" : `${p.summary.avgToPass} 次`, note: "通过的题，平均交到第几次通过。没过的时候先看看错在哪再改" },
        { label: "平均每题提交", value: p.summary.avgSubmissions === null ? "还没有数据" : `${p.summary.avgSubmissions} 次`, note: `做过 ${p.activity.tried} 题` },
        { label: "本周提交", value: `${p.summary.thisWeek} 次`, note: p.summary.reviewDue ? <>上周 {p.summary.lastWeek} 次。<Link to="/review" className="link">有 {p.summary.reviewDue} 项该复习了</Link></> : `上周 ${p.summary.lastWeek} 次` },
      ]} />
      {p.portrait && <LearningPortrait data={p.portrait} knowledge={p.knowledge} onPractice={practice} />}
      <div className="progress-actions-layout">
        <Card className="progress-errors-card" title="常见错误与针对练习" sub={`最近 30 天 · ${p.errors.length} 类问题`} action={<select className="field field-sm" aria-label="筛选常见错误" value={errorFilter} onChange={e => setErrorFilter(e.target.value)}><option value="all">全部错误</option><option value="active">需要关注</option><option value="fixed">已改正</option></select>}>
          <div className="progress-errors-scroll" tabIndex={0} aria-label="常见错误与练习列表">
            {errors.length === 0 ? <Empty icon={CircleCheck} title={p.errors.length ? "没有符合的错误" : "最近 30 天没有记录到错误"} /> : <ul className="progress-error-actions">{errors.map(e => <li key={e.name}>
              <div className="progress-error-title"><button type="button" onClick={() => setDomain(e.domain ?? "")} aria-label={`查看${e.knowledge || e.name}相关的新题表现`}>{e.name}</button><span className={STATUS_PILL[e.status] ?? "pill"}>{e.status}</span></div>
              <p className="note">{e.knowledge && <span>{e.knowledge} · </span>}{e.problemCount !== undefined && <>{e.problemCount} 道题 · </>}{e.count} 次提交</p>
              <div className="progress-error-bottom"><span className="note">最近在 <Link to={`/homework/${e.last.key}`} className="link">{e.last.title}</Link> · {shortTime(e.lastTime)}</span>{e.action && <button type="button" className="btn btn-sm btn-primary" onClick={() => navigate(`/review/e${e.action!.labelId}`)}><RotateCcw size={13} />去复习</button>}</div>
            </li>)}</ul>}
          </div>
          {p.recommendations&&<div className="progress-other-actions"><h3>推荐未做作业</h3>{p.recommendations.length ? p.recommendations.map(item=><ObservedRecommendation key={item.problem.key} receipt={item.receipt}><span>{item.problem.title}<small>{item.reason}</small></span><button type="button" className="btn btn-sm btn-primary" onClick={()=>practice(item.problem.key)}>去做题</button></ObservedRecommendation>):<p className="note">当前没有可推荐的未做作业题</p>}</div>}
          {other.length > 0 && <div className="progress-other-actions"><h3>待复习</h3>{other.map((item, i) => <div key={i}><span>{item.kind === "review" ? item.title : item.problem.title}<small>{item.reason}</small></span><button type="button" className="btn btn-sm" onClick={() => act(item)}>{item.kind === "review" ? "去复习" : "打开这道题"}</button></div>)}</div>}
        </Card>
        <Card className="progress-activity-card" title="每周提交" sub={`最近 ${range} 周`} action={<select className="field field-sm" aria-label="趋势时间范围" value={range} onChange={e => setRange(Number(e.target.value))}><option value={4}>近四周</option><option value={8}>近八周</option></select>}>
          <ColumnChart label="每周提交次数与新通过题数" labels={weeks.map(w => w.label)} series={[{ name: "提交次数", color: "var(--series-1)" }, { name: "新通过的题", color: "var(--series-2)" }]} values={[weeks.map(w => w.submissions), weeks.map(w => w.passed)]} emphasizeLast height={180} />
        </Card>
        <Card className="progress-trend-card" title="新题表现" sub={domain || "新题首次提交"} action={<select className="field field-sm" aria-label="新题表现的知识领域" value={domain} onChange={e => setDomain(e.target.value)}><option value="">全部知识</option>{domains.map(d => <option key={d}>{d}</option>)}</select>}>
          {first.some(f => f.tried > 0) ? <><LineChart label="每周新题首交通过率，左右方向键查看数据" labels={weeks.map(w => w.label)} series={[{ name: "首交通过", color: "var(--series-1)", values: first.map(f => f.tried ? 100 * f.passed / f.tried : null) }]} max={100} format={v => `${Math.round(v)}%`} height={180} interactive tooltipExtra={i => <p>首交通过 {first[i].passed} / 共 {first[i].tried} 题</p>} /><p className="note progress-trend-summary">首交通过 {first.reduce((n, f) => n + f.passed, 0)} / 共 {first.reduce((n, f) => n + f.tried, 0)} 道新题</p></> : <Empty title="这个范围还没有新题记录" />}
        </Card>
      </div>
      {p.foundation && p.foundation.length > 0 && <Card title="要补的 C 语言基础" sub="数据结构作业会用到的基础"><ul className="found-list">{p.foundation.map(f => <li key={f.name}><div className="kp-tile-top"><strong>{f.name}</strong><Meter level={f.level} segments={f.segments} /></div><span className="note">{f.text}</span></li>)}</ul></Card>}
    </div>}
  </div></main></StudentShell>;
}
