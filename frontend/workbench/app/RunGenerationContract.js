const text = (value) => typeof value === 'string';
const own = (table, value) => text(value) && Object.prototype.hasOwnProperty.call(table, value);
const labels = Object.freeze({
  min_overdue: '交期优先',
  min_tardiness: '拖期更轻',
  min_changeover: '切换更少',
  min_weighted_tardiness: '加权拖期更轻',
});
// 搜索深度档位（运行配置 search_depth_tier）：键序就是选择框的选项顺序；后端 core/models/workbench_terms.py 的 SEARCH_DEPTH_TIER_LABELS 照抄这一份。
const depthTiers = Object.freeze({ fast: '快速', standard: '常规', deep: '深入' });
const searchDepthTier = (value) => own(depthTiers, value);
const depthTierLabel = (value) => depthTiers[value];
const objective = (value) => own(labels, value);
const objectiveLabel = (value) => labels[value] || '其他优化目标';
const RunGenerationContract = Object.freeze({ depthTiers, searchDepthTier, depthTierLabel, objective, objectiveLabel });
export { RunGenerationContract, depthTiers, searchDepthTier, depthTierLabel, objective, objectiveLabel };
export default RunGenerationContract;
