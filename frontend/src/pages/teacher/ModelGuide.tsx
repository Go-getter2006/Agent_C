import { Card } from "../../components/ui";
import type { GraphData } from "./Models";

export default function ModelGuide({ d }: { d: GraphData }) {
  const rules = d.scoringRules;
  return <Card title="掌握分、作业综合分和预测概率，各代表什么" sub="这里汇总学生端与教师端所用数字的计算依据。">
    <div className="model-guide">
      <details className="model-explanation">
        <summary>学情画像的六项能力、误区和代码风格</summary>
        <p>六项能力依次为题意理解、思路设计、编码实现、边界处理、调试改错、举一反三。使用本人的源码、评测与已保存错误诊断，本地计算，不调用模型逐稿评分，不使用历史模型量规分数。未做题记 0 分。同一题在各维度最多贡献一次；资料尚未同步与作答失败分别记录。</p>
        <p className="model-formula">能力分 = 100 × 各题表现之和 ÷（有效不同题数 + 2）</p>
        <p>这是首版透明的行为与作品指标，两个保守证据单位用于限制少量样本的虚高，尚未拟合或作为心理能力量表验证。题意与设计优先使用代码对应的评测通过比例；仅已确认的输出格式错误可保留 0.75 的题目贡献。题意误解或针对数据写死限制题意项至 0.25；已确认的核心策略错误限制设计项至 0.25。缺少语义诊断时，通过率是作品有效性的有限代理，两个维度可能一致，不能解释为已经独立理解。</p>
        <p>编码实现对同题首次和代表稿的测试点通过比例取均值。边界项对已记录边界错误后来改到通过的题记 1，未确认修复记 0；只有通过而无独立边界诊断记 0.5，不能假定隐藏测试覆盖所有边界。调试项只看确实出错的题，后来通过记 1，尚未通过则看通过比例的正向变化。相同主技能的不同题按首次提交时间排列，后续题的首次表现构成举一反三，系统不使用该题后来改对的结果倒填首交。复习正确率只在有 OJ 迁移样本时加至多 5 分。</p>
        <p>代码风格为排版规范、命名清晰、表达清楚、结构清晰、函数组织、代码简洁，高分均为更好的表现。本地语法树检查缩进和名称形式、重复数字、控制嵌套、函数规模，以及可确认的相邻重复纯赋值。不同分支中的相似代码和有意重复输出不直接扣分。名称的语义清晰度与表达是否易懂尚不能完全由这些检查证明。四层控制嵌套、超过 50 条执行语句只作待检查线索，不证明代码错误。</p>
        <p>每周每题取最后一份通过稿，没有通过则取最新稿，各题等权汇总。浅色轮廓为各周均值的历史最低和最高。源码不变复用本地解析，改变分析版本只触发本地重算。运行效率单独显示，分数表示通过或超时、超内存的不同题的运行达标情况，同样采用两个保守证据单位；它不是算法最优性的评分。复杂度、耗时与内存保留原始记录和单位，无法证明的复杂度展示原因，不猜测结论。</p>
        <p>误区热力图按既有错误类型映射为粗类别，按原提交、首次判断或会话时间统计，晚导入不改变归属周。数字是已保存的相关记录数，不是错误率，也不能仅凭代码出错断言存在概念误解。量规与记录可从“代码画像评估”导出。</p>
      </details>
      <details className="model-explanation">
        <summary>技能与知识点掌握分</summary>
        <p>当前配置为 {rules.model}。先把与技能相关的行为记成正面证据 S 和负面证据 F。每条证据依次乘事件分量、可信度、每周学习的系数，以及时间衰减。</p>
        <p className="model-formula">技能掌握分 = 100 × (1 + S) ÷ (2 + S + F)</p>
        <p>忽略衰减和额外系数时，一次分量为 1 的成功得到 66.7 分，两次得到 75 分。知识点合并旗下技能的实际证据。同一来源、同一方向取最大权重，再用同一公式计算一次。</p>
        <p>四舍五入后，{rules.mastered} 分及以上为已掌握，{rules.basic} 至 {rules.mastered - 1} 分为基本掌握，更低为待加强。实际作答记录或证据量不足时显示还没练到。</p>
        <div className="table-scroll"><table className="table"><thead><tr><th scope="col">行为</th><th scope="col">默认证据基数与调整</th></tr></thead><tbody>
          <tr><td>首交通过，系统内未记录求助</td><td>正面证据 1</td></tr>
          <tr><td>修改后通过，系统内未记录求助</td><td>正面证据 0.8</td></tr>
          <tr><td>反问或指出位置后通过</td><td>正面证据 0.5</td></tr>
          <tr><td>讲解原理后通过 / 给示例后通过</td><td>正面证据 0.2 / 0</td></tr>
          <tr><td>同一道题、同一技能的已标注失败</td><td>第一次 0.5，第二次 0.25；随后改正时，单次失败分量保留 {Math.round(rules.resolvedFailure * 100)}%，反复失败保留 {Math.round(rules.repeatedFailure * 100)}%</td></tr>
          <tr><td>疑似雷同的通过</td><td>正面证据乘 {rules.copyFactor}，用作可信度调整</td></tr>
          <tr><td>题目中的次技能</td><td>专门考查的乘 {rules.secondaryTested}；顺带涉及的乘 {rules.secondaryIncidental}</td></tr>
          <tr><td>复习作答与理解评估</td><td>按实际作答、帮助情况或理解等级记入证据；理解评估还乘置信度</td></tr>
        </tbody></table></div>
        <p>旧证据按 0.5^(间隔天数 ÷ 半衰期) 衰减。半衰期随隔天成功和失败情况调整，各类系数每周拟合并冻结，实际版本见下方参数表。以上分数与阈值需要通过后续独立表现持续验证。</p>
      </details>
      <details className="model-explanation">
        <summary>作业综合分与知识掌握</summary>
        <p className="model-formula">作业综合分 = 100 × [w × 作业通过率 + (1 − w) × 已练知识点掌握均值]</p>
        <p>同一题只计一次。两项证据齐备后计分。权重按课程用后续新题首交校准。尚未通过的题和未做的题都计入作业总数；难点诊断另看学生在各技能上的表现。</p>
        <div className="table-scroll"><table className="table"><caption>当前班级的实际分数拆解</caption><thead><tr>
          <th scope="col">学生</th><th scope="col" className="num">掌握均分</th><th>已通过</th><th scope="col">题目覆盖</th><th scope="col">知识点覆盖</th><th scope="col" className="num">综合分</th>
        </tr></thead><tbody>{d.scoreBreakdown.map(row => <tr key={row.userId}>
          <td>{row.name}</td><td className="num">{row.quality ?? "—"}</td><td>{row.passedProblems}</td>
          <td>{row.coveredProblems} / {row.totalProblems} 题{row.totalProblems ? `（${(100 * row.coveredProblems / row.totalProblems).toFixed(1)}%）` : ""}</td>
          <td>{row.coveredTopics} / {row.totalTopics} 个{row.totalTopics ? `（${(100 * row.coveredTopics / row.totalTopics).toFixed(1)}%）` : ""}</td>
          <td className="num">{row.score ?? "—"}</td>
        </tr>)}</tbody></table></div>
        <p>这张表使用当前班级已开放作业范围与当前掌握分。计算时先使用完整精度，再将显示分数取整。上方日期筛选用于预测记录的检验。</p>
        <p>该分数用于概括作业练习范围与已练部分表现。课程考试成绩与这项诊断指标应分别报告。</p>
      </details>
      <details className="model-explanation">
        <summary>三个预测模型具体怎么算</summary>
        <div className="table-scroll"><table className="table"><thead><tr><th scope="col">模型</th><th scope="col">输入与计算</th><th scope="col">输出</th></tr></thead><tbody>
          <tr><td>简单累计模型（v1）</td><td>按固定事件权重累计 S、F，每过一天乘 0.98；概率为 (1 + S) ÷ (2 + S + F)。作为历史基线保留。</td><td>用于与首交通过结果比较的估计概率</td></tr>
          <tr><td>证据加权模型（v2）</td><td>考虑已标注失败、改正后的失败折扣、通过可信度、个体半衰期和理解评估。研究预测另使用先修知识给定的起点，概率为 (a₀ + S) ÷ (a₀ + b₀ + S + F)。学生掌握分使用上方自身证据公式。</td><td>带先修起点的预测概率</td></tr>
          <tr><td>先修关系模型</td><td>把各技能连成“会 / 不会”的网络，使用作答证据。先验为 σ({d.params.beta} + {d.params.gamma} × 先修技能掌握比例)。证据似然采用猜对率 {d.params.guess}、失误率 {d.params.slip}，通过吉布斯采样求各技能掌握概率。</td><td>当前版再用 {d.params.guess} + (1 − {d.params.slip} − {d.params.guess}) × 掌握概率，换算首交通过概率</td></tr>
        </tbody></table></div>
        <p>例如，累计模型得到 S = 2、F = 1 时，概率为 (1 + 2) ÷ (2 + 2 + 1) = 60%。证据加权模型先调整每条证据的可信度与时间分量，再汇总成 S 和 F。</p>
        <p>证据加权模型的研究预测中，a₀ = 1 + κm，b₀ = 1 + κ(1 − m)。m 为先修技能的加权掌握估计，κ 表示先修影响的分量。以 m = 0.8、κ = 1、S = 2、F = 1 为例，预测概率为 3.8 ÷ 6，约 63.3%；同一组 S、F 对应的自身掌握分为 60 分。</p>
        <p>先修关系模型把每个技能设为“会 / 不会”两个状态。程序反复更新各节点，同时核对它的作答证据，以及先修、后续节点之间是否相容，再平均得到掌握概率。掌握时成功证据的概率为 {1 - d.params.slip}，未掌握时为 {d.params.guess}，所以成功证据会支持“会”，失败证据支持“不会”。</p>
        <p>假设最终掌握概率为 90%，按当前猜对率、失误率换算的首交通过概率为 {Math.round((d.params.guess + (1 - d.params.slip - d.params.guess) * .9) * 100)}%。实际预测还会随学生后续证据更新。</p>
        <p>σ(x) = 1 ÷ (1 + e⁻ˣ)，将计算结果映射到 0～1。每条预测日志保存当时各模型的结果。切换日期和版本会筛选已保存记录。</p>
        <p>图模型先修关系状态为“{d.prereqStatus}”，其参数目前为经验值。历史版直接保存掌握估计，当前版保存换算后的通过概率，比较时应保留这个差别。</p>
      </details>
    </div>
  </Card>;
}
