import { useState } from "react";
import { StackedBar } from "./charts";
import { KnowledgeTile } from "./KnowledgeTile";
import { LEVELS, LevelLegend, levelClass } from "./ui";
import type { KnowledgeItem } from "../types";

/** 原知识点明细完整复用：分类、档位汇总、事实依据、练习入口。 */
export function KnowledgeDetails({ groups, onPractice }: {
  groups: { topic: string; items: KnowledgeItem[] }[]; onPractice?: (key: string) => void;
}) {
  const [all, setAll] = useState(true), [search, setSearch] = useState("");
  const points = groups.flatMap(g => g.items);
  const counts = LEVELS.slice(0, 3).map(level => points.filter(p => p.level === level).length);
  return <div className="knowledge-details">
    <div className="knowledge-details-tools">
      <input className="field" type="search" aria-label="搜索知识点" placeholder="搜索知识点" value={search} onChange={e => setSearch(e.target.value)} />
      <button type="button" className="btn btn-sm" aria-pressed={!all} onClick={() => setAll(!all)}>{all ? "只看练过的" : "显示全部"}</button>
    </div>
    <div className="level-summary">
      <StackedBar counts={counts} colors={["var(--lv-mastered)", "var(--lv-basic)", "var(--lv-weak)"]} names={LEVELS} />
      <div className="level-counts">{LEVELS.slice(0, 3).map((level, i) => <span key={level}><i className={`swatch sw-${levelClass(level).slice(3)}`} />{level}<b className="num">{counts[i]}</b></span>)}</div>
    </div>
    {groups.map(group => {
      const items = group.items.filter(k => (all || k.covered) && (!search || k.name.includes(search)));
      return items.length > 0 && <div key={group.topic} className="kp-group"><h3>{group.topic}</h3><div className="kp-grid">{items.map(k => <KnowledgeTile key={k.id || k.name} kp={k} onPractice={onPractice} />)}</div></div>;
    })}
    {!points.some(k => (all || k.covered) && (!search || k.name.includes(search))) && <p className="note">没有符合的知识点。</p>}
    <LevelLegend />
  </div>;
}
